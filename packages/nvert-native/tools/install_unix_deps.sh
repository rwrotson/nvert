#!/usr/bin/env bash
set -euo pipefail

: "${NVERT_NATIVE_PREFIX:?set NVERT_NATIVE_PREFIX to an absolute installation path}"
case "$NVERT_NATIVE_PREFIX" in
  /*) ;;
  *) printf 'NVERT_NATIVE_PREFIX must be absolute\n' >&2; exit 2 ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$NVERT_NATIVE_PREFIX"

checksum_command=(sha256sum --check)
cmake_args=(-DCMAKE_INSTALL_LIBDIR=lib)
if [[ $(uname -s) == Darwin ]]; then
  checksum_command=(shasum -a 256 --check)
  cmake_args+=("-DCMAKE_INSTALL_NAME_DIR=$NVERT_NATIVE_PREFIX/lib")
fi

download() {
  local url=$1 checksum=$2 archive=$3
  curl --fail --location --retry 3 --retry-all-errors --connect-timeout 15 --max-time 120 \
    --output "$work/$archive" "$url"
  printf '%s  %s\n' "$checksum" "$work/$archive" | "${checksum_command[@]}"
  tar -xzf "$work/$archive" -C "$work"
}

download \
  'https://github.com/qpdf/qpdf/releases/download/v12.4.3/qpdf-12.4.3.tar.gz' \
  'c65364f01a47bdbbe3347288fcb47974138192b780827ef815fc677429733563' \
  'qpdf-12.4.3.tar.gz'
cmake -S "$work/qpdf-12.4.3" -B "$work/qpdf-build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$NVERT_NATIVE_PREFIX" \
  "${cmake_args[@]}" \
  -DBUILD_STATIC_LIBS=OFF \
  -DBUILD_DOC=OFF
cmake --build "$work/qpdf-build" --parallel 2 --target libqpdf
cmake --install "$work/qpdf-build" --component lib
cmake --install "$work/qpdf-build" --component dev
cp "$work/qpdf-12.4.3/LICENSE.txt" "$NVERT_NATIVE_PREFIX/LICENSE.txt"

download \
  'https://github.com/mm2/Little-CMS/releases/download/lcms2.20/lcms2-2.20.tar.gz' \
  '18ff5504fa9cc8a2b1f3591180d90ead16c8a2ea78e530523b46eab70e1ca6b9' \
  'lcms2-2.20.tar.gz'
cmake -S "$work/lcms2-2.20" -B "$work/lcms-build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$NVERT_NATIVE_PREFIX" \
  "${cmake_args[@]}" \
  -DLCMS2_BUILD_STATIC=OFF \
  -DLCMS2_BUILD_TOOLS=OFF \
  -DLCMS2_BUILD_TESTS=OFF
cmake --build "$work/lcms-build" --parallel 2
cmake --install "$work/lcms-build"
cp "$work/lcms2-2.20/LICENSE" "$NVERT_NATIVE_PREFIX/LICENSE"

export PKG_CONFIG_PATH="$NVERT_NATIVE_PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
test "$(pkg-config --modversion libqpdf)" = '12.4.3'
test "$(pkg-config --modversion lcms2)" = '2.20'
