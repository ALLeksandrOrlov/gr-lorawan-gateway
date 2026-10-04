#!/bin/sh
# The Python bindings stay from the pinned conda package; the ABI is unchanged.
set -eu
cd "$(dirname "$0")/.."
project_root="$PWD"
env_prefix="${LORAWAN_ENV_PREFIX:-$project_root/.env}"
revision=fbbf6ea6684d00363096929c7ef015cabcfaeb6d
source_dir="$project_root/.tools/gr-lora_sdr-$revision"
archive="$project_root/.tools/gr-lora_sdr.tar.gz"
export PATH="$env_prefix/bin:$PATH"
mkdir -p "$project_root/.tools"
if [ ! -d "$source_dir" ]; then
    curl -L --fail "https://github.com/tapparelj/gr-lora_sdr/archive/$revision.tar.gz" -o "$archive"
    tar -xzf "$archive" -C "$project_root/.tools"
fi
if ! patch -R -p1 --dry-run -d "$source_dir" < patches/gr-lora_sdr-sync-bounds.patch >/dev/null 2>&1; then
    patch -p1 -d "$source_dir" < patches/gr-lora_sdr-sync-bounds.patch
fi
# The upstream build uses CONDA_PREFIX when present; keep installs isolated.
CONDA_PREFIX="$env_prefix" cmake -S "$source_dir" -B .tools/gr-build -G Ninja \
    -DCMAKE_PREFIX_PATH="$env_prefix" -DCMAKE_INSTALL_PREFIX="$env_prefix" \
    -DPYTHON_EXECUTABLE="$env_prefix/bin/python" -DCMAKE_BUILD_TYPE=RelWithDebInfo \
    -DENABLE_PYTHON=OFF -DENABLE_DOXYGEN=OFF
cmake --build .tools/gr-build -j 4
cmake --install .tools/gr-build
