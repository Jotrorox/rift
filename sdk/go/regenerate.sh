#!/usr/bin/env bash
# The high-level SDK uses Rift's core interfaces. TinyGo supplies the
# WASI imports when it builds the plugin world.
set -euo pipefail

sdk=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$sdk"
case "${1:-}" in
    ""|--check) ;;
    *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

version=v0.7.0
if command -v wit-bindgen-go >/dev/null && [[ $(wit-bindgen-go --version) == *" $version" ]]; then
    generator=(wit-bindgen-go)
else
    generator=("${GO:-go}" run "go.bytecodealliance.org/cmd/wit-bindgen-go@$version")
fi
"${generator[@]}" generate \
    --world core \
    --package-root github.com/Jotrorox/rift/sdk/go/internal/gen \
    --out "$stage/gen" \
    ../../wit

if [[ "${1:-}" == "--check" ]]; then
    diff -ru internal/gen "$stage/gen" || {
        echo 'Run sdk/go/regenerate.sh to refresh the bindings' >&2
        exit 1
    }
else
    mkdir -p internal
    rm -rf internal/gen
    mv "$stage/gen" internal/gen
fi
