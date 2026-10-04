#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export CARGO_HOME="${CARGO_HOME:-$PWD/.tools/cargo}"
if [ -d "$PWD/.env/bin" ]; then
    export PATH="$PWD/.env/bin:$PATH"
fi
cargo build --locked --release --manifest-path native/codec/Cargo.toml
