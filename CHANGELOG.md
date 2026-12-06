# Changelog

Format : [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/), SemVer.

## [Non publié]

### Corrigé

- Mise à jour depuis l'application : l'application ne se fermait pas avant le remplacement (sous
  macOS, la nouvelle version était installée mais l'ancienne restait ouverte, sans backend). Le
  sidecar PyInstaller tourne sous son propre chargeur : on remontait à ce chargeur au lieu de
  l'application. `app_process` remonte maintenant au premier ancêtre d'un autre exécutable.

## [0.2.0] — 2026-12-06

### Ajouté

- **Mise à jour depuis l'application** (Réglages → Mise à jour) : « Rechercher une mise à jour »
  lit la dernière release GitHub (`clacharm/bibliotheque`) et, si elle est plus récente, propose
  de l'installer : rpm par `pkexec dnf install` sur Fedora (mot de passe administrateur
  demandé), application remplacée dans `/Applications` sur le Mac, deb et AppImage pris en
  charge aussi ; l'application redémarre ensuite. Autorisé en lecture seule (la bibliothèque
  n'est pas touchée).
- `scripts/release.sh` : construit les paquets de la version taguée et les joint à la release
  GitHub (AppImage, deb, rpm sur Fedora ; .dmg sur Mac).

### Modifié

- `pdfbundle` vient de GitHub (`clacharm/pdfbundle`, tag v0.1.0) au lieu du dossier voisin `../pdfbundle`.
- Dépôt prêt à être public : le bookmarklet « Livres d'une page web » quitte l'application, `config.toml` (les
  dossiers de l'auteur) n'est plus suivi (`config.example.toml` à la place), `library_root` accepte `~`.

## [0.1.52] et avant

Historique des versions dans les messages de commit du dépôt privé d'origine.
