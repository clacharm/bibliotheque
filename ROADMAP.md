# Feuille de route

## Reprise après une pause (SSD débranché)
1. Rebrancher le disque « Extreme SSD » et vérifier qu'il apparaît dans `/Volumes/`.
2. Dans le dossier du dépôt :
   - garde-fou d'espace : `nohup ./scripts_guard.sh > data/logs/guard.log 2>&1 &`
   - copie (reprend où elle s'est arrêtée, tout est dans `data/manifest.db`) : lancer les 5 flux
     `uv run python src/biblio/copy_books.py --provider gdrive --shard 0/3` (puis `1/3`, `2/3`), `--provider icloud --shard 0/2` (puis `1/2`), `--provider local`
   - fichiers rejetés par un délai : `--retry-errors`
   - enrichissement : `PYTHONPATH=src uv run python -m biblio.enrich --limit 20000`
   - serveur : `PYTHONPATH=src uv run uvicorn biblio.web.app:app --host 127.0.0.1 --port 8060`
3. Si le disque interne passe sous 20 Go : Finder › Google Drive › Mon Drive › `livre en ligne` › Option + clic droit › « Supprimer le téléchargement ».
4. Quand la copie est finie : `python -m biblio.merge_manuals`, puis `python -m biblio.build_db`.
5. Etat au moment de la pause (20 oct. 2026) : 27 800 fichiers traités sur ~54 800, 27 000 restants (~213 Go) ; 55 manuels fusionnés ; 585 fiches à valider dans « Compléter ».

Etat au 20 oct. 2026. Le code est dans `src/biblio/`, l'interface sur http://127.0.0.1:8060.

## A coder (demandes de Cédric, pas encore faites)

### 1. Envoi des livres vers la liseuse (FAIT, 24 oct. 2026 ; à essayer avec les vrais appareils)
- **Copie USB** : Kobo Glo / Aura (volume « KOBOeReader », dossier `Livres`, éjection pour l'import) et reMarkable Paper Pro (interface web USB, EPUB et PDF). Depuis la fiche d'un livre, un fichier à la fois.
- **Envoi d'une sélection** : cocher des livres (grille, séries, pages d'auteur), « Envoyer vers une liseuse… » dans la barre de sélection, page `/envoyer`. Le meilleur format lu par l'appareil est choisi (EPUB, puis PDF, MOBI...), converti si besoin : MOBI/AZW3 en EPUB (reMarkable, Kobo pour AZW3), DJVU en PDF. Un manuel en chapitres envoie tous les chapitres. Les envois partent par lots de 5 livres avec une barre de progression. CBZ/CBR vers la reMarkable : pas de conversion.
- **Catalogue Wi-Fi OPDS** : Réglages › Catalogue Wi-Fi. Un petit serveur à part (port 8061) n'est ouvert sur le réseau que si on l'active, derrière une adresse secrète (`/opds/<jeton>/`, jeton renouvelable, fichier `data/opds.json` en mode 600). Rayons, auteurs, séries, derniers ajouts, recherche, couvertures, un lien par format. Lu par KOReader, Moon+ Reader, Boox, PocketBook... Connexion non chiffrée : réseau local seulement.
- Reste : Kindle par e-mail (inutile avec des Kobo), conversion CBZ en PDF, essai sur les appareils réels.

### 1 bis. Lecture en ligne dans le navigateur (FAIT pour PDF, EPUB, CBZ, CBR, MOBI/AZW3, DJVU, CHM)
- Un lecteur intégré, ouvert depuis la fiche (bouton « Lire »), avec reprise à la dernière page et mode plein écran.
- Par format : **PDF** (visionneuse native du navigateur, sans dépendance), **EPUB** (bibliothèque JavaScript type epub.js, copiée dans `static/` pour fonctionner hors ligne), **MOBI/AZW3** (pas de Calibre sur le Mac : bibliothèque JavaScript capable de les lire, ou conversion côté serveur), **CBZ/CBR** (le serveur extrait les pages à la demande avec `bsdtar` et les envoie une à une, ce qui marche aussi pour les CBR), **DJVU** (à voir : djvu.js ou conversion).
- Les fichiers sont lus depuis le SSD : le lecteur dit clairement « disque externe absent » s'il est débranché (fait).
- Fait le 20 oct. 2026 : bouton « Lire » dans la fiche, page `/lire?f=<id>`, EPUB en double page avec reprise à la dernière page et taille du texte réglable, BD page par page avec sens de lecture (manga) et mode largeur/hauteur, PDF dans la visionneuse du navigateur. Testé dans Chrome sur un vrai EPUB et une vraie BD CBR ; le PDF charge la visionneuse mais son contenu n'est pas capturable par mes outils : à vérifier à l'œil.
- **DJVU** (24 oct. 2026) : pages dessinées à la demande avec djvulibre (`ddjvu`, `djvused`), même lecteur page par page que les BD. 162 des 163 DJVU de la bibliothèque sont sains ; `Maple-son_bon_usage.djvu` est tronqué dans l'original (43 pages lisibles sur 470).
- **CHM** : décompressé une fois par 7-Zip dans le cache, table des matières lue dans le `.hhc`, pages servies dans un cadre isolé (scripts coupés, politique de sécurité sur chaque fichier). Les CHM ne sont pas encore dans la bibliothèque : l'extension est reconnue par le scan, l'import et les sources web, il reste à les copier (215 sur Google Drive, 31 dans Documents).
- Outils externes : `brew install djvulibre p7zip` (Fedora : `dnf install djvulibre p7zip p7zip-plugins`). L'application autonome ne les embarque pas.
- Reste : marque-pages visibles ; lecture des chapitres suivants d'un manuel en dossier ; correcteur pour MOBI/AZW3 (conversion en EPUB puis atelier).

### 1 ter. Formats supplémentaires à reconnaître
Mesuré sur le disque (hors fichiers déjà pris en charge : PDF, EPUB, MOBI, AZW3, DJVU, CBZ, CBR) :
- **CHM** : 228 fichiers (aide compilée Windows, souvent d'anciens livres techniques) : lecture faite, à copier dans la bibliothèque.
- **PDB** : 16 (livres Palm, parfois aussi des bases de données) et **PS** (PostScript) : 6, à examiner.
- **DOC/DOCX/ODT/RTF/TXT** : ~4 800 fichiers, essentiellement des documents de bureau et de cours, pas des livres : à ne pas importer en bloc, mais utile de pouvoir ajouter un livre à la main.
- Aucun AZW, KFX, FB2, LIT, CB7 ou CBT trouvé.

### 1 quater. Métadonnées des BD
- Fait : requête construite avec la série (nom du dossier) ; lecture de `ComicInfo.xml` quand une archive en contient ; BnF et Open Library (premier essai : la BnF retrouve plusieurs albums, d'autres restent sans résultat).
- A envisager : ComicVine (comics, clé gratuite), AniList (mangas, sans clé) ; Bédéthèque n'a pas d'API publique, donc non retenue.

### 1 quinquies. Éditeur d'EPUB avec détection des fautes d'OCR (FAIT, 21 oct. 2026)
- Bouton « Corriger le texte » dans la fiche (EPUB) et dans le lecteur ; page `/editer?f=<id>`. Mots suspects (absents du dictionnaire français hors ligne `pyspellchecker`, noms propres répétés écartés, confusions OCR rn/m, cl/d, I/l, accents, espaces avant apostrophe, mots coupés), suggestions classées, remplacement partout avec aperçu, une occurrence, ou paragraphe libre.
- L'original n'est jamais modifié : le livre corrigé est écrit dans `_EPUB-corriges/<auteur>/<titre>/`, enregistré dans manifest.db, l'original est masqué (réversible dans « Doublons »). Corrections rejouables dans `data/editor/books/<sha1>.json`, dictionnaire perso dans `data/editor/dictionary.json`.
- Reste : mots coupés dont les deux moitiés sont des mots valides (« peu vent »), édition de la table des matières, choix par livre d'un dictionnaire d'exceptions.

### 2. Page d'accueil par grandes catégories
- Remplacer le tableau de livres de la page d'accueil par une **grille de rayons** : une tuile par grande catégorie (Romans, Informatique, Articles, Auto...), avec son nombre de livres et quelques couvertures.
- Clic sur un rayon : page du rayon avec ses sous-rayons et ses livres.
- Dans un rayon, on peut **trier et filtrer** : par mot-clé (les sujets des fiches), par recherche, par année, par format.
- **Question à trancher** : « recherche intégrale » = chercher dans le titre, l'auteur, le résumé et les sujets (déjà fait, rapide) OU chercher *dans le texte complet des livres* ? Le second demande d'indexer le contenu de ~50 000 fichiers (plusieurs jours de calcul et plusieurs dizaines de Go d'index) ; envisageable rayon par rayon (articles, livres techniques).

### Page auteur (idée de Cédric, 20 oct. 2026 ; faite sur la branche `author-pages`, à relire)
- Biographie Wikipédia (CC BY-SA, source affichée), portrait Commons libre, bibliographie Wikidata/Open Library avec livres absents en transparence ; tables `author_profiles` et `author_works` dans `manifest.db` ; `python -m biblio.authors --limit N` pour un lot.
- Une page par auteur : **biographie** (à retrouver sur des sites publics : Wikipédia/Wikidata, BnF, Open Library, ou à rédiger), photo si libre de droits, et la **bibliographie complète** : les livres qu'on possède cliquables (lien vers la fiche et le lecteur), les autres affichés en transparence mais lisibles (titre, année, série).
- Séries : une seule « couverture » de série qui s'ouvre sur une page avec tous les tomes dans l'ordre ; regroupement par auteur dans les rayons.
- Exemple de départ : Peter F. Hamilton (L'Étoile de Pandore, L'Aube de la nuit, Trilogie du vide, Greg Mandel…).

### Manuels en un seul fichier `.manuel.zip` (branche `manuel-zip`, 28 nov. 2026, à relire)
- Format partagé avec le Garage (bibliothèque `../pdfbundle`) : un ZIP avec `manifest.json` et les PDF des sections dans l'ordre. Reconnu partout (scan, import, copie, rangement, renommage, sources web) comme un livre, jamais déplié comme un ZIP.
- Un seul livre dans la bibliothèque (titre, marque/modèle, langue lus dans le manifeste, gardés dans `bundle_meta` de manifest.db) ; couverture = première page de la première section ; table `sections` dans library.db.
- Lecteur : liste des sections, une section à la fois dans la visionneuse PDF ; fiche : une pastille par section. Liseuse et OPDS : un seul PDF avec un signet par section, fabriqué une fois dans `data/cache/convert/`.
- Conversion des manuels en plusieurs fichiers : `uv run python -m biblio.bundle_manuals` (simulation, rapport `data/bundle_manuals_report.md`/`.csv`, ne lit aucun PDF) ; `--apply` (archives + tables `bundles`/`bundled`, originaux gardés) ; `--remove-originals` (étape à part). Jamais lancé sur les vraies données.

## Chantiers en cours ou à relancer
- **Copie vers le SSD** : ~30 000 fichiers restants. Le garde-fou la met en pause sous 20 Go libres sur le disque interne, il faut alors supprimer le téléchargement du cache Google Drive (Option + clic droit sur `livre en ligne`).
- **Fusion des manuels à chapitres numérotés** (`python -m biblio.merge_manuals`) : 55 faits, ~102 en attente de la fin de la copie.
- **Manuels Nissan** (codes de section, ordre lu dans le fichier sommaire `fwd.pdf`) : regroupés dans la base, jamais fusionnés ; les sections seront numérotées (`01 GI.pdf`...) au rangement physique.
- **Enrichissement des métadonnées** (`python -m biblio.enrich --limit 20000`) : ~9 h ; les propositions se valident dans la page « Compléter ». Google Books et OpenAlex restent désactivés tant qu'une clé n'est pas fournie (variables `GOOGLE_BOOKS_API_KEY`, `OPENALEX_API_KEY`).

## Nettoyage des sources (FAIT le 23-24 oct. 2026)
- `PYTHONPATH=src uv run python -m biblio.cleanup_sources --scope local icloud gdrive` : simulation. `--apply` supprime (rm) les sources dont la copie est vérifiée dans la bibliothèque (taille, empreinte connue, copie présente) et met les douteuses de côté dans `Dropbox/A_verifier_bibliotheque` ; `--undo` remet en place ce qui a été mis de côté. Journal : table `source_cleanup` de manifest.db.
- Résultat : 40 868 fichiers supprimés ; 13 938 dans `A_verifier_bibliotheque` : 13 767 doublons écartés (une autre version du livre est en bibliothèque, pas d'exemplaire identique), 170 sans équivalent (à importer). Les fichiers inconnus du manifeste (papiers personnels, projets) n'ont pas été touchés.

## Rangement physique (FAIT le 20 oct. 2026, répétable)
- `PYTHONPATH=src uv run python -m biblio.organize` : simulation (n'écrit rien). `--apply` : déplace ; `--apply --limit N` : essai ; `--undo` : remet tout à sa place (journal `moves` dans `manifest.db`).
- Destination : `Bibliotheque_Cedric/<catégorie>[/<auteur> pour Romans]/<nom du fichier>` ; manuels Nissan : `<catégorie>/<titre du manuel>/NN <section>.pdf` dans l'ordre du sommaire. Chapitres de manuels fusionnés et manuels incomplets : laissés dans `Livres_la_totales`.
- Premier passage : 18 326 fichiers déplacés, 0 erreur. A relancer après chaque lot de copie ou de reclassement (suivi de `python -m biblio.build_db`), et **après avoir arrêté l'enrichissement** (il garde les anciens chemins en mémoire).
- Le disque est en ExFAT : macOS y crée un fichier invisible `._nom` par fichier (attributs étendus). Inoffensifs sur le Mac ; `dot_clean "/Volumes/Extreme SSD"` les supprime si besoin avant d'utiliser le disque ailleurs (à faire seulement quand plus rien n'écrit dessus).

## Etapes prévues
- **Contrôle d'intégrité** : relire chaque fichier du SSD et comparer son SHA1 au manifeste.
- **Ménage des sources** : seulement après contrôle, après une seconde copie de sauvegarde, et par lots validés (la suppression dans Google Drive est aussi une suppression dans le cloud).
- **Import de nouveautés** : essayer sur de vrais livres (pour l'instant testé sur des fichiers fabriqués seulement).
- **Pages Doublons et Sources web : faites le 20 oct. 2026.** Doublons : fichiers masqués (table `hidden_files`, rien n'est effacé) et « livres différents » (`distinct_works`) dans `manifest.db`. Sources web : on colle l'adresse d'une page, on coche les livres, ils vont dans `Nouveautes/Web/<site>/` (https, même site, 50 livres par envoi, signature PDF/EPUB contrôlée).
- **Emballage Tauri** (objectif confirmé : application autonome) : fenêtre native + serveur Python embarqué (sidecar) lancé sur un port libre ; chemins de données et du SSD configurables ; clés API à déplacer vers le Trousseau macOS (tout passe déjà par `settings.py`) ; aucune dépendance à un site externe pour l'affichage (bibliothèques JS copiées dans `static/`).
- **Ordre des chantiers décidé par Cédric** : 1. page d'accueil par rayons (faite, à relire) ; 2. lecture en ligne ; 3. envoi vers les appareils (Bookeen, reMarkable Paper Pro).
- Les manuels Toyota HDJ sont dans le projet garage (`PROJET_INFO/Garage_cedric`), pas dans la bibliothèque.
