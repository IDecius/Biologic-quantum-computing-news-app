# Veille scientifique — informatique quantique, modèles du monde en IA et ingénierie computationnelle

Application de bureau Windows avec trois onglets : actualités récentes en
informatique quantique, actualités sur les modèles du monde en intelligence
artificielle et avancées en ingénierie computationnelle (notamment mécanique
numérique, simulation, dynamique des fluides et éléments finis). Elle
recherche dans les éditions Google Actualités des États-Unis, du Royaume-Uni,
du Canada (en anglais et en français), de l’Australie et de la France. Seuls
les articles publiés au cours du dernier mois calendaire sont affichés; les
dates manquantes ou futures sont exclues.
Les résumés sont en français, indiquent le fournisseur IA utilisé et sont
classés par date de publication, du plus récent au plus ancien, puis par
pertinence. L’IA vérifie aussi les articles d’une même rubrique pendant chaque
actualisation; lorsqu’ils couvrent la même nouvelle, l’application conserve le
plus récent et masque les répétitions. Cette comparaison ne porte pas sur les
actualisations précédentes. Si aucun fournisseur IA n’est disponible, les
doublons ne peuvent pas être vérifiés. Les flux RSS sont destinés à un usage
personnel comme lecteur d’actualités.

## Construire l’exécutable Windows

Dans PowerShell, depuis ce dossier, construisez l’exécutable autonome :

```powershell
powershell -ExecutionPolicy Bypass -File .\build_windows.ps1 `
  -PythonExe "C:\Users\Utilisateur\AppData\Local\Python\pythoncore-3.15-64\python.exe"
```

La première construction télécharge PyInstaller. Le fichier prêt à lancer se
trouve dans `dist\VeilleActualites.exe`. Double-cliquez dessus pour ouvrir le
widget manuellement; il cherche les nouvelles au démarrage. La construction
remplace cet EXE sans toucher aux autres fichiers du dossier `dist`.
Aucune installation de Python n’est requise pour utiliser l’EXE construit.
Au lancement manuel, une barre animée indique la progression de la recherche
et des résumés. Pour l’ouverture automatique, la fenêtre reste cachée jusqu’à
ce que le contenu soit prêt. Le bouton **Actualiser** lance une nouvelle
recherche et affiche également la progression.

## Ouvrir le widget automatiquement

Après avoir construit l’exécutable, enregistrez la tâche Windows :

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task.ps1
```

La tâche s’appelle **Veille actualites scientifiques**. Elle ouvre le widget
à 11 h, heure locale, lorsque la session Windows est ouverte.
Si l’ordinateur démarre ou si vous vous connectez après 11 h, il s’ouvre à la
prochaine connexion. Si la connexion a lieu avant 11 h, il attend 11 h. Il ne
s’ouvre qu’une fois par jour via la tâche automatique. Windows peut réveiller
l’ordinateur pour exécuter la tâche lorsqu’il est en veille. En revanche, si
l’ordinateur est éteint à 11 h, l’ouverture a lieu à la prochaine connexion.

Pour retirer la tâche automatique :

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall_task.ps1
```

L’exécutable et la tâche sont indépendants de l’interpréteur Python après la
construction. Si vous déplacez ou supprimez le dossier du projet, reconstruisez
la tâche avec `install_task.ps1` en indiquant l’emplacement de l’exécutable :

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task.ps1 `
  -ExecutablePath "C:\chemin\vers\VeilleActualites.exe"
