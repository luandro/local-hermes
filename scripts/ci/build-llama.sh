#!/usr/bin/env bash
# Build llama-server for CI: same flags as setup.sh (native CPU, embedded SGEMM, no BLAS).
# Usage: scripts/ci/build-llama.sh <tag> <dest>   -> <dest>/bin/llama-server
set -euo pipefail
TAG="$1"; DEST="$2"
SRC="$(mktemp -d)"
curl -fsSL --retry 5 -o "$SRC/src.tar.gz" "https://github.com/ggml-org/llama.cpp/archive/refs/tags/$TAG.tar.gz"
tar -xzf "$SRC/src.tar.gz" -C "$SRC" --strip-components=1
cmake -S "$SRC" -B "$SRC/build" -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON -DGGML_BLAS=OFF \
  -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DBUILD_SHARED_LIBS=OFF
cmake --build "$SRC/build" --config Release --target llama-server -j"$(nproc)"
mkdir -p "$DEST/bin"
cp "$SRC/build/bin/llama-server" "$DEST/bin/"
echo "$TAG" > "$DEST/TAG"
"$DEST/bin/llama-server" --version 2>&1 | head -3 || true
rm -rf "$SRC"
