#!/usr/bin/env bash
# release.sh — construit les paquets de bureau de la version courante et les joint à la release GitHub.
#
# À lancer sur chaque système qui doit fournir ses paquets, depuis un dépôt propre :
#   - sur la Fedora : AppImage, deb, rpm ;
#   - sur le Mac    : .dmg (Apple Silicon).
# La release GitHub (tag v<version>) est créée au premier passage, complétée aux suivants ;
# l'application la lit pour proposer la mise à jour (Réglages → Mise à jour).
#
# Prérequis : ceux de scripts/build-desktop.sh, plus gh connecté (gh auth login).
# Options : --skip-build (paquets déjà construits), --dry-run (vérifie et affiche sans publier).
set -euo pipefail

APP="Bibliotheque"
GITHUB_REPO="clacharm/bibliotheque"

REPO="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKIP_BUILD=0 DRY_RUN=0
for a in "$@"; do
    case "$a" in
        --skip-build) SKIP_BUILD=1 ;;
        --dry-run) DRY_RUN=1 ;;
        *) echo "option inconnue : $a" >&2; exit 2 ;;
    esac
done
cd "$REPO"

VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n 1)"
TAG="v$VERSION"
echo "== $APP $VERSION ($TAG)"

# 1. le dépôt est propre et HEAD est exactement la version taguée
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    echo "modifications non commitées : commitez avant de publier" >&2
    exit 1
fi
if ! git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
    echo "tag $TAG absent : git tag -a $TAG -m \"$APP $VERSION\" && git push --tags" >&2
    exit 1
fi
if [[ "$(git rev-parse "$TAG^{commit}")" != "$(git rev-parse HEAD)" ]]; then
    echo "HEAD n'est pas $TAG : git checkout $TAG (ou git pull)" >&2
    exit 1
fi
command -v gh >/dev/null || { echo "gh absent (https://cli.github.com)" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh non connecté : gh auth login" >&2; exit 1; }

# 2. construction
if [[ $SKIP_BUILD -eq 0 ]]; then
    scripts/build-desktop.sh
fi

# 3. paquets de cette version uniquement (le dossier bundle garde les anciennes constructions)
BUNDLE="desktop/src-tauri/target/release/bundle"
FILES=()
while IFS= read -r f; do FILES+=("$f"); done < <(
    find "$BUNDLE" -maxdepth 2 -type f \
        \( -name "*_${VERSION}_*.AppImage" -o -name "*_${VERSION}_*.deb" -o -name "*-${VERSION}-*.rpm" \
           -o -name "*_${VERSION}_*.dmg" \) 2>/dev/null | sort
)
if [[ ${#FILES[@]} -eq 0 ]]; then
    echo "aucun paquet $VERSION dans $BUNDLE" >&2
    exit 1
fi
printf 'Paquets :\n'; printf '  %s\n' "${FILES[@]}"

# 4. notes : la section de la version dans CHANGELOG.md
NOTES="$(mktemp)"
trap 'rm -f "$NOTES"' EXIT
if [[ -f CHANGELOG.md ]]; then
    awk -v v="$VERSION" '
        /^## / {
            if (on) exit
            h = $0; sub(/^## \[?/, "", h)
            if (index(h, v "]") == 1 || index(h, v " ") == 1 || h == v) { on = 1; next }
        }
        on { print }
    ' CHANGELOG.md >"$NOTES"
fi
[[ -s "$NOTES" ]] || echo "$APP $VERSION" >"$NOTES"

if [[ $DRY_RUN -eq 1 ]]; then
    echo "--dry-run : rien n'est publié. Notes :"; cat "$NOTES"
    exit 0
fi

# 5. le tag doit exister sur GitHub, puis release créée ou complétée
git ls-remote --exit-code --tags "https://github.com/$GITHUB_REPO.git" "refs/tags/$TAG" >/dev/null \
    || { echo "le tag $TAG n'est pas sur GitHub : poussez-le d'abord" >&2; exit 1; }
if ! gh release view "$TAG" -R "$GITHUB_REPO" >/dev/null 2>&1; then
    gh release create "$TAG" -R "$GITHUB_REPO" --verify-tag --title "$APP $VERSION" --notes-file "$NOTES"
fi
gh release upload "$TAG" -R "$GITHUB_REPO" --clobber "${FILES[@]}"
echo
echo "Publié : https://github.com/$GITHUB_REPO/releases/tag/$TAG"
