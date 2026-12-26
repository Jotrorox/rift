#!/usr/bin/env bash
# Build the C bindings and a reactor component in one step.
set -euo pipefail

sdk=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cc="${WASI_SDK_PATH:-/opt/wasi-sdk}/bin/clang"
bindgen=${WIT_BINDGEN:-wit-bindgen}
if [[ ! -x "$cc" ]]; then
    echo "Install wasi-sdk 27 and set WASI_SDK_PATH to its directory." >&2
    exit 1
fi
if [[ $("$bindgen" --version 2>/dev/null) != "wit-bindgen-cli 0.63.0" ]]; then
    echo "Install wit-bindgen-cli with cargo install wit-bindgen-cli --locked --version 0.63.0" >&2
    exit 1
fi
# wasi-libc provides WASI. Generating only the core world avoids a
# duplicate set of WASI types and keeps Rift's free helpers independent.
gen=$(mktemp -d "${TMPDIR:-/tmp}/rift-bindings.XXXXXXXX")
trap 'rm -rf "$gen"' EXIT
"$bindgen" c --world core --rename-world rift_plugin --out-dir "$gen" "$sdk/../../wit"
read -r -a cflags <<< "${CFLAGS:--O2 -Wall -Wextra}"
read -r -a ldflags <<< "${LDFLAGS:--Wl,--strip-debug}"
"$cc" --target=wasm32-wasip2 -mexec-model=reactor "${cflags[@]}" "${ldflags[@]}" \
    -I"$sdk" -I"$gen" "$@" "$gen/rift_plugin.c" "$sdk/rift_plugin_defaults.c" \
    "$gen/rift_plugin_component_type.o"
