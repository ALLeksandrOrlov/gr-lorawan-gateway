#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
exec .env/bin/python -m lorawan_gateway.simulation "$@"
