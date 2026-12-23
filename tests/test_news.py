from __future__ import annotations

import json
import io
import queue
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import urllib.error
import urllib.parse
from unittest.mock import MagicMock, patch

from app import (
    NewsWidget,
    _already_opened_today,
    _mark_opened_today,
    main,
    scheduled_delay_ms,
)
import news
from news import (
    Article,
    drop_repeated_stories,
    same_story,
    LOCAL_SUMMARY_PROVIDER,
    NEWS_CATEGORIES,
    NewsCategory,
    NewsError,
    _decode_google_batch_response,
    _feed_url,
    _fetch_article_text,
    extract_article_text,
    fetch_articles,
    fetch_article_bodies,
    filter_recent_articles,
    parse_feed,
    _provider_http_error,
    summarize_from_feed,
    summarize_categories_with_ai,
    summarize_with_ai,
)


class ParseFeedTests(unittest.TestCase):
    def test_parses_relevant_story_and_removes_markup(self) -> None:
        feed = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><item>
          <title>Quantum computing advances quantum processor design</title>
          <link>https://example.org/story</link>
          <description>&lt;p&gt;A new quantum computing method for scalable processors.&lt;/p&gt;</description>
          <source>Research News</source>
          <pubDate>Thu, 15 Oct 2026 17:14:33 GMT</pubDate>
        </item></channel></rss>"""

        articles = parse_feed(feed)

        self.assertEqual(len(articles), 1)
        self.assertEqual(
            articles[0].title,
            "Quantum computing advances quantum processor design",
        )
        self.assertEqual(
            articles[0].description,
            "A new quantum computing method for scalable processors.",
        )
        self.assertEqual(articles[0].source, "Research News")
        self.assertGreater(articles[0].relevance, 0)
        self.assertIsNotNone(articles[0].published_at)

    def test_quantum_tab_excludes_stories_without_quantum_computing(self) -> None:
        feed = b"""<rss><channel>
        <item><title>Quantum biology research</title>
          <link>https://example.org/quantum</link></item>
        <item><title>New genomics database</title>
          <link>https://example.org/genomics</link></item>
        </channel></rss>"""

        self.assertEqual(parse_feed(feed), [])

    def test_quantum_tab_prioritizes_quantum_computing(self) -> None:
        feed = b"""<rss><channel><item>
          <title>Quantum computing and quantum algorithms</title>
          <link>https://example.org/computing</link>
        </item><item>
          <title>Quantum computing hardware</title>
          <link>https://example.org/hardware</link>
        </item></channel></rss>"""

        articles = parse_feed(feed)

        self.assertGreater(articles[0].relevance, articles[1].relevance)

    def test_world_models_tab_only_keeps_world_model_stories(self) -> None:
        feed = b"""<rss><channel>
        <item><title>New world model for AI robotics</title>
          <link>https://example.org/world-model</link></item>
        <item><title>New language model for robotics</title>
          <link>https://example.org/language-model</link></item>
        </channel></rss>"""

        articles = parse_feed(feed, "world_models")

        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://example.org/world-model")

    def test_computational_engineering_tab_keeps_relevant_advances(self) -> None:
        feed = b"""<rss><channel>
        <item><title>New computational fluid dynamics method for turbine design</title>
          <link>https://example.org/cfd</link></item>
        <item><title>New general artificial intelligence model</title>
          <link>https://example.org/ai</link></item>
        </channel></rss>"""

        articles = parse_feed(feed, "computational_engineering")

        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://example.org/cfd")

    def test_computational_engineering_feed_uses_topic_searches(self) -> None:
        published = datetime.now(timezone.utc).strftime(
            "%a, %d %b %Y %H:%M:%S GMT"
        )
        feed = f"""<rss><channel><item>
        <title>New computational engineering method</title>
        <link>https://example.org/computational-engineering</link>
        <description>Advances in computational engineering simulation.</description>
        <source>Research News</source>
        <pubDate>{published}</pubDate>
        </item></channel></rss>""".encode()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = feed

        with (
            patch("news.FEED_LOCALES", (("en-US", "US", "US:en"),)),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            articles, _warnings = fetch_articles("computational_engineering")

        self.assertEqual(len(articles), 1)
        requested_queries = [
            urllib.parse.parse_qs(
                urllib.parse.urlparse(call.args[0].full_url).query
            )["q"][0]
            for call in urlopen.call_args_list
        ]
        self.assertTrue(any("computational engineering" in q for q in requested_queries))

    def test_fetch_articles_uses_searches_for_requested_category(self) -> None:
        published = datetime.now(timezone.utc).strftime(
            "%a, %d %b %Y %H:%M:%S GMT"
        )
        feed = f"""<rss><channel><item>
        <title>New world model for AI robotics</title>
        <link>https://example.org/world-model</link>
        <description>A new world model helps AI agents predict outcomes.</description>
        <source>Research News</source>
        <pubDate>{published}</pubDate>
        </item></channel></rss>""".encode()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = feed

        with (
            patch("news.FEED_LOCALES", (("en-US", "US", "US:en"),)),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            articles, _warnings = fetch_articles("world_models")

        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://example.org/world-model")
        requested_queries = [
            urllib.parse.parse_qs(
                urllib.parse.urlparse(call.args[0].full_url).query
            )["q"][0]
            for call in urlopen.call_args_list
        ]
        self.assertTrue(
            any("world model" in query for query in requested_queries)
        )

    def test_international_feed_url_uses_requested_language_and_region(self) -> None:
        url = _feed_url('"quantum biology"', ("en-GB", "GB", "GB:en"))
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)

        self.assertEqual(query["hl"], ["en-GB"])
        self.assertEqual(query["gl"], ["GB"])
        self.assertEqual(query["ceid"], ["GB:en"])

    def test_rss_request_uses_browser_user_agent(self) -> None:
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b"<rss><channel></channel></rss>"
        )

        with (
            patch(
                "news.NEWS_CATEGORIES",
                {
                    **NEWS_CATEGORIES,
                    "quantum_computing": NewsCategory(
                        "Informatique quantique",
                        ('"quantum computing"',),
                    ),
                },
            ),
            patch("news.FEED_LOCALES", (("en-US", "US", "US:en"),)),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            with self.assertRaisesRegex(NewsError, "Aucune nouvelle récente pertinente"):
                fetch_articles()

        request = urlopen.call_args.args[0]
        self.assertTrue(request.get_header("User-agent").startswith("Mozilla/5.0"))

    def test_recent_filter_keeps_only_known_dates_within_one_calendar_month(self) -> None:
        now = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)
        articles = [
            Article(
                title=f"Article {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description="",
                published_at=published_at,
                relevance=1,
            )
            for index, published_at in enumerate(
                (
                    now - timedelta(days=30),
                    now.replace(month=9, day=15),
                    None,
                    now + timedelta(minutes=1),
                )
            )
        ]

        recent = filter_recent_articles(articles, now=now)

        self.assertEqual([article.title for article in recent], ["Article 0"])

    def test_ranks_publication_date_before_relevance(self) -> None:
        now = datetime.now().astimezone()
        articles = [
            Article(
                title=title,
                url=f"https://example.org/{index}",
                source="Research News",
                description="Quantum computing research news",
                published_at=published_at,
                relevance=relevance,
            )
            for index, (title, published_at, relevance) in enumerate(
                (
                    ("Older and more relevant", now - timedelta(days=2), 100),
                    ("Newest and less relevant", now, 10),
                    ("Older, lower relevance", now - timedelta(days=2), 20),
                )
            )
        ]

        with (
            patch(
                "news.NEWS_CATEGORIES",
                {
                    **NEWS_CATEGORIES,
                    "quantum_computing": NewsCategory(
                        "Informatique quantique",
                        (),
                    ),
                },
            ),
            patch("news.FEED_LOCALES", ()),
            patch(
                "news.filter_recent_articles",
                return_value=articles,
            ),
        ):
            ranked, _ = fetch_articles()

        self.assertEqual(
            [article.title for article in ranked],
            [
                "Newest and less relevant",
                "Older and more relevant",
                "Older, lower relevance",
            ],
        )

    def test_invalid_xml_raises_a_clear_error(self) -> None:
        with self.assertRaisesRegex(NewsError, "XML valide"):
            parse_feed(b"<rss>")

    def test_extracts_article_paragraphs_without_navigation_or_scripts(self) -> None:
        page = """<!doctype html><html><body>
        <nav><p>Navigation unrelated to the article with plenty of text here.</p></nav>
        <main><article>
          <h1>Research results</h1>
          <p>The researchers report a detailed biological result from their study.</p>
          <p>A second paragraph describes how the quantum method was evaluated.</p>
          <script><p>This hidden text must never appear in the summary.</p></script>
        </article></main></body></html>"""

        text = extract_article_text(page)

        self.assertIn("detailed biological result", text)
        self.assertIn("quantum method was evaluated", text)
        self.assertNotIn("Navigation unrelated", text)
        self.assertNotIn("hidden text", text)

    def test_extracts_article_description_when_no_paragraph_is_available(self) -> None:
        page = (
            '<html><head><meta name="description" '
            'content="An article description with useful research details."/></head></html>'
        )

        self.assertEqual(
            extract_article_text(page),
            "An article description with useful research details.",
        )

    def test_does_not_treat_google_news_landing_page_as_article_text(self) -> None:
        response = MagicMock()
        response.__enter__.return_value.geturl.return_value = (
            "https://news.google.com/rss/articles/example"
        )

        with patch("news.urllib.request.urlopen", return_value=response) as urlopen:
            text = _fetch_article_text(
                "https://news.google.com/rss/articles/example"
            )

        self.assertEqual(text, "")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.get_header("User-agent"),
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36",
        )

    def test_decodes_editor_urls_from_google_news_batch_response(self) -> None:
        result = [
            [
                "wrb.fr",
                "Fbv4je",
                json.dumps(["garturlres", "https://publisher.example/article"]),
                None,
                "3",
            ]
        ]

        decoded = _decode_google_batch_response(
            ")]}'\n\n" + json.dumps(result)
        )

        self.assertEqual(decoded, {3: "https://publisher.example/article"})

    def test_resolves_google_link_before_fetching_article_body(self) -> None:
        article = Article(
            title="Quantum biology story",
            url="https://news.google.com/rss/articles/example",
            source="Research News",
            description="RSS excerpt",
            published_at=None,
            relevance=15,
        )

        with (
            patch(
                "news._resolve_google_news_urls",
                return_value=({0: "https://publisher.example/article"}, {}),
            ),
            patch(
                "news._fetch_article_text",
                return_value="The publisher's detailed article paragraph.",
            ) as fetch_text,
        ):
            articles, warnings = fetch_article_bodies([article])

        self.assertEqual(articles[0].url, "https://publisher.example/article")
        self.assertEqual(
            articles[0].article_text,
            "The publisher's detailed article paragraph.",
        )
        self.assertEqual(warnings, [])
        fetch_text.assert_called_once_with("https://publisher.example/article")

    def test_report_has_one_point_per_article_without_an_api_key(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]

        with patch.dict(
            "os.environ",
            {
                "NEWS_AI_API_KEY": "",
                "GEMINI_API_KEY": "",
                "NEWS_AI_PROVIDER": "",
            },
            clear=True,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(len(points), 5)
        self.assertEqual([point["article_index"] for point in points], [1, 2, 3, 4, 5])
        self.assertEqual(points[0]["summary"], "RSS excerpt 1")
        self.assertEqual(points[0]["provider"], "Extrait local (sans IA)")

    def test_local_summary_uses_detailed_article_text_when_available(self) -> None:
        article = Article(
            title="Quantum biology story",
            url="https://example.org/story",
            source="Research News",
            description="Short RSS excerpt.",
            published_at=None,
            relevance=15,
            article_text=(
                "Article body sentence one. "
                "Article body sentence two. "
                "Article body sentence three. "
                "Article body sentence four. "
                "Article body sentence five."
            ),
        )

        points = summarize_from_feed([article])

        self.assertEqual(len(points), 1)
        self.assertIn("Article body sentence four.", points[0]["summary"])
        self.assertNotIn("Article body sentence five.", points[0]["summary"])
        self.assertEqual(points[0]["provider"], "Extrait local (sans IA)")

    def test_uses_gemini_default_model_and_validates_its_report(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
                article_text=(
                    "Full article text with enough detail for a longer summary."
                    if index == 1
                    else ""
                ),
            )
            for index in range(1, 6)
        ]
        response_body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "points": [
                                            {
                                                "article_index": index,
                                                "summary": f"Résumé {index}",
                                                **(
                                                    {"duplicate_of": 1}
                                                    if index == 2
                                                    else {"duplicate_of": None}
                                                ),
                                            }
                                            for index in range(1, 6)
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            response_body
        ).encode("utf-8")

        with (
            patch.dict(
                "os.environ",
                {
                    "NEWS_AI_PROVIDER": "gemini",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "NEWS_AI_API_KEY": "",
                    "NEWS_AI_MODEL": "",
                },
                clear=True,
            ),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(len(points), 5)
        self.assertEqual(points[0]["provider"], "Gemini")
        self.assertEqual(points[1]["duplicate_of"], 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://generativelanguage.googleapis.com/v1beta/"
            "models/gemini-3.8-flash:generateContent",
        )
        self.assertEqual(request.get_header("X-goog-api-key"), "test-gemini-key")
        self.assertTrue(request.get_header("User-agent").startswith("Mozilla/5.0"))
        self.assertNotIn("test-gemini-key", request.full_url)
        request_body = json.loads(request.data)
        prompt_input = request_body["contents"][0]["parts"][0]["text"]
        self.assertIn("Full article text with enough detail", prompt_input)
        system_prompt = request_body["system_instruction"]["parts"][0]["text"]
        self.assertIn("rédige en français", system_prompt)
        self.assertIn("même nouvelle", system_prompt)

    def test_summarize_categories_batches_articles_and_maps_duplicates_locally(
        self,
    ) -> None:
        first = Article(
            title="Quantum computing update",
            url="https://example.org/quantum-1",
            source="Research News",
            description="First update",
            published_at=None,
            relevance=20,
        )
        duplicate = Article(
            title="Quantum computing update repeated",
            url="https://example.org/quantum-2",
            source="Research News",
            description="Same news",
            published_at=None,
            relevance=20,
        )
        other_category = Article(
            title="World model update",
            url="https://example.org/world-model",
            source="Research News",
            description="Different category",
            published_at=None,
            relevance=20,
        )
        with patch(
            "news.summarize_with_ai",
            return_value=[
                {
                    "article_index": 1,
                    "summary": "Résumé du sujet.",
                    "provider": "Groq",
                    "duplicate_of": None,
                },
                {
                    "article_index": 2,
                    "summary": "Résumé répétitif.",
                    "provider": "Groq",
                    "duplicate_of": 1,
                },
                {
                    "article_index": 3,
                    "summary": "Résumé distinct.",
                    "provider": "Groq",
                    "duplicate_of": None,
                },
            ],
        ) as summarize:
            results = summarize_categories_with_ai(
                {
                    "quantum_computing": [first, duplicate],
                    "world_models": [other_category],
                },
                use_cache=False,
            )

        summarize.assert_called_once_with([first, duplicate, other_category])
        self.assertEqual(results["quantum_computing"][1]["duplicate_of"], 1)
        self.assertEqual(results["world_models"][0]["duplicate_of"], None)
        self.assertEqual(results["world_models"][0]["article_index"], 1)

    def test_uses_mistral_first_even_if_gemini_was_previously_selected(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]
        response_body = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "points": [
                                    {
                                        "article_index": index,
                                        "summary": f"Résumé Mistral {index}",
                                        "duplicate_of": None,
                                    }
                                    for index in range(1, 6)
                                ]
                            }
                        )
                    }
                }
            ]
        }
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            response_body
        ).encode("utf-8")

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "test-mistral-key",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "NEWS_AI_PROVIDER": "gemini",
                    "MISTRAL_MODEL": "",
                    "NEWS_AI_MODEL": "gemini-3.8-flash",
                },
                clear=True,
            ),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(points[0]["summary"], "Résumé Mistral 1")
        self.assertEqual(points[0]["provider"], "Mistral")
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://api.mistral.ai/v1/chat/completions",
        )
        self.assertTrue(request.get_header("User-agent").startswith("Mozilla/5.0"))
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer test-mistral-key",
        )
        request_body = json.loads(request.data)
        self.assertEqual(request_body["model"], "mistral-small-latest")
        self.assertIn(
            "rédige en français",
            request_body["messages"][0]["content"],
        )
        self.assertNotIn("test-mistral-key", request.full_url)

    def test_falls_back_to_gemini_when_mistral_fails(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]
        gemini_points = [
            {"article_index": index, "summary": f"Résumé Gemini {index}"}
            for index in range(1, 6)
        ]

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "test-mistral-key",
                    "GEMINI_API_KEY": "test-gemini-key",
                },
                clear=True,
            ),
            patch(
                "news._summarize_with_chat_completions",
                side_effect=NewsError("Mistral a répondu HTTP 503."),
            ) as mistral,
            patch(
                "news._summarize_with_gemini",
                return_value=gemini_points,
            ) as gemini,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(
            points,
            [{**point, "provider": "Gemini"} for point in gemini_points],
        )
        mistral.assert_called_once()
        gemini.assert_called_once_with(articles, "test-gemini-key")

    def test_tries_groq_first_then_falls_back_to_mistral(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]
        mistral_points = [
            {"article_index": index, "summary": f"Résumé Mistral {index}"}
            for index in range(1, 6)
        ]

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "test-mistral-key",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "GROQ_API_KEY": "test-groq-key",
                    "MISTRAL_MODEL": "",
                    "MISTRAL_API_BASE_URL": "",
                    "GEMINI_API_BASE_URL": "",
                    "GROQ_MODEL": "",
                    "GROQ_API_BASE_URL": "",
                },
                clear=True,
            ),
            patch(
                "news._summarize_with_chat_completions",
                side_effect=[
                    NewsError("Groq a répondu HTTP 403."),
                    mistral_points,
                ],
            ) as chat_completion,
            patch(
                "news._summarize_with_gemini",
                side_effect=NewsError("Gemini a répondu HTTP 503."),
            ) as gemini,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(
            points,
            [{**point, "provider": "Mistral"} for point in mistral_points],
        )
        self.assertEqual(chat_completion.call_count, 2)
        self.assertEqual(
            chat_completion.call_args_list[0].kwargs,
            {
                "provider": "Groq",
                "base_url": "https://api.groq.com/openai/v1",
                "model": "openai/gpt-oss-120b",
            },
        )
        self.assertEqual(
            chat_completion.call_args_list[1].args[1],
            "test-mistral-key",
        )
        self.assertEqual(
            chat_completion.call_args_list[1].kwargs,
            {
                "provider": "Mistral",
                "base_url": "https://api.mistral.ai/v1",
                "model": "mistral-small-latest",
            },
        )
        gemini.assert_not_called()

    def test_uses_groq_when_only_the_groq_key_is_configured(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]
        response_body = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "points": [
                                    {
                                        "article_index": index,
                                        "summary": f"Résumé Groq {index}",
                                        "duplicate_of": None,
                                    }
                                    for index in range(1, 6)
                                ]
                            }
                        )
                    }
                }
            ]
        }
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            response_body
        ).encode("utf-8")

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "",
                    "GEMINI_API_KEY": "",
                    "GROQ_API_KEY": "test-groq-key",
                    "GROQ_API_BASE_URL": "",
                    "GROQ_MODEL": "",
                    "NEWS_AI_PROVIDER": "",
                },
                clear=True,
            ),
            patch("news.urllib.request.urlopen", return_value=response) as urlopen,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(points[0]["summary"], "Résumé Groq 1")
        self.assertEqual(points[0]["provider"], "Groq")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://api.groq.com/openai/v1/chat/completions",
        )
        self.assertTrue(request.get_header("User-agent").startswith("Mozilla/5.0"))
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer test-groq-key",
        )
        self.assertNotIn("test-groq-key", request.full_url)
        self.assertEqual(
            json.loads(request.data)["model"],
            "openai/gpt-oss-120b",
        )

    def test_retries_only_articles_missing_from_groq_response(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 3)
        ]

        def response_with_points(points: list[dict[str, object]]) -> MagicMock:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({"points": points})
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            return response

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "",
                    "GEMINI_API_KEY": "",
                    "GROQ_API_KEY": "test-groq-key",
                    "GROQ_API_BASE_URL": "",
                    "GROQ_MODEL": "",
                    "NEWS_AI_PROVIDER": "",
                },
                clear=True,
            ),
            patch(
                "news.urllib.request.urlopen",
                side_effect=[
                    response_with_points(
                        [
                            {
                                "article_index": 1,
                                "summary": "Résumé du premier.",
                                "duplicate_of": None,
                            }
                        ]
                    ),
                    response_with_points(
                        [
                            {
                                "article_index": 1,
                                "summary": "Résumé du second.",
                                "duplicate_of": None,
                            }
                        ]
                    ),
                ],
            ) as urlopen,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(
            points,
            [
                {
                    "article_index": 1,
                    "summary": "Résumé du premier.",
                    "duplicate_of": None,
                    "provider": "Groq",
                },
                {
                    "article_index": 2,
                    "summary": "Résumé du second.",
                    "duplicate_of": None,
                    "provider": "Groq",
                },
            ],
        )
        self.assertEqual(urlopen.call_count, 2)
        retry_payload = json.loads(urlopen.call_args_list[1].args[0].data)
        retry_articles = json.loads(retry_payload["messages"][1]["content"])
        self.assertEqual(len(retry_articles), 1)
        self.assertEqual(retry_articles[0]["title"], "Quantum biology story 2")

    def test_splits_groq_requests_after_http_413_and_restores_article_indexes(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 3)
        ]

        def response_for(summary: str) -> MagicMock:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "points": [
                                            {
                                                "article_index": 1,
                                                "summary": summary,
                                                "duplicate_of": None,
                                            }
                                        ]
                                    }
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            return response

        too_large = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            413,
            "Request too large",
            {},
            io.BytesIO(b'{"error":{"message":"Request too large"}}'),
        )
        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "",
                    "GEMINI_API_KEY": "",
                    "GROQ_API_KEY": "test-groq-key",
                    "GROQ_API_BASE_URL": "",
                    "GROQ_MODEL": "",
                    "NEWS_AI_PROVIDER": "",
                },
                clear=True,
            ),
            patch(
                "news.urllib.request.urlopen",
                side_effect=[
                    too_large,
                    response_for("Résumé un."),
                    response_for("Résumé deux."),
                ],
            ) as urlopen,
        ):
            points = summarize_with_ai(articles)

        self.assertEqual(
            points,
            [
                {
                    "article_index": 1,
                    "summary": "Résumé un.",
                    "duplicate_of": None,
                    "provider": "Groq",
                },
                {
                    "article_index": 2,
                    "summary": "Résumé deux.",
                    "duplicate_of": None,
                    "provider": "Groq",
                },
            ],
        )
        self.assertEqual(urlopen.call_count, 3)
        first_payload = json.loads(urlopen.call_args_list[0].args[0].data)
        first_request_articles = json.loads(first_payload["messages"][1]["content"])
        self.assertEqual(len(first_request_articles), 2)
        for call, expected_title in zip(
            urlopen.call_args_list[1:],
            ("Quantum biology story 1", "Quantum biology story 2"),
        ):
            payload = json.loads(call.args[0].data)
            request_articles = json.loads(payload["messages"][1]["content"])
            self.assertEqual(len(request_articles), 1)
            self.assertEqual(request_articles[0]["title"], expected_title)

    def test_reports_all_provider_failures_when_fallbacks_fail(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "test-mistral-key",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "GROQ_API_KEY": "test-groq-key",
                },
                clear=True,
            ),
            patch(
                "news._summarize_with_chat_completions",
                side_effect=[
                    NewsError("Groq a répondu HTTP 503."),
                    NewsError("Mistral a répondu HTTP 429."),
                ],
            ),
            patch(
                "news._summarize_with_gemini",
                side_effect=NewsError("Gemini a répondu HTTP 503."),
            ),
        ):
            with self.assertRaisesRegex(
                NewsError,
                "Groq indisponible.*Mistral indisponible.*Gemini indisponible",
            ):
                summarize_with_ai(articles)

    def test_includes_gemini_error_details_without_exposing_api_key(self) -> None:
        articles = [
            Article(
                title=f"Quantum biology story {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"RSS excerpt {index}",
                published_at=None,
                relevance=15,
            )
            for index in range(1, 6)
        ]
        error_body = json.dumps(
            {"error": {"message": "The requested model is unavailable."}}
        ).encode("utf-8")
        http_error = urllib.error.HTTPError(
            "https://example.org/gemini",
            404,
            "Not Found",
            {},
            io.BytesIO(error_body),
        )

        with (
            patch.dict(
                "os.environ",
                {
                    "NEWS_AI_PROVIDER": "gemini",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "NEWS_AI_API_KEY": "",
                },
                clear=True,
            ),
            patch("news.urllib.request.urlopen", side_effect=http_error),
        ):
            with self.assertRaisesRegex(
                NewsError, "HTTP 404 : The requested model is unavailable"
            ) as raised:
                summarize_with_ai(articles)

        self.assertNotIn("test-gemini-key", str(raised.exception))

    def test_groq_403_error_explains_access_checks_and_keeps_provider_detail(self) -> None:
        error_body = json.dumps(
            {"error": {"message": "The API key is not authorized."}}
        ).encode("utf-8")
        http_error = urllib.error.HTTPError(
            "https://example.org/groq",
            403,
            "Forbidden",
            {},
            io.BytesIO(error_body),
        )

        error = _provider_http_error("Groq", http_error, "test-groq-key")

        self.assertIn("HTTP 403", str(error))
        self.assertIn("The API key is not authorized.", str(error))
        self.assertIn("Vérifiez que la clé API est active", str(error))
        self.assertNotIn("test-groq-key", str(error))

    def test_groq_cloudflare_1010_does_not_blame_api_key(self) -> None:
        error_body = b"<html><body>Sorry, you have been blocked. Error code: 1010</body></html>"
        http_error = urllib.error.HTTPError(
            "https://api.groq.com/openai/v1/chat/completions",
            403,
            "Forbidden",
            {"CF-Ray": "test-ray-123"},
            io.BytesIO(error_body),
        )

        error = _provider_http_error("Groq", http_error, "test-groq-key")

        self.assertIn("Cloudflare 1010", str(error))
        self.assertIn("ne prouve pas que la clé ou le projet est incorrect", str(error))
        self.assertIn("test-ray-123", str(error))
        self.assertIn("Ray ID", str(error))
        self.assertNotIn("Vérifiez que la clé API est active", str(error))
        self.assertNotIn("test-groq-key", str(error))


class WindowVisibilityTests(unittest.TestCase):
    def _widget_with_results(self, result: tuple[str, object]) -> NewsWidget:
        widget = NewsWidget.__new__(NewsWidget)
        widget.root = MagicMock()
        widget.window_visible = False
        widget.results = queue.Queue()
        widget.results.put(result)
        widget.refresh_button = MagicMock()
        widget.status = MagicMock()
        widget.loading_indicator = MagicMock()
        widget._display_report = MagicMock()
        return widget

    def test_first_window_reveal_waits_until_report_is_rendered(self) -> None:
        events: list[str] = []
        widget = self._widget_with_results(
            ("success", [("quantum_computing", [], [], [])])
        )
        widget._display_report.side_effect = lambda *_args: events.append("render")
        widget.root.deiconify.side_effect = lambda: events.append("show")

        widget._poll_results()

        self.assertEqual(events, ["render", "show"])
        self.assertTrue(widget.window_visible)
        widget.loading_indicator.stop.assert_called_once()
        widget.loading_indicator.pack_forget.assert_called_once()

    def test_first_window_stays_hidden_while_results_are_pending(self) -> None:
        widget = self._widget_with_results(
            ("success", [("quantum_computing", [], [], [])])
        )
        widget.results = queue.Queue()

        widget._poll_results()

        widget.root.deiconify.assert_not_called()
        self.assertFalse(widget.window_visible)

    def test_refresh_starts_loading_animation(self) -> None:
        widget = self._widget_with_results(
            ("success", [("quantum_computing", [], [], [])])
        )
        with patch("app.threading.Thread") as thread:
            widget.refresh()

        widget.loading_indicator.start.assert_called_once_with(12)
        widget.status.configure.assert_called_once_with(
            text="Recherche des nouvelles…"
        )
        thread.return_value.start.assert_called_once()

    def test_article_display_names_the_summary_provider(self) -> None:
        widget = NewsWidget.__new__(NewsWidget)
        report = MagicMock()
        widget.reports = {"quantum_computing": report}
        widget._insert_link = MagicMock()
        article = Article(
            title="Quantum biology story",
            url="https://example.org/story",
            source="Research News",
            description="RSS excerpt",
            published_at=None,
            relevance=15,
        )

        widget._display_report(
            "quantum_computing",
            [article],
            [
                {
                    "article_index": 1,
                    "summary": "Résumé scientifique détaillé.",
                    "provider": "Groq",
                }
            ],
            [],
        )

        rendered_text = "".join(
            call.args[1]
            for call in report.insert.call_args_list
            if len(call.args) > 1 and isinstance(call.args[1], str)
        )
        self.assertIn("Résumé par : Groq", rendered_text)
        self.assertIn("Résumé scientifique détaillé.", rendered_text)

    def test_news_load_populates_both_categories_independently(self) -> None:
        widget = NewsWidget.__new__(NewsWidget)
        widget.results = queue.Queue()
        article = Article(
            title="Quantum computing advances",
            url="https://example.org/quantum",
            source="Research News",
            description="A quantum computing update.",
            published_at=None,
            relevance=20,
        )

        with (
            patch(
                "app.fetch_articles",
                side_effect=[
                    ([article], []),
                    NewsError("No recent world-model news."),
                    NewsError("No recent computational-engineering news."),
                ],
            ) as fetch,
            patch(
                "app.fetch_article_bodies",
                return_value=([article], []),
            ),
            patch(
                "app.summarize_categories_with_ai",
                return_value={
                    "quantum_computing": [
                        {
                            "article_index": 1,
                            "summary": "Résumé IA.",
                            "provider": "Groq",
                        }
                    ],
                    "world_models": [],
                    "computational_engineering": [],
                },
            ) as summarize_categories,
        ):
            widget._load_news()

        fetch.assert_any_call("quantum_computing")
        fetch.assert_any_call("world_models")
        summarize_categories.assert_called_once()
        result_type, results = widget.results.get_nowait()
        self.assertEqual(result_type, "success")
        self.assertEqual(results[0][0], "quantum_computing")
        self.assertEqual(results[0][1], [article])
        self.assertEqual(results[1][0], "world_models")
        self.assertEqual(results[1][1], [])
        self.assertIn("No recent world-model news.", results[1][3][0])
        self.assertEqual(results[2][0], "computational_engineering")
        self.assertEqual(results[2][1], [])
        self.assertIn("No recent computational-engineering news.", results[2][3][0])

    def test_news_load_hides_ai_marked_duplicates_and_remaps_summary_indexes(
        self,
    ) -> None:
        widget = NewsWidget.__new__(NewsWidget)
        widget.results = queue.Queue()
        articles = [
            Article(
                title=f"Quantum computing update {index}",
                url=f"https://example.org/{index}",
                source="Research News",
                description=f"Update {index}",
                published_at=None,
                relevance=20,
            )
            for index in range(1, 4)
        ]
        points = [
            {
                "article_index": 1,
                "summary": "Résumé du sujet commun.",
                "provider": "Groq",
            },
            {
                "article_index": 2,
                "summary": "Résumé répétitif.",
                "provider": "Groq",
                "duplicate_of": 1,
            },
            {
                "article_index": 3,
                "summary": "Résumé d’un autre sujet.",
                "provider": "Groq",
            },
        ]

        with (
            patch(
                "app.fetch_articles",
                side_effect=[
                    (articles, []),
                    NewsError("No recent world-model news."),
                    NewsError("No recent computational-engineering news."),
                ],
            ),
            patch("app.fetch_article_bodies", return_value=(articles, [])),
            patch(
                "app.summarize_categories_with_ai",
                return_value={
                    "quantum_computing": points,
                    "world_models": [],
                    "computational_engineering": [],
                },
            ),
        ):
            widget._load_news()

        _result_type, results = widget.results.get_nowait()
        self.assertEqual(
            [article.title for article in results[0][1]],
            ["Quantum computing update 1", "Quantum computing update 3"],
        )
        self.assertEqual(
            [point["article_index"] for point in results[0][2]],
            [1, 2],
        )
        self.assertIn("1 article(s) masqué(s)", results[0][3][-1])


class StartupTests(unittest.TestCase):
    def test_manual_launch_shows_the_window_with_loading_indicator(self) -> None:
        with (
            patch("app.argparse.ArgumentParser") as argument_parser,
            patch("app.tk.Tk") as tk_root,
            patch("app.NewsWidget") as widget_class,
        ):
            argument_parser.return_value.parse_args.return_value = SimpleNamespace(
                scheduled=False
            )
            root = tk_root.return_value

            main()

        root.withdraw.assert_called_once()
        widget_class.assert_called_once_with(root, show_loading_on_start=True)
        root.mainloop.assert_called_once()


class ScheduledDelayTests(unittest.TestCase):
    def test_waits_until_eleven_before_opening(self) -> None:
        now = datetime(2026, 10, 16, 10, 30, tzinfo=timezone.utc)

        self.assertEqual(scheduled_delay_ms(now), 30 * 60 * 1000)

    def test_opens_immediately_at_or_after_eleven(self) -> None:
        now = datetime(2026, 10, 16, 11, 0, tzinfo=timezone.utc)

        self.assertEqual(scheduled_delay_ms(now), 0)

    def test_records_automatic_opening_for_the_current_day(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict("os.environ", {"LOCALAPPDATA": temporary_directory}):
                self.assertFalse(_already_opened_today())
                _mark_opened_today()
                self.assertTrue(_already_opened_today())
                marker = Path(temporary_directory) / (
                    "VeilleActualites/last-opened.txt"
                )
                self.assertEqual(
                    marker.read_text(encoding="utf-8"),
                    datetime.now().astimezone().date().isoformat(),
                )


def _story(index: int) -> Article:
    return Article(
        title=f"Quantum computing story {index}",
        url=f"https://example.org/story-{index}",
        source="Research News",
        description=f"RSS excerpt {index}",
        published_at=None,
        relevance=20,
    )


def _chat_response(points: list[dict[str, object]]) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(
        {"choices": [{"message": {"content": json.dumps({"points": points})}}]}
    ).encode("utf-8")
    return response


def _gemini_response(points: list[dict[str, object]]) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(
        {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps({"points": points})}]}}
            ]
        }
    ).encode("utf-8")
    return response


GROQ_ONLY_ENVIRONMENT = {
    "MISTRAL_API_KEY": "",
    "GEMINI_API_KEY": "",
    "GROQ_API_KEY": "test-groq-key",
    "GROQ_API_BASE_URL": "",
    "GROQ_MODEL": "",
    "NEWS_AI_PROVIDER": "",
}


class FewerAiRequestsTests(unittest.TestCase):
    def test_sloppy_duplicate_flags_do_not_cost_a_second_request(self) -> None:
        articles = [_story(index) for index in range(1, 4)]
        points = [
            {"article_index": 1, "summary": "Un"},
            {"article_index": 2, "summary": "Deux", "duplicate_of": 99},
            {"article_index": 3, "summary": "Trois", "duplicate_of": "1"},
        ]

        with (
            patch.dict("os.environ", GROQ_ONLY_ENVIRONMENT, clear=True),
            patch(
                "news.urllib.request.urlopen",
                return_value=_chat_response(points),
            ) as urlopen,
        ):
            result = summarize_with_ai(articles)

        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual([point["summary"] for point in result], ["Un", "Deux", "Trois"])
        self.assertEqual([point["duplicate_of"] for point in result], [None] * 3)

    def test_retry_maps_points_returned_out_of_order(self) -> None:
        articles = [_story(index) for index in range(1, 4)]
        first = [{"article_index": 1, "summary": "Un", "duplicate_of": None}]
        retry = [
            {"article_index": 2, "summary": "Trois", "duplicate_of": None},
            {"article_index": 1, "summary": "Deux", "duplicate_of": None},
        ]

        with (
            patch.dict("os.environ", GROQ_ONLY_ENVIRONMENT, clear=True),
            patch(
                "news.urllib.request.urlopen",
                side_effect=[_chat_response(first), _chat_response(retry)],
            ) as urlopen,
        ):
            result = summarize_with_ai(articles)

        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(
            {point["article_index"]: point["summary"] for point in result},
            {1: "Un", 2: "Deux", 3: "Trois"},
        )

    def test_gemini_asks_again_only_for_skipped_articles(self) -> None:
        articles = [_story(index) for index in range(1, 4)]
        first = [
            {"article_index": 1, "summary": "Un", "duplicate_of": None},
            {"article_index": 3, "summary": "Trois", "duplicate_of": None},
        ]
        retry = [{"article_index": 1, "summary": "Deux", "duplicate_of": None}]

        with (
            patch.dict(
                "os.environ",
                {
                    "MISTRAL_API_KEY": "",
                    "GROQ_API_KEY": "",
                    "GEMINI_API_KEY": "test-gemini-key",
                    "NEWS_AI_MODEL": "",
                },
                clear=True,
            ),
            patch(
                "news.urllib.request.urlopen",
                side_effect=[_gemini_response(first), _gemini_response(retry)],
            ) as urlopen,
        ):
            result = summarize_with_ai(articles)

        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(
            {point["article_index"]: point["summary"] for point in result},
            {1: "Un", 2: "Deux", 3: "Trois"},
        )
        retry_input = json.loads(
            json.loads(urlopen.call_args_list[1].args[0].data)["contents"][0][
                "parts"
            ][0]["text"]
        )
        self.assertEqual([item["title"] for item in retry_input], [articles[1].title])


class SummaryUrlCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache_path = Path(directory.name) / "summary_cache.json"
        patcher = patch("news._summary_cache_path", return_value=self.cache_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.articles = {"quantum_computing": [_story(1), _story(2)]}

    @staticmethod
    def _points(provider: str) -> list[dict[str, object]]:
        return [
            {
                "article_index": index,
                "summary": f"Résumé {index}",
                "provider": provider,
                "duplicate_of": None,
            }
            for index in (1, 2)
        ]

    def test_ai_summaries_are_reused_without_another_request(self) -> None:
        with patch(
            "news.summarize_with_ai", return_value=self._points("Groq")
        ) as summarize:
            first = summarize_categories_with_ai(self.articles)
            second = summarize_categories_with_ai(self.articles)

        summarize.assert_called_once()
        self.assertEqual(second, first)
        self.assertEqual(second["quantum_computing"][0]["provider"], "Groq")

    def test_local_excerpts_are_shown_but_never_cached(self) -> None:
        with patch(
            "news.summarize_with_ai",
            return_value=self._points(LOCAL_SUMMARY_PROVIDER),
        ) as local_only:
            first = summarize_categories_with_ai(self.articles)

        self.assertEqual(first["quantum_computing"][0]["provider"], LOCAL_SUMMARY_PROVIDER)
        self.assertFalse(self.cache_path.exists())

        # Once an AI key works, the same articles get a real summary.
        with patch(
            "news.summarize_with_ai", return_value=self._points("Groq")
        ) as with_ai:
            second = summarize_categories_with_ai(self.articles)

        local_only.assert_called_once()
        with_ai.assert_called_once()
        self.assertEqual(second["quantum_computing"][0]["provider"], "Groq")

    def test_local_excerpts_saved_by_an_earlier_version_are_ignored(self) -> None:
        stale = {
            article.url: {
                "summary": "Extrait en anglais",
                "provider": LOCAL_SUMMARY_PROVIDER,
                "duplicate_of_url": None,
            }
            for article in self.articles["quantum_computing"]
        }
        self.cache_path.write_text(json.dumps(stale), encoding="utf-8")

        with patch(
            "news.summarize_with_ai", return_value=self._points("Groq")
        ) as summarize:
            result = summarize_categories_with_ai(self.articles)

        summarize.assert_called_once()
        self.assertEqual(result["quantum_computing"][1]["summary"], "Résumé 2")
        self.assertEqual(result["quantum_computing"][1]["provider"], "Groq")


def _titled(title: str, url: str, source: str = "Research News") -> Article:
    return Article(
        title=title,
        url=url,
        source=source,
        description="",
        published_at=None,
        relevance=20,
    )


class SameStoryTests(unittest.TestCase):
    def test_same_page_with_tracking_parameters_is_the_same_story(self) -> None:
        first = _titled("A", "https://www.example.org/news/ibm-chip/?utm_source=x&id=7")
        second = _titled("B", "https://example.org/news/ibm-chip?id=7&fbclid=abc")
        self.assertTrue(same_story(first, second))

    def test_different_pages_are_different_stories(self) -> None:
        self.assertFalse(
            same_story(
                _titled("IBM unveils a new chip", "https://example.org/a?id=1"),
                _titled("Google tests error correction", "https://example.org/a?id=2"),
            )
        )

    def test_same_headline_from_two_outlets_is_the_same_story(self) -> None:
        first = _titled(
            "IBM dévoile un processeur quantique de 1 000 qubits - Les Échos",
            "https://a.example/1",
            "Les Échos",
        )
        second = _titled(
            "IBM dévoile un processeur quantique de 1 000 qubits - Reuters",
            "https://b.example/2",
            "Reuters",
        )
        self.assertTrue(same_story(first, second))

    def test_accents_case_and_punctuation_are_ignored(self) -> None:
        first = _titled("Modèles du monde : l'IA apprend à prédire !", "https://a.example/1")
        second = _titled("MODELES DU MONDE - l’IA apprend à prédire", "https://b.example/2")
        self.assertTrue(same_story(first, second))

    def test_one_extra_word_in_a_long_headline_is_still_a_repeat(self) -> None:
        first = _titled(
            "Quantum startup unveils new error correction method for superconducting qubits today",
            "https://a.example/1",
        )
        second = _titled(
            "Quantum startup unveils new error correction method for superconducting qubits",
            "https://b.example/2",
        )
        self.assertTrue(same_story(first, second))

    def test_different_numbers_mean_different_stories(self) -> None:
        first = _titled("IonQ reports strong Q3 results with record revenue growth", "https://a.example/1")
        second = _titled("IonQ reports strong Q4 results with record revenue growth", "https://b.example/2")
        self.assertFalse(same_story(first, second))

    def test_short_or_loosely_related_headlines_are_left_to_the_ai(self) -> None:
        self.assertFalse(
            same_story(
                _titled("Quantum computing stocks rally", "https://a.example/1"),
                _titled("Quantum computing stocks rally again", "https://b.example/2"),
            )
        )
        self.assertFalse(
            same_story(
                _titled("Quantum computing stocks rally as IonQ surges", "https://a.example/1"),
                _titled("Quantum computing stocks fall as IonQ slides", "https://b.example/2"),
            )
        )

    def test_story_is_kept_once_in_the_first_tab_and_most_recent_position(self) -> None:
        shared = "Researchers use quantum computing to simulate engineering materials faster"
        result, removed = drop_repeated_stories(
            {
                "quantum_computing": [
                    _titled("Alpha quantum news", "https://q.example/1"),
                    _titled(shared, "https://q.example/2"),
                    _titled(shared + " - Other", "https://q.example/3", "Other"),
                ],
                "world_models": [_titled("World model news", "https://w.example/1")],
                "computational_engineering": [
                    _titled(shared, "https://www.q.example/2/?utm_medium=rss"),
                    _titled("Engineering news", "https://e.example/1"),
                ],
            }
        )

        self.assertEqual(
            [a.url for a in result["quantum_computing"]],
            ["https://q.example/1", "https://q.example/2"],
        )
        self.assertEqual(len(result["world_models"]), 1)
        self.assertEqual(
            [a.url for a in result["computational_engineering"]],
            ["https://e.example/1"],
        )
        self.assertEqual(
            removed, {"quantum_computing": 1, "computational_engineering": 1}
        )


class RepeatsAcrossRefreshesTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache_path = Path(directory.name) / "summary_cache.json"
        patcher = patch("news._summary_cache_path", return_value=self.cache_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.old = _titled("IBM unveils 1,000 qubit chip", "https://example.org/old")
        self.new = _titled("IBM's new quantum processor reaches 1,000 qubits", "https://example.org/new")
        self.other = _titled("Google tests a new algorithm", "https://example.org/other")

    def _first_refresh(self) -> None:
        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "Résumé ancien", "provider": "Groq", "duplicate_of": None}
            ],
        ):
            summarize_categories_with_ai({"quantum_computing": [self.old]})

    def test_already_summarized_articles_are_sent_by_title_first(self) -> None:
        self._first_refresh()

        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 2, "summary": "Résumé", "provider": "Groq", "duplicate_of": None},
            ],
        ) as summarize:
            summarize_categories_with_ai({"quantum_computing": [self.other, self.old]})

        batch = summarize.call_args.args[0]
        self.assertEqual([a.url for a in batch], [self.old.url, self.other.url])
        self.assertEqual([a.already_summarized for a in batch], [True, False])

    def test_new_article_repeating_a_cached_one_is_hidden_via_story_key(self) -> None:
        self._first_refresh()

        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 2, "summary": "Résumé répété", "provider": "Groq", "duplicate_of": 1},
            ],
        ):
            result = summarize_categories_with_ai(
                {"quantum_computing": [self.new, self.old]}
            )

        points = {p["article_index"]: p for p in result["quantum_computing"]}
        self.assertEqual(points[1]["story_key"], self.old.url)
        self.assertEqual(points[2]["story_key"], self.old.url)
        # The repeat sits before the original in this list: no local pointer,
        # the shared story key is what hides the second one.
        self.assertIsNone(points[1]["duplicate_of"])

    def test_repeat_is_remembered_so_unchanged_days_need_no_request(self) -> None:
        self._first_refresh()
        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 2, "summary": "Répété", "provider": "Groq", "duplicate_of": 1},
            ],
        ):
            summarize_categories_with_ai({"quantum_computing": [self.new, self.old]})

        with patch("news.summarize_with_ai") as summarize:
            result = summarize_categories_with_ai(
                {"quantum_computing": [self.new, self.old]}
            )

        summarize.assert_not_called()
        self.assertEqual(
            {p["story_key"] for p in result["quantum_computing"]}, {self.old.url}
        )

    def test_repeat_of_a_repeat_shares_the_same_root_story(self) -> None:
        self._first_refresh()
        third = _titled("IBM chip reaches 1,000 qubits milestone", "https://example.org/third")
        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 2, "summary": "R", "provider": "Groq", "duplicate_of": 1},
            ],
        ):
            summarize_categories_with_ai({"quantum_computing": [self.new, self.old]})
        with patch(
            "news.summarize_with_ai",
            return_value=[
                {"article_index": 1, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 2, "summary": "-", "provider": "Groq", "duplicate_of": None},
                {"article_index": 3, "summary": "R", "provider": "Groq", "duplicate_of": 2},
            ],
        ):
            result = summarize_categories_with_ai(
                {"quantum_computing": [third, self.old, self.new]}
            )

        keys = {p["story_key"] for p in result["quantum_computing"]}
        self.assertEqual(keys, {self.old.url})

    def test_model_skipping_context_articles_does_not_trigger_a_retry(self) -> None:
        articles = [
            Article(**{**_story(1).__dict__, "already_summarized": True}),
            _story(2),
        ]
        points = [{"article_index": 2, "summary": "Deux", "duplicate_of": None}]

        with (
            patch.dict("os.environ", GROQ_ONLY_ENVIRONMENT, clear=True),
            patch(
                "news.urllib.request.urlopen", return_value=_chat_response(points)
            ) as urlopen,
        ):
            result = summarize_with_ai(articles)

        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual([p["article_index"] for p in result], [2])
        payload = json.loads(urlopen.call_args.args[0].data)
        sent = json.loads(payload["messages"][1]["content"])
        self.assertEqual(sent[0], {"article_index": 1, "title": articles[0].title, "source": "Research News", "deja_resume": True})
        self.assertIn("deja_resume", payload["messages"][0]["content"])


class ReportShowsEachStoryOnceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch(
            "news._summary_cache_path",
            return_value=Path(directory.name) / "summary_cache.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _load(self, by_category, summarize) -> list:
        widget = NewsWidget.__new__(NewsWidget)
        widget.results = queue.Queue()
        with (
            patch("app.fetch_articles", side_effect=lambda c: (list(by_category[c]), [])),
            patch("app.fetch_article_bodies", side_effect=lambda a: (a, [])),
            patch("news.summarize_with_ai", summarize),
        ):
            widget._load_news()
        return widget.results.get_nowait()[1]

    def test_same_story_in_two_tabs_is_shown_in_the_first_one_only(self) -> None:
        shared = _titled("Quantum simulation speeds up engineering design workflows", "https://x.example/1")
        by_category = {
            "quantum_computing": [shared],
            "world_models": [_titled("World model news", "https://x.example/2")],
            "computational_engineering": [
                _titled("Quantum simulation speeds up engineering design workflows", "https://y.example/9", "Other"),
                _titled("Engineering news", "https://x.example/3"),
            ],
        }
        summarize = MagicMock(
            side_effect=lambda batch: [
                {"article_index": i, "summary": f"R{i}", "duplicate_of": None}
                for i in range(1, len(batch) + 1)
            ]
        )

        results = self._load(by_category, summarize)

        self.assertEqual(len(summarize.call_args.args[0]), 3)
        self.assertEqual([len(r[1]) for r in results], [1, 1, 1])
        self.assertEqual(results[2][1][0].url, "https://x.example/3")
        self.assertTrue(any("1 article(s) masqué(s)" in w for w in results[2][3]))

    def test_ai_flag_across_tabs_hides_the_later_article(self) -> None:
        by_category = {
            "quantum_computing": [_titled("Chip news one", "https://x.example/1")],
            "world_models": [_titled("Totally different wording of it", "https://x.example/2")],
            "computational_engineering": [],
        }
        summarize = MagicMock(
            return_value=[
                {"article_index": 1, "summary": "R1", "duplicate_of": None},
                {"article_index": 2, "summary": "R2", "duplicate_of": 1},
            ]
        )

        results = self._load(by_category, summarize)

        self.assertEqual([len(r[1]) for r in results], [1, 0, 0])

    def test_obvious_repeats_are_hidden_even_without_ai(self) -> None:
        by_category = {
            "quantum_computing": [
                _titled("IBM unveils a 1,000 qubit quantum processor - A", "https://a.example/1", "A"),
                _titled("IBM unveils a 1,000 qubit quantum processor - B", "https://b.example/2", "B"),
            ],
            "world_models": [],
            "computational_engineering": [],
        }
        summarize = MagicMock(side_effect=NewsError("Aucun service IA."))

        results = self._load(by_category, summarize)

        self.assertEqual(len(results[0][1]), 1)
        self.assertTrue(any("Seuls les doublons évidents" in w for w in results[0][3]))


GROQ_429_MESSAGE = (
    "Rate limit reached for model `openai/gpt-oss-120b` on tokens per minute "
    "(TPM): Limit 8000, Used 7972, Requested 6323. Please try again in 47.2125s."
)


def _http_429(message: str, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.groq.com/openai/v1/chat/completions",
        429,
        "Too Many Requests",
        headers or {},
        io.BytesIO(json.dumps({"error": {"message": message}}).encode("utf-8")),
    )


class RateLimitWaitTests(unittest.TestCase):
    def _summarize(self, side_effect):
        articles = [_story(1), _story(2)]
        with (
            patch.dict("os.environ", GROQ_ONLY_ENVIRONMENT, clear=True),
            patch("news.time.sleep") as sleep,
            patch("news.urllib.request.urlopen", side_effect=side_effect) as urlopen,
        ):
            try:
                result = summarize_with_ai(articles)
            except NewsError as exc:
                result = exc
        return result, sleep, urlopen

    @staticmethod
    def _ok() -> MagicMock:
        return _chat_response(
            [
                {"article_index": 1, "summary": "Un", "duplicate_of": None},
                {"article_index": 2, "summary": "Deux", "duplicate_of": None},
            ]
        )

    def test_waits_for_the_delay_given_by_the_provider_then_retries_once(self) -> None:
        result, sleep, urlopen = self._summarize(
            [_http_429(GROQ_429_MESSAGE), self._ok()]
        )

        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 48.2125, places=3)
        self.assertEqual([p["summary"] for p in result], ["Un", "Deux"])
        self.assertEqual(result[0]["provider"], "Groq")

    def test_retry_after_header_is_used_when_present(self) -> None:
        _result, sleep, _urlopen = self._summarize(
            [_http_429("Too many requests", {"Retry-After": "12"}), self._ok()]
        )

        self.assertAlmostEqual(sleep.call_args.args[0], 13.0, places=3)

    def test_minutes_and_milliseconds_are_understood(self) -> None:
        def wait(message: bytes) -> float | None:
            return news._rate_limit_wait_seconds({}, message)

        self.assertIsNone(wait(b"Please try again in 1m2.5s."))
        with patch("news.MAX_RATE_LIMIT_WAIT_SECONDS", 120.0):
            self.assertAlmostEqual(wait(b"Please try again in 1m2.5s."), 63.5, places=3)
        self.assertAlmostEqual(wait(b"Please try again in 850ms."), 1.85, places=3)
        self.assertAlmostEqual(wait(b"Please try again in 47.2125s."), 48.2125, places=3)
        self.assertIsNone(wait(b"Quota exceeded."))

    def test_a_long_delay_is_not_waited_for(self) -> None:
        result, sleep, urlopen = self._summarize(
            [_http_429("Please try again in 12m30s.")]
        )

        sleep.assert_not_called()
        self.assertEqual(urlopen.call_count, 1)
        self.assertIsInstance(result, NewsError)
        self.assertIn("HTTP 429", str(result))
        self.assertIn("12m30s", str(result))

    def test_a_429_without_any_delay_is_not_waited_for(self) -> None:
        result, sleep, urlopen = self._summarize([_http_429("Quota exceeded.")])

        sleep.assert_not_called()
        self.assertEqual(urlopen.call_count, 1)
        self.assertIn("Quota exceeded", str(result))

    def test_only_one_wait_per_request(self) -> None:
        result, sleep, urlopen = self._summarize(
            [_http_429(GROQ_429_MESSAGE), _http_429(GROQ_429_MESSAGE)]
        )

        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()
        self.assertIsInstance(result, NewsError)
        self.assertIn("HTTP 429", str(result))


if __name__ == "__main__":
    unittest.main()
