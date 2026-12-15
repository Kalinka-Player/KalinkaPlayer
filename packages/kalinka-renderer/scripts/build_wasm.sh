#!/bin/bash
# Builds the browser renderer's DSD converter, kalinka_dsd.js and
# kalinka_dsd.wasm, into build-wasm/ (or $1). Needs Emscripten's emcmake on
# PATH: `source <emsdk>/emsdk_env.sh` first.
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
out=${1:-$here/build-wasm}
command -v emcmake >/dev/null || {
  echo "emcmake not found: source emsdk_env.sh from an Emscripten SDK first" >&2
  exit 1
}
emcmake cmake -S "$here/wasm" -B "$out" -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build "$out" --target kalinka_dsd --parallel
ls -l "$out/kalinka_dsd.js" "$out/kalinka_dsd.wasm"