```

## Résumés par IA : Groq, Mistral, puis Gemini

L’application essaie les fournisseurs dans cet ordre : Groq, Mistral, puis
Gemini. Elle passe au suivant si la clé est absente ou si un appel échoue.
Chaque article indique le fournisseur qui a rédigé son résumé. Si aucun
fournisseur n’est configuré ou si tous échouent, l’application affiche un
extrait local et précise qu’il n’a pas été rédigé par une IA.
Lors de cette analyse, l’IA signale aussi les articles qui couvrent la même
nouvelle qu’un article précédent de la même rubrique. L’article le plus récent
est conservé, les autres sont masqués et leur nombre apparaît dans les
avertissements. Deux articles de même thème ne sont pas automatiquement
considérés comme des doublons; une nouvelle information substantielle doit
rester visible. La détection se fait uniquement dans une actualisation, pas
entre les jours.
### Nombre d’appels IA

Une actualisation envoie **une seule requête** au fournisseur IA pour les trois
rubriques. Seuls les articles dont l’adresse n’a pas déjà été résumée y sont
inclus : les résumés précédents sont relus dans
`%LOCALAPPDATA%\VeilleActualites\summary_cache.json` (les 300 derniers
articles). Sans nouvel article, aucun appel IA n’est fait. Supprimez ce fichier
pour forcer de nouveaux résumés.

- Les extraits locaux de secours (sans IA) ne sont jamais enregistrés dans ce
  fichier : après l’ajout d’une clé, les articles sont résumés par l’IA à
  l’actualisation suivante.
- Une même nouvelle n’apparaît qu’une seule fois dans tout le rapport, dans le
  premier onglet où elle est trouvée et à la place de l’article le plus récent.
  Deux contrôles s’ajoutent :
  - **sans IA**, avant le résumé : même adresse (sans paramètres de suivi), même
    titre (hors nom du média, accents et majuscules) ou titre quasi identique.
    Des numéros différents (T3/T4, version 1/2) comptent toujours comme des
    nouvelles différentes;
  - **par l’IA**, dans la même requête : les titres des articles déjà résumés
    lors d’une actualisation précédente lui sont envoyés (sans texte, sans
    résumé à produire) afin qu’elle repère un nouvel article qui les répète.
    Le doublon repéré est mémorisé dans le cache.
  Sans service IA, seuls les doublons évidents du premier contrôle sont masqués.
  Un onglet peut donc compter moins de 10 articles.
- Si le modèle oublie certains articles, une seule requête supplémentaire est
  faite, uniquement pour ceux-là (Groq, Mistral et Gemini). Un indicateur de
  doublon absent ou invalide ne déclenche pas de nouvelle requête : l’article
  reste simplement affiché.
- Si un fournisseur refuse la requête pour dépassement de limite par minute
  (HTTP 429) en indiquant un délai de 60 secondes ou moins (« try again in
  47s » ou en-tête `Retry-After`), l’application attend ce délai, plus une
  seconde, puis réessaie **une seule fois** chez ce fournisseur avant de passer
  au suivant. Un délai plus long, ou absent, n’est pas attendu. L’actualisation
  peut alors durer près d’une minute de plus.
- Seuls les 2 500 premiers caractères du texte de chaque article sont transmis
  au modèle.

Dans **Variables d’environnement de votre compte** dans Windows, configurez
les clés que vous possédez :

```text
MISTRAL_API_KEY = votre-cle-mistral
GEMINI_API_KEY  = votre-cle-gemini
GROQ_API_KEY    = votre-cle-groq
```

Les modèles par défaut sont `mistral-small-latest`, `gemini-3.8-flash` et
`openai/gpt-oss-120b` pour Groq. Pour personnaliser les modèles Mistral, Gemini et
Groq, définissez respectivement `MISTRAL_MODEL`, `NEWS_AI_MODEL` et
`GROQ_MODEL`.

Vous pouvez ouvrir ce réglage en recherchant « Modifier les variables
d’environnement de votre compte » dans le menu Démarrer. Après l’avoir
enregistré, fermez et rouvrez votre session Windows pour que la tâche
automatique voie la nouvelle configuration. Le lancement manuel de
`dist\VeilleActualites.exe` utilisera aussi ces variables.
Ne collez pas la clé dans le code ni dans une commande qui resterait dans
l’historique du terminal.

Pour lancer l’application Python depuis PowerShell, vous pouvez aussi définir
temporairement les variables pour cette fenêtre :

```powershell
$env:MISTRAL_API_KEY = Read-Host "Collez votre clé Mistral"
$env:GEMINI_API_KEY = Read-Host "Collez votre clé Gemini de secours"
$env:GROQ_API_KEY = Read-Host "Collez votre clé Groq de secours"
python .\app.py
```

Pour chaque article, l’application résout d’abord les liens intermédiaires de
Google Actualités vers la page de l’éditeur, en extrait les paragraphes
accessibles et les transmet au modèle pour produire un résumé plus détaillé.
Les paywalls et les pages qui bloquent l’accès automatique utilisent l’extrait
RSS à la place et sont signalés dans la section des avertissements. Le texte
de chaque page est limité à 10 000 caractères et son téléchargement à 1 Mo.
En cas d’erreur Groq, l’application tente Mistral, puis Gemini si Mistral
échoue aussi. Si tous les fournisseurs configurés échouent, elle indique que
le résumé français est indisponible et affiche l’extrait original en secours;
cet extrait peut être en anglais. Les clés sont envoyées aux fournisseurs
respectifs par HTTPS; elles ne sont pas incluses dans le fichier `.exe`.
Si Groq refuse une requête trop volumineuse (HTTP 413), l’application la
fractionne automatiquement en lots plus petits. Si un seul article dépasse
encore la limite, le fournisseur suivant est essayé.
Une erreur HTTP 403 de Groq signifie que le serveur refuse l’accès : vérifiez
que la clé est active et que le bon compte/projet a accès à l’API et au modèle.
Le code Cloudflare 1010 signale plutôt un blocage de la requête selon la
signature du client; il ne prouve pas que la clé ou le projet est incorrect.
Essayez un autre réseau, sans VPN ni proxy si possible. Si le blocage persiste,
contactez le support Groq avec le Ray ID s’il est disponible, jamais avec la clé.
Un 429 indique une limite ou un quota atteint; un 503 signale une indisponibilité
temporaire du service.
Les requêtes HTTP de l’application utilisent un User-Agent commun de type
navigateur, y compris celles envoyées aux fournisseurs de résumés. Cela peut
éviter certains blocages basés sur le User-Agent, sans garantir qu’un blocage
Cloudflare 1010 soit résolu.

Si une clé a été partagée dans une conversation ou publiée, révoquez-la dans
Google AI Studio et configurez une nouvelle clé localement. Pour continuer à
utiliser un service compatible avec l’API OpenAI, définissez
`NEWS_AI_PROVIDER=openai` et `NEWS_AI_API_KEY`; `NEWS_AI_MODEL` prend alors
par défaut la valeur `gpt-4o-mini`. Un endpoint compatible peut être configuré
avec `NEWS_AI_BASE_URL`.

## Tests

```powershell
python -m unittest discover -s tests -v
```
