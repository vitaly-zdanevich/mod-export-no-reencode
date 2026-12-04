#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build"
AUDACITY_SRC="${AUDACITY_SRC:-$HOME/p/audacity}"
AUDACITY_VERSION="${AUDACITY_VERSION:-}"
AUDACITY_LIB_DIR="${AUDACITY_LIB_DIR:-}"
INSTALL=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Build (and optionally install) the native Audacity 3 module mod-export-no-reencode.so.

Options:
  --audacity-src PATH    Path to Audacity git repo or 3.7.x source tree (default: ~/p/audacity)
  --version VER          Audacity version string, e.g. 3.7.7 (auto-detected if omitted)
  --lib-dir PATH         Directory containing installed Audacity lib-*.so (auto-detected)
  --install              Install mod-export-no-reencode.so into user Audacity modules directory
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --audacity-src) AUDACITY_SRC="$2"; shift 2 ;;
        --version) AUDACITY_VERSION="$2"; shift 2 ;;
        --lib-dir) AUDACITY_LIB_DIR="$2"; shift 2 ;;
        --install) INSTALL=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
done

# Auto-detect installed Audacity library dir
if [[ -z "$AUDACITY_LIB_DIR" ]]; then
    for cand in /usr/lib64/audacity /usr/lib/audacity /usr/lib/*-linux-gnu/audacity /usr/local/lib64/audacity /usr/local/lib/audacity; do
        if [[ -f "${cand}/lib-menus.so" ]]; then
            AUDACITY_LIB_DIR="$cand"
            break
        fi
    done
fi
if [[ -z "$AUDACITY_LIB_DIR" ]]; then
    echo "Error: Could not find installed Audacity lib-*.so; pass --lib-dir PATH." >&2
    exit 1
fi

# Auto-detect installed Audacity version
if [[ -z "$AUDACITY_VERSION" ]]; then
    if compgen -G "/var/db/pkg/media-sound/audacity-*" >/dev/null 2>&1; then
        pkg="$(basename "$(ls -d /var/db/pkg/media-sound/audacity-* | head -n 1)")"
        AUDACITY_VERSION="$(echo "$pkg" | sed -E 's/^audacity-([0-9]+\.[0-9]+\.[0-9]+).*/\1/')"
    elif command -v dpkg-query >/dev/null 2>&1; then
        AUDACITY_VERSION="$(dpkg-query -W -f='${Version}\n' audacity 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
    elif command -v rpm >/dev/null 2>&1; then
        AUDACITY_VERSION="$(rpm -q --qf '%{VERSION}\n' audacity 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
    elif command -v pacman >/dev/null 2>&1; then
        AUDACITY_VERSION="$(pacman -Q audacity 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
    fi
    if [[ -z "$AUDACITY_VERSION" ]] && command -v audacity >/dev/null 2>&1; then
        if command -v timeout >/dev/null 2>&1; then
            AUDACITY_VERSION="$(timeout 3 audacity --version </dev/null 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
        else
            AUDACITY_VERSION="$(audacity --version </dev/null 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
        fi
    fi
fi
if [[ -z "$AUDACITY_VERSION" ]]; then
    echo "Error: Could not detect installed Audacity version; pass --version X.Y.Z." >&2
    exit 1
fi

echo "Audacity version : ${AUDACITY_VERSION}"
echo "Audacity lib dir : ${AUDACITY_LIB_DIR}"

# Prepare Audacity 3.x headers matching AUDACITY_VERSION (without touching AUDACITY_SRC)
HEADERS_DIR="${BUILD_DIR}/audacity-${AUDACITY_VERSION}-headers"
if [[ -d "${AUDACITY_SRC}/libraries/lib-menus" ]]; then
    HEADERS_DIR="${AUDACITY_SRC}"
elif [[ -d "${AUDACITY_SRC}/.git" ]]; then
    TAG="Audacity-${AUDACITY_VERSION}"
    if ! git -C "${AUDACITY_SRC}" rev-parse --verify "refs/tags/${TAG}" >/dev/null 2>&1; then
        echo "Error: Git tag ${TAG} not found in ${AUDACITY_SRC}." >&2
        exit 1
    fi
    if [[ ! -d "${HEADERS_DIR}/libraries/lib-menus" ]]; then
        echo "Extracting headers from ${AUDACITY_SRC} (${TAG})..."
        rm -rf "${HEADERS_DIR}"
        mkdir -p "${HEADERS_DIR}"
        git -C "${AUDACITY_SRC}" archive "${TAG}" libraries | tar -x -C "${HEADERS_DIR}"
    fi
else
    echo "Error: ${AUDACITY_SRC} does not contain libraries/lib-menus or a git repo." >&2
    exit 1
fi

cmake -S "${SCRIPT_DIR}" -B "${BUILD_DIR}" \
    -DCMAKE_BUILD_TYPE=Release \
    -DAUDACITY_HEADERS_DIR="${HEADERS_DIR}" \
    -DAUDACITY_LIB_DIR="${AUDACITY_LIB_DIR}" \
    -DAUDACITY_VERSION_STRING="${AUDACITY_VERSION}"

cmake --build "${BUILD_DIR}" -j"$(nproc 2>/dev/null || echo 4)"
ctest --test-dir "${BUILD_DIR}" --output-on-failure

MODULE_SO="${BUILD_DIR}/mod-export-no-reencode.so"
echo "Built: ${MODULE_SO}"
ldd -r "${MODULE_SO}" >/dev/null && echo "Symbol check (ldd -r): OK"

if [[ "$INSTALL" -eq 1 ]]; then
    if [[ -d "$HOME/.audacity-data" ]]; then
        MODULES_DIR="$HOME/.audacity-data/modules"
    else
        MODULES_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/audacity/modules"
    fi
    mkdir -p "${MODULES_DIR}"
    cp -f "${MODULE_SO}" "${MODULES_DIR}/mod-export-no-reencode.so"
    echo "Installed to: ${MODULES_DIR}/mod-export-no-reencode.so"
    echo "Next: open Audacity 3 -> Edit > Preferences > Modules -> set 'mod-export-no-reencode' to Enabled, then restart Audacity."
fi
