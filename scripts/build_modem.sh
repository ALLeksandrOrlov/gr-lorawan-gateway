#!/bin/sh
# Build the desktop RadioLib stack against an exact, verified upstream archive.
set -eu
cd "$(dirname "$0")/.."
project_root="$PWD"
env_prefix="${LORAWAN_ENV_PREFIX:-$project_root/.env}"
export PATH="$env_prefix/bin:$PATH"
if ! command -v cmake >/dev/null 2>&1; then
    python -m pip install 'cmake>=3.16,<5'
fi
python - <<'PY'
import hashlib
import io
import tarfile
import urllib.request
from pathlib import Path

version = "7.8.1"
expected = "d1ace7b75f6a4e56fd1338485a08348dc48cec9f2dcae9c0cbbeadfeb4b91fd1"
archive = Path(f".tools/RadioLib-{version}.tar.gz")
archive.parent.mkdir(exist_ok=True)
if not archive.exists():
    url = f"https://codeload.github.com/jgromes/RadioLib/tar.gz/refs/tags/{version}"
    archive.write_bytes(urllib.request.urlopen(url, timeout=60).read())
data = archive.read_bytes()
if hashlib.sha256(data).hexdigest() != expected:
    raise SystemExit("RadioLib archive checksum mismatch")
with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
    source.extractall(".tools", filter="data")
PY
cmake -S native/modem -B .tools/modem-build \
  -DRADIOLIB_SOURCE="$project_root/.tools/RadioLib-7.8.1" -DCMAKE_BUILD_TYPE=Release
cmake --build .tools/modem-build -j 4
