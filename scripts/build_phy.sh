#!/bin/sh
# The Python bindings stay from the pinned conda package; the ABI is unchanged.
set -eu
cd "$(dirname "$0")/.."
project_root="$PWD"
env_prefix="${LORAWAN_ENV_PREFIX:-$project_root/.env}"
if [ ! -x "$env_prefix/bin/python" ] || [ ! -d "$env_prefix/conda-meta" ]; then
    printf '%s\n' "Create the conda environment from development/environment.yml first: $env_prefix" >&2
    exit 1
fi
# Conda supplies the libraries and CMake; macOS supplies the compiler and SDK.
if [ "$(uname -s)" = Darwin ]; then
    if ! xcrun --find clang++ >/dev/null 2>&1 || ! xcrun --show-sdk-path >/dev/null 2>&1; then
        printf '%s\n' 'Install Xcode Command Line Tools with xcode-select --install, then run this script again.' >&2
        exit 1
    fi
fi
revision=fbbf6ea6684d00363096929c7ef015cabcfaeb6d
source_dir="$project_root/.tools/gr-lora_sdr-$revision"
archive="$project_root/.tools/gr-lora_sdr.tar.gz"
export PATH="$env_prefix/bin:$PATH"
mkdir -p "$project_root/.tools"
if [ ! -d "$source_dir" ]; then
    curl -L --fail "https://github.com/tapparelj/gr-lora_sdr/archive/$revision.tar.gz" -o "$archive"
    tar -xzf "$archive" -C "$project_root/.tools"
fi
for patch_file in native/phy/patches/gr-lora_sdr-*.patch; do
    # Disable patch's direction guessing: a reverse probe must fail on a clean
    # source tree, so success means this change really is already installed.
    if ! patch -f -R -p1 --dry-run -d "$source_dir" < "$patch_file" >/dev/null 2>&1; then
        patch -f -p1 -d "$source_dir" < "$patch_file"
    fi
done
# The upstream build uses CONDA_PREFIX when present; keep installs isolated.
CONDA_PREFIX="$env_prefix" cmake -S "$source_dir" -B .tools/gr-build -G Ninja \
    -DCMAKE_PREFIX_PATH="$env_prefix" -DCMAKE_INSTALL_PREFIX="$env_prefix" \
    -DPYTHON_EXECUTABLE="$env_prefix/bin/python" -DCMAKE_BUILD_TYPE=RelWithDebInfo \
    -DENABLE_PYTHON=OFF -DENABLE_DOXYGEN=OFF
cmake --build .tools/gr-build -j 4
cmake --install .tools/gr-build

# Check the library reached by the installed Python bindings, not just the
# build output. The gateway requires this port to schedule Class A replies.
"$env_prefix/bin/python" - <<'PY'
import pmt
from gnuradio import lora_sdr

sync = lora_sdr.frame_sync(868900000, 125000, 7, False, [0x34], 4, 8)
ports = sync.message_ports_out()
if not any(
    pmt.eq(pmt.vector_ref(ports, index), pmt.intern("frame_timing"))
    for index in range(pmt.length(ports))
):
    raise SystemExit("Installed LoRa PHY has no frame_timing port; patched library was not loaded")
print("LoRa PHY installed; patched sample-timing interface verified.")
PY
