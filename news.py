"""News retrieval and optional AI summaries for the daily research digest."""

from __future__ import annotations

import calendar
import email.utils
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import html
import io
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class NewsCategory:
    title: str
    searches: tuple[str, ...]


NEWS_CATEGORIES = {
    "quantum_computing": NewsCategory(
        title="Informatique quantique",
        searches=(
            '"quantum computing"',
            '"quantum computer"',
            '"quantum processor"',
            '"quantum algorithm"',
            '"informatique quantique"',
            '"ordinateur quantique"',
        ),
    ),
    "world_models": NewsCategory(
        title="Modèles du monde (IA)",
        searches=(
            '"world model" AI',
            '"world models" artificial intelligence',
            '"world model" robotics',
            '"world model" generative',
            '"modèle du monde" IA',
            '"modèles du monde" intelligence artificielle',
        ),
    ),
    "computational_engineering": NewsCategory(
        title="Ingénierie computationnelle",
        searches=(
            '"computational engineering"',
            '"computational mechanics"',
            '"computational fluid dynamics" engineering',
            '"engineering simulation"',
            '"finite element analysis" engineering',
            '"ingénierie computationnelle"',
            '"ingénierie numérique" simulation',
            '"simulation numérique" ingénierie',
        ),
    ),
}
DEFAULT_CATEGORY = "quantum_computing"
FEED_LOCALES = (
    ("en-US", "US", "US:en"),
    ("en-GB", "GB", "GB:en"),
    ("en-CA", "CA", "CA:en"),
    ("fr-CA", "CA", "CA:fr"),
    ("en-AU", "AU", "AU:en"),
    ("fr-FR", "FR", "FR:fr"),
)
FEED_URL = "https://news.google.com/rss/search"
HTTP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
MAX_ARTICLES = 10
FEED_MAX_WORKERS = 10
MAX_ARTICLE_BYTES = 1_000_000
MAX_ARTICLE_TEXT_CHARS = 10_000
MAX_AI_INPUT_CHARS = 2_500
LOCAL_SUMMARY_PROVIDER = "Extrait local (sans IA)"
# A provider asking to retry within this delay (rate limit per minute) is waited
# for once instead of being abandoned for the next provider.
MAX_RATE_LIMIT_WAIT_SECONDS = 60.0
GOOGLE_BATCHEXECUTE_URL = (
    "https://news.google.com/_/DotsSplashUi/data/batchexecute"
)
GOOGLE_ARTICLE_CONTEXT = [
    ["X", "X", ["X", "X"], None, None, 1, 1, "CA:fr", None, 1,
     None, None, None, None, None, 0, 1],
    "X",
    "X",
    1,
    [1, 1, 1],
    1,
    1,
    None,
    0,
    0,
    None,
    0,
]

QUANTUM_COMPUTING_PATTERN = re.compile(
    r"\bquantum\s+(?:comput(?:ing|er|ers)|"
    r"processor|processors|algorithm|algorithms|chip|chips|circuit|circuits)\b"
    r"|\b(?:informatique|calcul|ordinateur|processeur|algorithme|"
    r"circuit|puce)s?\s+quantiques?\b",
    re.IGNORECASE,
)
WORLD_MODEL_PATTERN = re.compile(
    r"\bworld[-\s]+models?\b|\bmodèles?\s+du\s+monde\b"
    r"|\bmodeles?\s+du\s+monde\b",
    re.IGNORECASE,
)
COMPUTATIONAL_ENGINEERING_PATTERN = re.compile(
    r"\bcomputational\s+(?:engineering|mechanics|fluid dynamics)\b"
    r"|\bengineering\s+(?:simulation|simulations|modeling|modelling)\b"
    r"|\bfinite[-\s]+element(?:s)?(?:\s+analysis)?\b"
    r"|\bmultiphysics\s+(?:simulation|modeling|modelling)\b"
    r"|\bingénierie\s+(?:computationnelle|numérique)\b"
    r"|\bingenierie\s+(?:computationnelle|numerique)\b"
    r"|\bsimulation\s+numérique\s+(?:en\s+)?ingénierie\b"
    r"|\bsimulation\s+numerique\s+(?:en\s+)?ingenierie\b"
    r"|\béléments?\s+finis\b|\belements?\s+finis\b",
    re.IGNORECASE,
)


class NewsError(Exception):
    """An expected error while retrieving news or contacting the AI service."""


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    source: str
    description: str
    published_at: datetime | None
    relevance: int
    article_text: str = ""
    # True for articles already summarized in an earlier refresh: they are sent
    # to the AI by title only, to spot new articles that repeat them.
    already_summarized: bool = False

    @property
    def display_date(self) -> str:
        if self.published_at is None:
            return "Date inconnue"
        return self.published_at.astimezone().strftime("%d %b %Y")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html.unescape(value))
    return re.sub(r"\s+", " ", " ".join(extractor.parts)).strip()


