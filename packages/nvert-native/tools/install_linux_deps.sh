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

download() {
  local url=$1 checksum=$2 archive=$3
  curl --fail --location --retry 3 --output "$work/$archive" "$url"
  printf '%s  %s\n' "$checksum" "$work/$archive" | sha256sum --check
  tar -xzf "$work/$archive" -C "$work"
}

download \
  'https://github.com/qpdf/qpdf/releases/download/v12.4.2/qpdf-12.4.2.tar.gz' \
  '8a58af5b6141319287c1883bec8bd1bd545b7567b7fc5e6ce5d25a1c85f36397' \
  'qpdf-12.4.2.tar.gz'
cmake -S "$work/qpdf-12.4.2" -B "$work/qpdf-build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$NVERT_NATIVE_PREFIX" \
  -DCMAKE_INSTALL_LIBDIR=lib \
  -DBUILD_STATIC_LIBS=OFF \
  -DBUILD_DOC=OFF
cmake --build "$work/qpdf-build" --parallel 2 --target libqpdf
cmake --install "$work/qpdf-build" --component lib
cmake --install "$work/qpdf-build" --component dev
cp "$work/qpdf-12.4.2/LICENSE.txt" "$NVERT_NATIVE_PREFIX/LICENSE.txt"

download \
  'https://downloads.sourceforge.net/project/lcms/lcms/2.19.1/lcms2-2.19.1.tar.gz' \
  'bfc54f7bab59fbc921012014a8032e4cba4abd46db47d46b76416a8c0b2815c8' \
  'lcms2-2.19.1.tar.gz'
cmake -S "$work/lcms2-2.19.1" -B "$work/lcms-build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$NVERT_NATIVE_PREFIX" \
  -DCMAKE_INSTALL_LIBDIR=lib \
  -DLCMS2_BUILD_STATIC=OFF \
  -DLCMS2_BUILD_TOOLS=OFF \
  -DLCMS2_BUILD_TESTS=OFF
cmake --build "$work/lcms-build" --parallel 2
cmake --install "$work/lcms-build"
cp "$work/lcms2-2.19.1/LICENSE" "$NVERT_NATIVE_PREFIX/LICENSE"

export PKG_CONFIG_PATH="$NVERT_NATIVE_PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
test "$(pkg-config --modversion libqpdf)" = '12.4.2'
test "$(pkg-config --modversion lcms2)" = '2.19'
