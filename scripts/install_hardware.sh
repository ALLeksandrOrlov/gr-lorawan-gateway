#!/bin/sh
# Add the hardware tools to an existing project environment without replacing
# its GNU Radio packages. This script does not enumerate, open or flash radios.
set -eu
cd "$(dirname "$0")/.."
project_root="$PWD"
env_prefix="${LORAWAN_ENV_PREFIX:-$project_root/.env}"
tools_dir="$project_root/.tools"

if [ ! -x "$env_prefix/bin/python" ] || [ ! -d "$env_prefix/conda-meta" ]; then
    printf '%s\n' "Create the conda environment from development/environment.yml first: $env_prefix" >&2
    exit 1
fi
if [ "$(uname -s)" = Darwin ]; then
    if ! xcrun --find clang++ >/dev/null 2>&1 || ! xcrun --show-sdk-path >/dev/null 2>&1; then
        printf '%s\n' 'Install Xcode Command Line Tools with xcode-select --install, then run this script again.' >&2
        exit 1
    fi
fi
if [ -n "${LORAWAN_MICROMAMBA:-}" ]; then
    micromamba_bin="$LORAWAN_MICROMAMBA"
elif [ -x "$tools_dir/bin/micromamba" ]; then
    micromamba_bin="$tools_dir/bin/micromamba"
elif command -v micromamba >/dev/null 2>&1; then
    micromamba_bin="$(command -v micromamba)"
else
    printf '%s\n' 'micromamba is required; set LORAWAN_MICROMAMBA to its executable.' >&2
    exit 1
fi

export PATH="$env_prefix/bin:$PATH"
export MAMBA_ROOT_PREFIX="${MAMBA_ROOT_PREFIX:-$tools_dir/mamba}"
mkdir -p "$tools_dir"

# Freeze the existing DSP environment: a solver conflict must fail visibly
# rather than silently upgrade the libraries used by the waveform experiments.
"$micromamba_bin" install --yes --freeze-installed --prefix "$env_prefix" \
    --override-channels --channel conda-forge --channel tapparelj \
    hackrf=2026.01.3 soapysdr=0.8.1 soapysdr-module-hackrf=0.3.6
"$env_prefix/bin/python" -m pip install \
    pyserial==3.5 esptool==4.8.1

if [ "$(uname -s)" = Darwin ]; then
    # Rebuild the 0.8.1 core with this checkout's actual prefix. The macOS conda
    # library can retain NUL padding in InstallRoot and fail to find its modules.
    # The matching conda Python bindings remain installed; their ABI stays 0.8.
    source_dir="$tools_dir/SoapySDR-soapy-sdr-0.8.1"
    build_dir="$tools_dir/soapy-build"
    archive="$tools_dir/soapysdr-0.8.1.tar.gz"
    source_url='https://github.com/pothosware/SoapySDR/archive/refs/tags/soapy-sdr-0.8.1.tar.gz'
    source_sha256=a508083875ed75d1090c24f88abef9895ad65f0f1b54e96d74094478f0c400e6
    if [ ! -f "$archive" ]; then
        curl --location --fail --retry 3 "$source_url" --output "$archive.part"
        mv "$archive.part" "$archive"
    fi
    "$env_prefix/bin/python" - "$archive" "$source_sha256" <<'PY'
import hashlib
import sys
from pathlib import Path

archive, expected = sys.argv[1:]
actual = hashlib.sha256(Path(archive).read_bytes()).hexdigest()
if actual != expected:
    raise SystemExit(f"Unexpected SoapySDR archive checksum: {archive}")
PY
    # The source tree and build cache belong to this installer. Re-extracting
    # restores the pinned source on repeated runs without touching project code.
    tar -xzf "$archive" -C "$tools_dir"
    cmake -S "$source_dir" -B "$build_dir" -G Ninja \
        -DCMAKE_INSTALL_PREFIX="$env_prefix" \
        -DCMAKE_PREFIX_PATH="$env_prefix" \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
        -DCMAKE_INSTALL_RPATH='@loader_path/../lib' \
        -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON \
        -DENABLE_PYTHON=OFF -DENABLE_TESTS=OFF
    cmake --build "$build_dir" --parallel 4
    cmake --install "$build_dir"
fi

# Check Python/core compatibility and module discovery without opening USB.
"$env_prefix/bin/python" - "$env_prefix" <<'PY'
import sys
from pathlib import Path

import SoapySDR

if SoapySDR.getABIVersion() != "0.8":
    raise SystemExit("Expected SoapySDR ABI 0.8")
root = SoapySDR.getRootPath()
if "\x00" in root or Path(root).resolve() != Path(sys.argv[1]).resolve():
    raise SystemExit(f"Unexpected SoapySDR installation root: {root!r}")
modules = [module for module in SoapySDR.listModules() if "hackrf" in Path(module).name.lower()]
if not modules:
    raise SystemExit("SoapySDR HackRF module was not found")
for module in modules:
    error = SoapySDR.loadModule(module)
    if error:
        raise SystemExit(f"Cannot load SoapySDR HackRF module: {error}")
    # Registering the factory loads libhackrf but does not enumerate or open USB.
    factories = dict(SoapySDR.getLoaderResult(module))
    if "hackrf" not in factories or factories["hackrf"]:
        raise SystemExit(f"HackRF driver registration failed: {factories}")
print("Hardware tools installed; SoapySDR bindings and HackRF driver loading verified.")
PY