class _ArticleBodyExtractor(HTMLParser):
    _SKIPPED_TAGS = {
        "aside",
        "footer",
        "form",
        "header",
        "iframe",
        "nav",
        "noscript",
        "script",
        "style",
        "svg",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.article_depth = 0
        self.paragraph_depth = 0
        self.current_paragraph: list[str] = []
        self.paragraphs: list[tuple[bool, str]] = []
        self.metadata_description = ""
        self.google_signature = ""
        self.google_timestamp = ""

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if self.skip_depth:
            self.skip_depth += 1
            return
        values = {key.casefold(): value or "" for key, value in attrs}
        if tag == "div":
            self.google_signature = values.get("data-n-a-sg", self.google_signature)
            self.google_timestamp = values.get("data-n-a-ts", self.google_timestamp)
        if tag in self._SKIPPED_TAGS:
            self.skip_depth = 1
            return
        if tag in {"article", "main"}:
            self.article_depth += 1
        if tag == "p":
            if self.paragraph_depth == 0:
                self.current_paragraph = []
            self.paragraph_depth += 1
        if tag == "meta":
            meta_name = values.get("name", "").casefold()
            if meta_name == "description" or values.get("property", "").casefold() in {
                "og:description",
                "twitter:description",
            }:
                description = values.get("content", "").strip()
                if len(description) > len(self.metadata_description):
                    self.metadata_description = description

    def handle_endtag(self, tag: str) -> None:
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if tag == "p" and self.paragraph_depth:
            self.paragraph_depth -= 1
            if self.paragraph_depth == 0:
                text = re.sub(
                    r"\s+", " ", "".join(self.current_paragraph)
                ).strip()
                if len(text) >= 40:
                    self.paragraphs.append((self.article_depth > 0, text))
                self.current_paragraph = []
        if tag in {"article", "main"} and self.article_depth:
            self.article_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip_depth and self.paragraph_depth:
            self.current_paragraph.append(data)

    def get_text(self) -> str:
        article_paragraphs = [
            text for is_article_text, text in self.paragraphs if is_article_text
        ]
        paragraphs = article_paragraphs or [
            text for _, text in self.paragraphs
        ]
        if paragraphs:
            return "\n\n".join(dict.fromkeys(paragraphs))[:MAX_ARTICLE_TEXT_CHARS]
        return self.metadata_description[:MAX_ARTICLE_TEXT_CHARS]


def extract_article_text(html_content: str) -> str:
    """Extract readable paragraphs from an HTML article page."""
    extractor = _ArticleBodyExtractor()
    extractor.feed(html_content)
    extractor.close()
    return extractor.get_text()


def _fetch_article_text(url: str) -> str:
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise NewsError("Le lien de l’article n’est pas une adresse Web valide.")

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": HTTP_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        final_host = urllib.parse.urlparse(response.geturl()).hostname or ""
        if final_host.casefold() == "news.google.com":
            return ""
        content_type = response.headers.get_content_type()
        if content_type not in {"text/html", "application/xhtml+xml"}:
            return ""
        page_bytes = response.read(MAX_ARTICLE_BYTES + 1)
        if len(page_bytes) > MAX_ARTICLE_BYTES:
            page_bytes = page_bytes[:MAX_ARTICLE_BYTES]
        encoding = response.headers.get_content_charset() or "utf-8"

    try:
        page = page_bytes.decode(encoding, errors="replace")
    except LookupError:
        page = page_bytes.decode("utf-8", errors="replace")
    return extract_article_text(page)


def _google_article_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    path = parsed.path.rstrip("/").split("/")
    if (
        parsed.hostname == "news.google.com"
        and len(path) >= 2
        and path[-2] in {"articles", "read"}
    ):
        return path[-1] or None
    return None


def _fetch_google_signature(
    article_url: str,
) -> tuple[str, str, str] | None:
    article_id = _google_article_id(article_url)
    if article_id is None:
        return None

    source_query = urllib.parse.parse_qs(urllib.parse.urlparse(article_url).query)
    language = source_query.get("hl", ["en-US"])[0]
    region = source_query.get("gl", ["US"])[0]
    edition = source_query.get("ceid", [f"{region}:{language.split('-')[0]}"])[0]
    params = urllib.parse.urlencode(
        {"hl": language, "gl": region, "ceid": edition}
    )
    params_url = (
        f"https://news.google.com/rss/articles/"
        f"{urllib.parse.quote(article_id, safe='')}?{params}"
    )
    request = urllib.request.Request(
        params_url,
        headers={"User-Agent": HTTP_USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        page = response.read(MAX_ARTICLE_BYTES + 1).decode("utf-8", errors="replace")

    extractor = _ArticleBodyExtractor()
    extractor.feed(page)
    extractor.close()
    if not extractor.google_signature or not extractor.google_timestamp:
        return None
    return article_id, extractor.google_timestamp, extractor.google_signature


def _decode_google_batch_response(response_text: str) -> dict[int, str]:
    body = response_text
    if "\n\n" in body:
        body = body.split("\n\n", 1)[1]
    body = body.lstrip()
    if body.startswith(")]}'"):
        body = body.split("\n", 1)[1] if "\n" in body else body[4:]

    try:
        rows = json.loads(body.lstrip())
    except json.JSONDecodeError as exc:
        raise NewsError("La réponse Google Actualités n’est pas un JSON valide.") from exc

    decoded: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        if row[0] != "wrb.fr" and row[1] != "Fbv4je":
            continue
        result = row[2]
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except json.JSONDecodeError:
                continue
        if not isinstance(result, list) or len(result) < 2:
            continue
        if result[0] != "garturlres" or not isinstance(result[1], str):
            continue
        request_id = next(
            (value for value in reversed(row[3:]) if value is not None),
            None,
        )
        if isinstance(request_id, str) and request_id.isdigit():
            decoded[int(request_id)] = result[1]
    return decoded


def _resolve_google_news_urls(
    articles: list[Article],
) -> tuple[dict[int, str], dict[int, str]]:
    google_links = [
        (index, article.url)
        for index, article in enumerate(articles)
        if (urllib.parse.urlparse(article.url).hostname or "").casefold()
        == "news.google.com"
    ]
    if not google_links:
        return {}, {}

    resolved: dict[int, str] = {}
    errors: dict[int, str] = {}
    pending: list[tuple[int, str, str, str]] = []
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(_fetch_google_signature, url): index
            for index, url in google_links
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                signature = future.result()
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                errors[index] = str(exc)
                continue
            if signature is None:
                errors[index] = "Google Actualités n’a pas fourni les paramètres du lien."
                continue
            article_id, timestamp, signed_value = signature
            pending.append((index, article_id, timestamp, signed_value))

    if not pending:
        return resolved, errors

    envelopes = []
    for index, article_id, timestamp, signature in pending:
        request_data = [
            "garturlreq",
            GOOGLE_ARTICLE_CONTEXT,
            article_id,
            int(timestamp) if timestamp.isdigit() else timestamp,
            signature,
        ]
        envelopes.append(
            [
                "Fbv4je",
                json.dumps(request_data, separators=(",", ":")),
                None,
                str(index),
            ]
        )
    form = urllib.parse.urlencode(
        {"f.req": json.dumps([envelopes], separators=(",", ":"))}
    ).encode("utf-8")
    request = urllib.request.Request(
        GOOGLE_BATCHEXECUTE_URL,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "User-Agent": HTTP_USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        batch_response = response.read(MAX_ARTICLE_BYTES + 1).decode(
            "utf-8", errors="replace"
        )
    decoded = _decode_google_batch_response(batch_response)

    for index, _, _, _ in pending:
        url = decoded.get(index)
        if not url:
            errors[index] = "Google Actualités n’a pas renvoyé l’adresse de l’éditeur."
            continue
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            errors[index] = "Google Actualités a renvoyé une adresse non valide."
            continue
        resolved[index] = url
    return resolved, errors


def fetch_article_bodies(
    articles: list[Article],
) -> tuple[list[Article], list[str]]:
    """Fetch available article pages without blocking other feed results."""
    enriched = list(articles)
    warnings: list[str] = []
    try:
        resolved, resolution_errors = _resolve_google_news_urls(articles)
    except (NewsError, urllib.error.URLError, TimeoutError, OSError) as exc:
        warnings.append(f"Impossible de résoudre les liens Google Actualités : {exc}")
    else:
        for index, url in resolved.items():
            enriched[index] = replace(enriched[index], url=url)
        for index, error in resolution_errors.items():
            warnings.append(
                f"Impossible de trouver la page éditeur pour "
                f"{articles[index].source} : {error}"
            )

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(_fetch_article_text, article.url): index
            for index, article in enumerate(enriched)
        }
        for future in as_completed(futures):
            index = futures[future]
            article = enriched[index]
            try:
                article_text = future.result()
            except (NewsError, urllib.error.URLError, TimeoutError, OSError) as exc:
                warnings.append(
                    f"Texte intégral indisponible pour {article.source} : {exc}"
                )
                continue
            if not article_text:
                warnings.append(
                    f"Texte intégral indisponible pour {article.source} "
                    "(page inaccessible ou sans texte extractible)."
                )
                continue
            enriched[index] = replace(article, article_text=article_text)
    return enriched, warnings


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _score(
    title: str,
    description: str,
    source: str,
    category: str = DEFAULT_CATEGORY,
) -> int:
    text = f"{title} {description} {source}".casefold()
    if category == "quantum_computing":
        return len(QUANTUM_COMPUTING_PATTERN.findall(text)) * 20
    if category == "world_models":
        return len(WORLD_MODEL_PATTERN.findall(text)) * 20
    if category == "computational_engineering":
        return len(COMPUTATIONAL_ENGINEERING_PATTERN.findall(text)) * 20
    raise NewsError(f"Catégorie d’actualités inconnue : {category}")


def parse_feed(
    xml_data: bytes, category: str = DEFAULT_CATEGORY
) -> list[Article]:
    """Parse a Google News RSS response and keep stories in the chosen topic."""
    if category not in NEWS_CATEGORIES:
        raise NewsError(f"Catégorie d’actualités inconnue : {category}")
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as exc:
        raise NewsError(f"Le flux d’actualités n’est pas un XML valide : {exc}") from exc

    articles: list[Article] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not title or not url:
            continue

        source = (item.findtext("source") or "").strip()
        description = _plain_text(item.findtext("description") or "")
        relevance = _score(title, description, source, category)
        if relevance == 0:
            continue

        articles.append(
            Article(
                title=title,
                url=url,
                source=source or "Source inconnue",
                description=description,
                published_at=_parse_date(item.findtext("pubDate")),
                relevance=relevance,
            )
        )
    return articles


def _feed_url(
    query: str, locale: tuple[str, str, str] = FEED_LOCALES[0]
) -> str:
    language, region, edition = locale
    params = urllib.parse.urlencode(
        {
            "q": query,
            "hl": language,
            "gl": region,
            "ceid": edition,
        }
    )
    return f"{FEED_URL}?{params}"


def _one_month_before(now: datetime) -> datetime:
    month_index = now.year * 12 + now.month - 2
    year, month_offset = divmod(month_index, 12)
    month = month_offset + 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day)


def filter_recent_articles(
    articles: list[Article], now: datetime | None = None
) -> list[Article]:
    """Keep only articles with a known publication date in the last calendar month."""
    current_time = now or datetime.now().astimezone()
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    cutoff = _one_month_before(current_time)
    cutoff_utc = cutoff.astimezone(timezone.utc)
    current_utc = current_time.astimezone(timezone.utc)

    return [
        article
        for article in articles
        if article.published_at is not None
        and article.published_at.astimezone(timezone.utc) >= cutoff_utc
        and article.published_at.astimezone(timezone.utc) <= current_utc
    ]


def fetch_articles(
    category: str = DEFAULT_CATEGORY,
) -> tuple[list[Article], list[str]]:
    """Fetch category-specific feeds and rank recent stories by date and relevance."""
    category_config = NEWS_CATEGORIES.get(category)
    if category_config is None:
        raise NewsError(f"Catégorie d’actualités inconnue : {category}")

    by_url: dict[str, Article] = {}
    warnings: list[str] = []

    feed_searches = [
        (query, locale)
        for query in category_config.searches
        for locale in FEED_LOCALES
    ]

    def fetch_feed(query: str, locale: tuple[str, str, str]) -> list[Article]:
        request = urllib.request.Request(
            _feed_url(query, locale),
            headers={"User-Agent": HTTP_USER_AGENT},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return parse_feed(response.read(), category)

    with ThreadPoolExecutor(max_workers=FEED_MAX_WORKERS) as executor:
        futures = {
            executor.submit(fetch_feed, query, locale): (query, locale)
            for query, locale in feed_searches
        }
        for future in as_completed(futures):
            query, locale = futures[future]
            try:
                feed_articles = future.result()
            except (urllib.error.URLError, TimeoutError, OSError, NewsError) as exc:
                warnings.append(
                    f"Recherche « {query} » ({locale[2]}) : {exc}"
                )
                continue

            for article in feed_articles:
                existing = by_url.get(article.url)
                if existing is None or article.relevance > existing.relevance:
                    by_url[article.url] = article

    recent_articles = filter_recent_articles(list(by_url.values()))

    if not recent_articles:
        details = "\n".join(warnings)
        message = (
            f"Aucune nouvelle récente pertinente pour « {category_config.title} » "
            "n’a été reçue des flux internationaux."
        )
        if details:
            message = f"{message}\n{details}"
        raise NewsError(message)

    def rank(article: Article) -> tuple[float, int]:
        published = article.published_at
        publication_timestamp = (
            published.astimezone(timezone.utc).timestamp()
            if published is not None
            else float("-inf")
        )
        return publication_timestamp, article.relevance

    ranked = sorted(recent_articles, key=rank, reverse=True)
    return ranked[:MAX_ARTICLES], warnings


_TRACKING_PARAMETERS = {"fbclid", "gclid", "ocid", "oc", "ref", "cmpid", "guccounter"}
_STORY_STOPWORDS = {
    "a", "an", "the", "of", "to", "in", "on", "for", "and", "is", "at", "with",
    "le", "la", "les", "un", "une", "des", "de", "du", "et", "en", "au", "aux",
}


def _canonical_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    query = sorted(
        (key, value)
        for key, value in urllib.parse.parse_qsl(parsed.query)
        if not key.lower().startswith(("utm_", "mc_"))
        and key.lower() not in _TRACKING_PARAMETERS
    )
    suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
    return f"{host}{parsed.path.rstrip('/')}{suffix}"


def _story_tokens(article: Article) -> tuple[str, ...]:
    title = article.title
    source = article.source.strip()
    for separator in (" - ", " – ", " — ", " | "):
        suffix = separator + source
        if source and title.casefold().endswith(suffix.casefold()):
            title = title[: -len(suffix)]
            break
    text = unicodedata.normalize("NFKD", title.casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return tuple(
        token
        for token in re.findall(r"[a-z0-9]+", text)
        if token not in _STORY_STOPWORDS
    )


def same_story(first: Article, second: Article) -> bool:
    """Obvious repeats only: same page, same headline, or a near-identical headline.

    Different numbers (Q3/Q4, version 1/2) always mean different stories.
    Rewritten headlines about the same event are left to the AI.
    """
    if _canonical_url(first.url) == _canonical_url(second.url):
        return True
    first_tokens, second_tokens = _story_tokens(first), _story_tokens(second)
    if first_tokens == second_tokens and len(first_tokens) >= 3:
        return True
    first_set, second_set = set(first_tokens), set(second_tokens)
    if min(len(first_set), len(second_set)) < 5:
        return False
    first_numbers = {t for t in first_set if any(c.isdigit() for c in t)}
    second_numbers = {t for t in second_set if any(c.isdigit() for c in t)}
    if first_numbers != second_numbers:
        return False
    return len(first_set & second_set) / len(first_set | second_set) >= 0.85


def drop_repeated_stories(
    articles_by_category: dict[str, list[Article]],
) -> tuple[dict[str, list[Article]], dict[str, int]]:
    """Keep each story once in the whole report, without any AI request.

    Categories are read in tab order and articles in display order (most recent
    first), so a story stays in the first tab and at the most recent position.
    """
    kept: list[Article] = []
    result: dict[str, list[Article]] = {}
    removed: dict[str, int] = {}
    for category, articles in articles_by_category.items():
        result[category] = []
        for article in articles:
            if any(same_story(article, other) for other in kept):
                removed[category] = removed.get(category, 0) + 1
                continue
            kept.append(article)
            result[category].append(article)
    return result, removed


def summarize_from_feed(articles: list[Article]) -> list[dict[str, Any]]:
    points = []
    for index, article in enumerate(articles, start=1):
        text = article.article_text or article.description
        if article.article_text:
            sentences = re.split(r"(?<=[.!?])\s+", text.strip())
            summary = " ".join(sentences[:4]).strip()[:900]
        else:
            summary = article.description or (
                "Aucun extrait ni texte d’article n’est disponible."
            )
        points.append(
            {
                "article_index": index,
                "summary": summary,
                "provider": LOCAL_SUMMARY_PROVIDER,
            }
        )
    return points


def _summary_prompt(articles: list[Article]) -> str:
    prompt = (
        "Tu es un rédacteur scientifique prudent. Pour chaque article de la "
        "liste, peu importe la langue du texte source, rédige en français "
        "un résumé détaillé de 3 à 5 phrases. Utilise en priorité le texte "
        "de l’article; si celui-ci est vide, utilise son extrait RSS. "
        "N’ajoute aucun fait qui n’est pas présent dans ces textes. Vérifie "
        "aussi si un article reprend exactement la même nouvelle qu’un article "
        "précédent de la liste. Ne considère pas comme doublons deux articles "
        "qui partagent seulement un thème, ni un article de suivi apportant "
        "une information substantiellement nouvelle. Pour un doublon, indique "
        "dans duplicate_of l’indice du premier article qui couvre cette "
        "nouvelle; sinon, indique null. "
    )
    if any(article.already_summarized for article in articles):
        prompt += (
            "Les articles marqués deja_resume ont déjà été publiés : ne les "
            "résume pas (mets exactement \"-\" dans summary) et ne cherche pas "
            "leurs doublons entre eux. Ils servent à repérer qu’un article "
            "non marqué reprend une nouvelle déjà publiée : dans ce cas, "
            "indique son indice dans duplicate_of. "
        )
    prompt += (
        "Retourne exactement un point par article, sans en omettre ni en "
        "fusionner. Réponds uniquement en JSON avec la forme "
        '{"points":[{"article_index":1,"summary":"...","duplicate_of":null}]}. '
        "Les indices sont ceux de la liste fournie et commencent à 1."
    )
    return prompt


def _summary_request_content(articles: list[Article]) -> str:
    return json.dumps(
        [
            {"article_index": index, **_article_summary_input(article)}
            for index, article in enumerate(articles, start=1)
        ],
        ensure_ascii=False,
    )


def _article_summary_input(article: Article) -> dict[str, Any]:
    if article.already_summarized:
        return {
            "title": article.title,
            "source": article.source,
            "deja_resume": True,
        }
    return {
        "title": article.title,
        "source": article.source,
        "rss_excerpt": article.description,
        "article_text": article.article_text[:MAX_AI_INPUT_CHARS],
    }


def _complete_missing_points(
    articles: list[Article],
    validated: list[dict[str, Any]],
    summarize_subset: Any,
) -> list[dict[str, Any]]:
    """Ask once more, in a single request, only for the articles the model skipped."""
    points_by_index = {point["article_index"]: point for point in validated}
    missing_indexes = [
        index
        for index in range(1, len(articles) + 1)
        if index not in points_by_index
        and not articles[index - 1].already_summarized
    ]
    if not missing_indexes:
        return validated

    retry_points = summarize_subset([articles[index - 1] for index in missing_indexes])
    for retry_point in retry_points:
        original_index = missing_indexes[retry_point["article_index"] - 1]
        mapped_point = {**retry_point, "article_index": original_index}
        duplicate_of = retry_point.get("duplicate_of")
        if isinstance(duplicate_of, int):
            mapped_point["duplicate_of"] = missing_indexes[duplicate_of - 1]
        points_by_index[original_index] = mapped_point
    return [
        points_by_index[index]
        for index in range(1, len(articles) + 1)
        if index in points_by_index
    ]


def _summarize_with_gemini(
    articles: list[Article], api_key: str, *, retry_missing: bool = True
) -> list[dict[str, Any]]:
    base_url = os.environ.get(
        "GEMINI_API_BASE_URL",
        "https://generativelanguage.googleapis.com/v1beta",
    ).rstrip("/")
    model = os.environ.get("NEWS_AI_MODEL", "").strip() or "gemini-3.8-flash"
    payload = {
        "system_instruction": {"parts": [{"text": _summary_prompt(articles)}]},
        "contents": [
            {"role": "user", "parts": [{"text": _summary_request_content(articles)}]}
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    endpoint = (
        f"{base_url}/models/{urllib.parse.quote(model, safe='')}:generateContent"
    )
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": HTTP_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            result = json.loads(response.read())
        content = result["candidates"][0]["content"]["parts"][0]["text"]
        points = json.loads(content)["points"]
    except urllib.error.HTTPError as exc:
        raise _provider_http_error("Gemini", exc, api_key) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NewsError(f"Le service Gemini est inaccessible : {exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NewsError("La réponse de Gemini est invalide.") from exc

    validated = _validate_points(points, articles, require_all=not retry_missing)
    if not retry_missing:
        return validated
    return _complete_missing_points(
        articles,
        validated,
        lambda subset: _summarize_with_gemini(subset, api_key, retry_missing=False),
    )


def _summarize_with_chat_completions(
    articles: list[Article],
    api_key: str,
    *,
    provider: str,
    base_url: str,
    model: str,
    retry_missing: bool = True,
    waited_for_rate_limit: bool = False,
) -> list[dict[str, Any]]:
    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _summary_prompt(articles)},
            {"role": "user", "content": _summary_request_content(articles)},
        ],
    }
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": HTTP_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            result = json.loads(response.read())
        content = result["choices"][0]["message"]["content"]
        points = json.loads(content)["points"]
    except urllib.error.HTTPError as exc:
        if exc.code == 429 and not waited_for_rate_limit:
            try:
                body = exc.read()
            except OSError:
                body = b""
            finally:
                exc.close()
            wait = _rate_limit_wait_seconds(exc.headers, body)
            if wait is not None:
                time.sleep(wait)
                return _summarize_with_chat_completions(
                    articles,
                    api_key,
                    provider=provider,
                    base_url=base_url,
                    model=model,
                    retry_missing=retry_missing,
                    waited_for_rate_limit=True,
                )
            # Not worth waiting: report the error with its original details.
            exc = urllib.error.HTTPError(
                exc.url, exc.code, exc.msg, exc.headers, io.BytesIO(body)
            )
        if exc.code == 413 and len(articles) > 1:
            exc.close()
            midpoint = len(articles) // 2
            first_half = [] if all(a.already_summarized for a in articles[:midpoint]) else _summarize_with_chat_completions(
                articles[:midpoint],
                api_key,
                provider=provider,
                base_url=base_url,
                model=model,
                retry_missing=retry_missing,
                waited_for_rate_limit=waited_for_rate_limit,
            )
            second_half = [] if all(a.already_summarized for a in articles[midpoint:]) else _summarize_with_chat_completions(
                articles[midpoint:],
                api_key,
                provider=provider,
                base_url=base_url,
                model=model,
                retry_missing=retry_missing,
                waited_for_rate_limit=waited_for_rate_limit,
            )
            return first_half + [
                {
                    **point,
                    "article_index": point["article_index"] + midpoint,
                    **(
                        {"duplicate_of": point["duplicate_of"] + midpoint}
                        if isinstance(point.get("duplicate_of"), int)
                        else {}
                    ),
                }
                for point in second_half
            ]
        raise _provider_http_error(provider, exc, api_key) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NewsError(f"Le service {provider} est inaccessible : {exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NewsError(f"La réponse de {provider} est invalide.") from exc
    validated = _validate_points(
        points,
        articles,
        require_all=not retry_missing,
    )
    if not retry_missing:
        return validated
    return _complete_missing_points(
        articles,
        validated,
        lambda subset: _summarize_with_chat_completions(
            subset,
            api_key,
            provider=provider,
            base_url=base_url,
            model=model,
            retry_missing=False,
            waited_for_rate_limit=waited_for_rate_limit,
        ),
    )


def _rate_limit_wait_seconds(headers: Any, body: bytes) -> float | None:
    """Seconds to wait before retrying a 429, or None if not worth waiting.

    Reads the provider's own hint: Retry-After header, or "try again in 47.2s"
    / "in 1m2.5s" in the message.
    """
    delay: float | None = None
    retry_after = headers.get("Retry-After") if headers else None
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            delay = None
    if delay is None:
        text = body.decode("utf-8", errors="replace")
        match = re.search(
            r"try again in\s+(?:(\d+)h)?(?:(\d+)m(?!s))?(?:(\d+(?:\.\d+)?)s)?"
            r"(?:(\d+(?:\.\d+)?)ms)?",
            text,
            re.IGNORECASE,
        )
        if match and any(match.groups()):
            hours, minutes, seconds, millis = match.groups()
            delay = (
                int(hours or 0) * 3600
                + int(minutes or 0) * 60
                + float(seconds or 0)
                + float(millis or 0) / 1000
            )
    if delay is None or delay < 0 or delay > MAX_RATE_LIMIT_WAIT_SECONDS:
        return None
    return delay + 1.0


def _provider_http_error(
    provider: str, error: urllib.error.HTTPError, api_key: str
) -> NewsError:
    detail = ""
    try:
        response_body = error.read()
    except OSError:
        response_body = b""
    finally:
        error.close()

    if response_body:
        try:
            error_data = json.loads(response_body)
        except (TypeError, ValueError, json.JSONDecodeError):
            detail = response_body.decode("utf-8", errors="replace").strip()
        else:
            if isinstance(error_data, dict):
                error_value = error_data.get("error", error_data)
                if isinstance(error_value, dict):
                    detail = str(
                        error_value.get("message")
                        or error_value.get("detail")
                        or error_value.get("error")
                        or ""
                    )
                elif isinstance(error_value, str):
                    detail = error_value

    if api_key:
        detail = detail.replace(api_key, "[clé masquée]")
    detail = re.sub(r"\s+", " ", detail).strip()
    cloudflare_1010 = bool(
        re.search(
            r"(?:error\s*)?code\s*[:#]?\s*1010\b|\berror\s+1010\b",
            detail,
            re.IGNORECASE,
        )
    )

    message = f"{provider} a répondu HTTP {error.code}"
    if detail:
        message += f" : {detail[:400]}"
    if error.code == 403:
        if cloudflare_1010:
            message += (
                ". Le code Cloudflare 1010 indique un blocage de la requête "
                "selon la signature du client; il ne prouve pas que la clé "
                "ou le projet est incorrect."
            )
            ray_id = error.headers.get("CF-Ray") if error.headers else None
            if ray_id:
                message += f" Identifiant Cloudflare (Ray ID) : {ray_id}."
            message += (
                " Essayez un autre réseau, sans VPN ni proxy si possible. "
                "Si le blocage persiste, contactez le support Groq avec "
                "le Ray ID, jamais avec la clé API."
            )
        else:
            message += (
                ". Vérifiez que la clé API est active, qu’elle appartient au bon "
                "compte/projet et que ce compte a accès à l’API et au modèle."
            )
    elif error.code == 429:
        message += (
            ". La limite de requêtes ou de quota est atteinte; l’application "
            "essaie le fournisseur suivant."
        )
    elif error.code == 503:
        message += (
            ". Le service est temporairement indisponible; l’application "
            "essaie le fournisseur suivant."
        )
    elif error.code == 413:
        message += (
            ". Même une requête réduite à un seul article dépasse la limite "
            "du modèle; raccourcissez le texte de l’article ou configurez "
            "un modèle avec une limite de contexte plus élevée."
        )
    return NewsError(message)


def summarize_with_ai(articles: list[Article]) -> list[dict[str, Any]]:
    """Try Groq, Mistral, then Gemini before legacy provider configuration."""
    mistral_key = os.environ.get("MISTRAL_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()

    providers: list[tuple[str, str, str, str]] = []
    if groq_key:
        providers.append(
            (
                "Groq",
                groq_key,
                os.environ.get("GROQ_API_BASE_URL", "").strip()
                or "https://api.groq.com/openai/v1",
                os.environ.get("GROQ_MODEL", "").strip()
                or "openai/gpt-oss-120b",
            )
        )
    if mistral_key:
        providers.append(
            (
                "Mistral",
                mistral_key,
                os.environ.get("MISTRAL_API_BASE_URL", "").strip()
                or "https://api.mistral.ai/v1",
                os.environ.get("MISTRAL_MODEL", "").strip()
                or "mistral-small-latest",
            )
        )
    if gemini_key:
        providers.append(("Gemini", gemini_key, "", ""))

    provider_errors: list[str] = []
    for provider, api_key, base_url, model in providers:
        try:
            if provider == "Gemini":
                points = _summarize_with_gemini(articles, api_key)
            else:
                points = _summarize_with_chat_completions(
                    articles,
                    api_key,
                    provider=provider,
                    base_url=base_url,
                    model=model,
                )
            return _label_summary_provider(points, provider)
        except NewsError as exc:
            provider_errors.append(f"{provider} indisponible : {exc}")

    if provider_errors:
        raise NewsError(" ".join(provider_errors))

    provider = os.environ.get("NEWS_AI_PROVIDER", "").strip().casefold()
    api_key = os.environ.get("NEWS_AI_API_KEY", "").strip()
    if not provider:
        if gemini_key:
            provider = "gemini"
        elif api_key:
            provider = "openai"
        else:
            return summarize_from_feed(articles)

    if provider == "gemini":
        if not gemini_key:
            raise NewsError("La clé Gemini est introuvable (GEMINI_API_KEY).")
        return _label_summary_provider(
            _summarize_with_gemini(articles, gemini_key), "Gemini"
        )
    if provider != "openai":
        raise NewsError(
            "Fournisseur IA inconnu. Choisissez 'gemini' ou 'openai' "
            "dans NEWS_AI_PROVIDER."
        )
    if not api_key:
        raise NewsError("La clé OpenAI est introuvable (NEWS_AI_API_KEY).")

    return _label_summary_provider(
        _summarize_with_chat_completions(
            articles,
            api_key,
            provider="OpenAI",
            base_url=os.environ.get(
                "NEWS_AI_BASE_URL", "https://api.openai.com/v1"
            ),
            model=os.environ.get("NEWS_AI_MODEL", "gpt-4o-mini"),
        ),
        "OpenAI",
    )


def _label_summary_provider(
    points: list[dict[str, Any]], provider: str
) -> list[dict[str, Any]]:
    return [{**point, "provider": provider} for point in points]


def _validate_points(
    points: Any,
    articles: list[Article],
    *,
    require_all: bool = True,
) -> list[dict[str, Any]]:
    if not isinstance(points, list):
        raise NewsError("Le rapport du service IA ne contient pas une liste de points.")

    validated: list[dict[str, Any]] = []
    seen: set[int] = set()
    for point in points:
        if not isinstance(point, dict):
            continue
        article_index = point.get("article_index")
        summary = point.get("summary")
        duplicate_of = point.get("duplicate_of")
        if (
            isinstance(article_index, int)
            and not isinstance(article_index, bool)
            and 1 <= article_index <= len(articles)
            and article_index not in seen
            and isinstance(summary, str)
            and summary.strip()
        ):
            # Dropping a usable summary because of its duplicate flag would
            # cost another AI request: an absent or invalid duplicate_of just
            # means "keep the article visible".
            if (
                not isinstance(duplicate_of, int)
                or isinstance(duplicate_of, bool)
                or not 1 <= duplicate_of < article_index
            ):
                duplicate_of = None
            validated_point = {
                "article_index": article_index,
                "summary": summary.strip(),
                "duplicate_of": duplicate_of,
            }
            validated.append(validated_point)
            seen.add(article_index)

    expected_indexes = {
        index
        for index, article in enumerate(articles, start=1)
        if not article.already_summarized
    }
    if require_all and not expected_indexes <= seen:
        missing_indexes = ", ".join(
            str(index) for index in sorted(expected_indexes - seen)
        )
        raise NewsError(
            "Le rapport IA ne contient pas un résumé et un contrôle des "
            "doublons pour chaque article "
            f"(indices manquants : {missing_indexes})."
        )
    return validated


def _summary_cache_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base_dir = (
        Path(local_app_data)
        if local_app_data
        else Path.home() / "AppData" / "Local"
    )
    return base_dir / "VeilleActualites" / "summary_cache.json"


def _load_summary_cache() -> dict[str, dict[str, Any]]:
    path = _summary_cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Local excerpts saved by earlier versions must not block a real AI summary.
    return {
        url: entry
        for url, entry in data.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("summary"), str)
        and entry.get("provider") != LOCAL_SUMMARY_PROVIDER
    }


def _save_summary_cache(cache: dict[str, dict[str, Any]]) -> None:
    path = _summary_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        trimmed = dict(list(cache.items())[-300:])
        path.write_text(
            json.dumps(trimmed, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def summarize_categories_with_ai(
    articles_by_category: dict[str, list[Article]],
    *,
    use_cache: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Summarize all categories in a single AI call using a local URL cache.

    Articles already in the cache are not summarized again, but their titles
    travel in the same request so that a new article repeating one of them is
    recognised as a duplicate. Each point carries a ``story_key`` shared by
    every article telling the same story, across categories.
    """
    cache = _load_summary_cache() if use_cache else {}

    new_articles: list[Article] = []
    context_articles: list[Article] = []
    seen_urls: set[str] = set()
    for articles in articles_by_category.values():
        for article in articles:
            if article.url in seen_urls:
                continue
            seen_urls.add(article.url)
            if article.url in cache:
                context_articles.append(replace(article, already_summarized=True))
            else:
                new_articles.append(article)

    # Already published articles come first: a new article repeating one of
    # them points back to it, so the story keeps its original place.
    batch = context_articles + new_articles
    context_count = len(context_articles)
    batch_results_by_url: dict[str, dict[str, Any]] = {}
    cache_changed = False

    def story_root(url: str) -> str:
        known = batch_results_by_url.get(url) or cache.get(url) or {}
        return known.get("duplicate_of_url") or url

    if new_articles:
        batch_points = sorted(
            summarize_with_ai(batch), key=lambda point: point["article_index"]
        )
        for point in batch_points:
            idx = point["article_index"] - 1
            article = batch[idx]
            duplicate_of = point.get("duplicate_of")
            duplicate_url = (
                story_root(batch[duplicate_of - 1].url)
                if isinstance(duplicate_of, int) and 1 <= duplicate_of <= len(batch)
                else None
            )
            if duplicate_url == article.url:
                duplicate_url = None
            if idx < context_count:
                # Already summarized: only remember a newly spotted repeat.
                if use_cache and duplicate_url and not cache[article.url].get(
                    "duplicate_of_url"
                ):
                    cache[article.url] = {
                        **cache[article.url],
                        "duplicate_of_url": duplicate_url,
                    }
                    cache_changed = True
                continue
            entry = {
                "summary": point["summary"],
                "provider": point.get("provider", "IA"),
                "duplicate_of_url": duplicate_url,
            }
            batch_results_by_url[article.url] = entry
            # Local excerpts are shown now but never remembered, so a later
            # refresh with a configured AI key summarizes them for real.
            if use_cache and entry["provider"] != LOCAL_SUMMARY_PROVIDER:
                cache[article.url] = entry
                cache_changed = True

        if cache_changed:
            _save_summary_cache(cache)

    results_by_category: dict[str, list[dict[str, Any]]] = {}
    for category, articles in articles_by_category.items():
        url_to_local_index = {
            article.url: index for index, article in enumerate(articles, start=1)
        }
        category_points: list[dict[str, Any]] = []
        for index, article in enumerate(articles, start=1):
            entry = batch_results_by_url.get(article.url) or cache.get(article.url)
            if not entry:
                continue
            dup_url = entry.get("duplicate_of_url")
            local_dup = url_to_local_index.get(dup_url) if dup_url else None
            if not isinstance(local_dup, int) or local_dup >= index:
                local_dup = None

            category_points.append(
                {
                    "article_index": index,
                    "summary": entry["summary"],
                    "provider": entry.get("provider", "Cache local"),
                    "duplicate_of": local_dup,
                    "story_key": dup_url or article.url,
                }
            )
        results_by_category[category] = category_points

    return results_by_category
