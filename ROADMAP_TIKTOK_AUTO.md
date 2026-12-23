# Roadmap — Bot Telegram → Carrousel IA Anime → Brouillon TikTok

Guide complet pour piloter toute la création et la pré-publication TikTok **depuis des boutons Telegram** : choix de catégorie → vraies images anime/actus → texte IA incrusté → montage vidéo carrousel avec musique → envoi en **brouillon TikTok** (tu n'as plus qu'à ouvrir TikTok et cliquer sur *Publier*).

---

## 1. Flux cible AI-First (100% piloté par boutons Telegram)

Ton script Python sert de **chef d'orchestre**, et **Gemini multimodal** comprend l'image brute + le texte brut pour enrichir le fond et adapter la forme :

```mermaid
flowchart TD
    A["Bouton Telegram : /studio ou menu principal"] --> B["Choix catégorie : Top du mois / Actus / Power Level / Anecdote"]
    B --> C["Choix format & musique (librairie libre de droits ou son TikTok)"]
    C --> D["Récupération brute : AniList GraphQL / Jikan / RSS (texte + vraie image HD)"]
    D --> E["Enrichissement multimodal Gemini (image brute + texte brut -> JSON + adaptation visuelle)"]
    E --> F["Typographie nette Pillow 1080x1920 (titre, points clés, badge 1/N, crédit)"]
    F --> G["Aperçu carrousel dans Telegram (◀️ / ▶️ / Régénérer / Valider)"]
    G --> H["Publication canal Telegram et/ou montage vidéo MP4 + musique (FFmpeg)"]
    H --> I["Envoi en BROUILLON sur TikTok (Content Posting API /inbox/video/init/)"]
    I --> J["Notification Telegram : 'Brouillon prêt sur TikTok !'"]
    J --> K["Ouverture app TikTok → vérification → clic Publier"]
```

---

## 2. Ce qui est déjà prêt dans ce dépôt

- [x] Architecture propre en couches (`models`, `repositories`, `services`, `ui`, `handlers`, `jobs`)
- [x] Base SQLite (`slides`, `votes`, `published_carousels`)
- [x] Claviers inline Telegram avec `callback_data <= 64` octets et `query.answer()` systématique
- [x] Génération IA Google Gemini (texte JSON + images fallback) via `/generate`
- [x] Gestion des médias locaux et distants (`resolve_photo`)
- [x] Planificateur `JobQueue` et tests unitaires + `mypy` strict

---

## 3. Comptes, clés API et outils à activer

### A. Telegram (déjà fait si ton bot répond)
1. `@BotFather` → `/newbot` → copier `BOT_TOKEN`.
2. `@userinfobot` → copier ton ID numérique dans `ADMIN_IDS`.

