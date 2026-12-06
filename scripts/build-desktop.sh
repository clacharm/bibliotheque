#!/usr/bin/env bash
# build-desktop.sh — builds the desktop app (Tauri 2 window + Python server as a PyInstaller sidecar).
#   1. server -> one executable (PyInstaller) copied to desktop/src-tauri/binaries/
#   2. tauri build -> desktop/src-tauri/target/release/bundle/ (.app and .dmg on macOS; AppImage/deb/rpm on Linux)
# Build on each system you target (Tauri does not cross-compile to macOS). Needs Rust, Node >= 20, uv.
# Options: --skip-sidecar (reuse the existing executable), --debug.
set -euo pipefail
REPO="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKIP_SIDECAR=0 TAURI_ARGS=()
for a in "$@"; do
    case "$a" in
        --skip-sidecar) SKIP_SIDECAR=1 ;;
        --debug) TAURI_ARGS+=(--debug) ;;
        *) echo "option inconnue : $a" >&2; exit 2 ;;
    esac
done
cd "$REPO"
echo "== version (pyproject.toml -> Tauri, Cargo, npm)"
uv run python scripts/sync_version.py
TRIPLE="$(rustc -vV | sed -n 's/^host: //p')"
BIN_DIR="$REPO/desktop/src-tauri/binaries"
mkdir -p "$BIN_DIR"
if [[ $SKIP_SIDECAR -eq 0 ]]; then
    echo "== 1/2 sidecar PyInstaller ($TRIPLE)"
    uv run pyinstaller --noconfirm --clean --distpath desktop/sidecar/dist --workpath desktop/sidecar/build \
        desktop/sidecar/bibliotheque-server.spec
    cp desktop/sidecar/dist/bibliotheque-server "$BIN_DIR/bibliotheque-server-$TRIPLE"
    chmod +x "$BIN_DIR/bibliotheque-server-$TRIPLE"
fi
[[ -x "$BIN_DIR/bibliotheque-server-$TRIPLE" ]] || { echo "sidecar absent : $BIN_DIR/bibliotheque-server-$TRIPLE" >&2; exit 1; }
echo "== 2/2 tauri build"
cd "$REPO/desktop"
[[ -d node_modules ]] || npm install
npx tauri build ${TAURI_ARGS[@]+"${TAURI_ARGS[@]}"}
find src-tauri/target/*/bundle -maxdepth 2 \( -name '*.AppImage' -o -name '*.deb' -o -name '*.rpm' -o -name '*.dmg' -o -name '*.app' \) 2>/dev/null | sed 's/^/  /'