### B. Google Gemini (texte IA)
1. Va sur [Google AI Studio](https://aistudio.google.com/) → **Get API key**.
2. Ajoute `GEMINI_API_KEY=...` dans `.env`.
3. Modèle recommandé : `gemini-2.5-flash` (rapide, JSON structuré fiable).

### C. Vraies images anime / actus
| Source | Usage | Clé API |
|---|---|---|
| **AniList GraphQL** (`https://graphql.anilist.co`) | Trending, Top du mois, affiches HD, bannières, personnages | Aucune (gratuit) |
| **Jikan API (MyAnimeList)** (`https://api.jikan.moe/v4`) | Classements, fiches anime/manga, actus | Aucune (gratuit) |
| **Flux RSS / News officielles** (ex. Anime News Network) | Sujets d'actus récents à résumer par l'IA | Aucune |
| **Gemini Image** (déjà branché) | Fallback si aucune image officielle adaptée | `GEMINI_API_KEY` |

> **Astuce droits d'auteur** : privilégie les visuels promotionnels/bannières officielles, ajoute toujours le nom de l'œuvre en petit sur la slide et évite les captures complètes d'épisodes.

### D. FFmpeg + Pillow + Polices (rendu slides & vidéo)
1. Installer **FFmpeg** sur Windows :
   ```powershell
   winget install Gyan.FFmpeg
   ```
   Puis vérifier dans un nouveau terminal :
   ```powershell
   ffmpeg -version
   ```
2. Ajouter `pillow` dans `pyproject.toml` (`pip install pillow`).
3. Déposer 1 ou 2 polices propres (`.ttf`, ex. `Montserrat-Bold.ttf`, `Inter-Regular.ttf`) dans `assets/fonts/`.
4. Déposer quelques pistes audio libres de droits (`.mp3`, 15–45s) dans `assets/music/` (ex. `phunk.mp3`, `lofi.mp3`, `epic.mp3`).

### E. TikTok for Developers (envoi en brouillon)
1. Créer un compte sur [TikTok for Developers](https://developers.tiktok.com/).
2. Créer une **App** → activer le produit **Content Posting API**.
3. Activer le scope **`video.upload`** (indispensable pour envoyer un **brouillon** dans la boîte de réception TikTok via `/v2/post/publish/inbox/video/init/`).
4. Configurer une `Redirect URI` (ex. `http://localhost:8080/callback` pour l'auth initiale en local).
5. Récupérer :
   - `TIKTOK_CLIENT_KEY`
   - `TIKTOK_CLIENT_SECRET`
   - `TIKTOK_REDIRECT_URI`
6. Tant que l'app n'est pas validée par TikTok, ajouter ton propre compte TikTok en **Target User (Sandbox)** dans le portail développeur pour pouvoir envoyer de vrais brouillons tout de suite.
7. Faire le flux OAuth2 une seule fois (un petit script `scripts/tiktok_auth.py`) pour obtenir et stocker `TIKTOK_ACCESS_TOKEN` + `TIKTOK_REFRESH_TOKEN` (renouvelés automatiquement).

> **Note importante TikTok** : l'API officielle *ne permet pas* d'attacher un son tendance TikTok via API. Deux options complémentaires :
> - **Option 1 (auto)** : intégrer une musique libre de droits depuis `assets/music/` dans le MP4 via FFmpeg.
> - **Option 2 (hybride recommandée)** : générer le MP4 silencieux (ou fond léger), l'envoyer en **brouillon**, et choisir le son tendance directement dans TikTok avant de cliquer sur *Publier*.

---

## 4. Nouvelles variables `.env` à prévoir

```env
# Déjà présents
BOT_TOKEN=
ADMIN_IDS=
DB_PATH=data/anime_carousel.db
TZ=Europe/Paris
DEFAULT_CHANNEL_ID=
GEMINI_API_KEY=
GEMINI_TEXT_MODEL=gemini-2.5-flash
GEMINI_IMAGE_MODEL=imagen-3.0-generate-002
MEDIA_DIR=data/media

# À ajouter pour le studio TikTok
ASSETS_DIR=assets
TIKTOK_CLIENT_KEY=
TIKTOK_CLIENT_SECRET=
TIKTOK_REDIRECT_URI=http://localhost:8080/callback
TIKTOK_ACCESS_TOKEN=
TIKTOK_REFRESH_TOKEN=
TIKTOK_AUTO_MUSIC=true
```

---

## 5. Architecture des nouveaux modules à coder

En respectant les règles de [RULES.md](file:///C:/Users/lukas/OneDrive/Documents/GitHub/anime_carousel_bot/RULES.md) :

```text
src/bot/
├── services/
│   ├── anime_sources.py      # Client async AniList GraphQL + Jikan (vraies images + métadonnées)
│   ├── slide_renderer.py     # Pillow : compose image 1080x1920 + dégradé sombre + titre/texte/badge/crédit
│   ├── video_builder.py      # FFmpeg : assemble slides PNG -> MP4 H.264 9:16 + transitions + musique
│   └── tiktok_client.py      # OAuth2 refresh + Upload brouillon (/v2/post/publish/inbox/video/init/)
├── handlers/
│   └── studio.py             # Menu /studio entièrement par boutons inline
└── jobs/
    └── scheduler.py          # (existant) Option : génération auto programmée d'un brouillon/jour
```

Et leurs tests ciblés associés :
```text
tests/unit/
├── test_anime_sources.py
├── test_slide_renderer.py
├── test_video_builder.py
└── test_tiktok_client.py
```

---

## 6. Parcours boutons Telegram (`/studio`)

1. **`/studio`** affiche le menu principal :
   - `[🏆 Top du mois]` `[📰 Actus]`
   - `[⚡ Power Level]` `[💡 Anecdote]`
   - `[📅 Mes brouillons]`
2. Clic sur une catégorie → choix du **nombre de slides** et de la **musique** :
   - `[3 slides]` `[5 slides]` `[7 slides]`
   - `[🎵 Epic]` `[🎵 Lo-Fi]` `[🔇 Sans son (son TikTok)]`
3. Le bot lance le pipeline et répond avec un **aperçu interactif** du carrousel généré :
   - `[◀️]` `[1/5]` `[▶️]`
   - `[🔄 Régénérer ce texte]` `[🖼️ Changer image]`
   - `[🎬 Rendre vidéo + Envoyer en brouillon TikTok]`
   - `[❌ Annuler]`
4. Clic sur **`Envoyer en brouillon TikTok`** :
   - Assemblage MP4 1080×1920 via FFmpeg (ex. 3.5s/slide + fondu enchaîné).
   - Upload en chunks vers TikTok (`inbox/video/init`).
   - Message de confirmation Telegram avec le **titre / hashtags générés par l'IA** (prêts à copier-coller) et le rappel d'ouvrir la boîte de réception TikTok pour publier le brouillon.

---

## 7. Checklist d'implémentation par ordre de priorité

- [ ] **Étape 1** — `anime_sources.py` : récupérer les top/trending anime et vraies affiches HD via AniList GraphQL.
- [ ] **Étape 2** — `slide_renderer.py` : générer des visuels **1080×1920** propres avec Pillow (image HD + overlay lisible + texte IA + pagination `1/5` + crédit).
- [ ] **Étape 3** — `video_builder.py` : assembler les slides en MP4 9:16 avec FFmpeg + piste audio optionnelle.
- [ ] **Étape 4** — `tiktok_client.py` + `scripts/tiktok_auth.py` : OAuth2 + envoi en **brouillon TikTok**.
- [ ] **Étape 5** — `studio.py` : interface 100% boutons inline dans Telegram (callback_data `<= 64` octets) + génération des captions/hashtags IA.
- [ ] **Étape 6** — Tests unitaires ciblés + validation bout-en-bout sur compte TikTok Sandbox.

---

## 8. Résumé des commandes utiles

```powershell
# Lancer les tests ciblés d'un module
pytest tests/unit/test_slide_renderer.py -q

# Vérification complète avant commit
pytest
mypy

# Lancer le bot
.\.venv\Scripts\python.exe -m bot.main
```
