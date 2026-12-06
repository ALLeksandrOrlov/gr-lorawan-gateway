"""Exercise native patch installation without building or importing GNU Radio."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REVISION = "fbbf6ea6684d00363096929c7ef015cabcfaeb6d"
INSTALLER = Path(__file__).resolve().parents[1] / "scripts/build_phy.sh"
PATCH = """--- a/frame.txt
+++ b/frame.txt
@@ -1 +1 @@
-original
+patched
"""


def executable(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def installation(tmp_path):
    if not shutil.which("patch") or not shutil.which("sh"):
        pytest.skip("The native installer requires a POSIX shell and patch")
    if sys.platform == "darwin":
        for arguments in (["--find", "clang++"], ["--show-sdk-path"]):
            if (
                not shutil.which("xcrun")
                or subprocess.run(["xcrun", *arguments], capture_output=True, timeout=10).returncode
            ):
                pytest.skip("The macOS installer requires Xcode Command Line Tools")

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(INSTALLER, scripts / "build_phy.sh")
    patches = tmp_path / "native/phy/patches"
    patches.mkdir(parents=True)
    (patches / "gr-lora_sdr-test.patch").write_text(PATCH)
    source = tmp_path / f".tools/gr-lora_sdr-{REVISION}"
    source.mkdir(parents=True)
    target = source / "frame.txt"
    target.write_text("original\n")

    prefix = tmp_path / ".env"
    binaries = prefix / "bin"
    binaries.mkdir(parents=True)
    (prefix / "conda-meta").mkdir()
    # Only patch handling is under test. Native compilation and post-build IQ
    # checks have their own integration checks and must not run in the unit job.
    executable(binaries / "python", "exit 0\n")
    executable(binaries / "cmake", 'printf "%s\\n" "$*" >> "$PHY_BUILD_LOG"\n')
    executable(binaries / "curl", 'printf "%s\\n" "Unexpected source download" >&2\nexit 1\n')
    build_log = tmp_path / "cmake.log"

    def run():
        return subprocess.run(
            ["sh", str(scripts / "build_phy.sh")],
            env={
                **os.environ,
                "LORAWAN_ENV_PREFIX": str(prefix),
                "PHY_BUILD_LOG": str(build_log),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    return target, build_log, run


def test_clean_source_is_patched_before_build(installation):
    target, build_log, run = installation
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert target.read_text() == "patched\n"
    assert len(build_log.read_text().splitlines()) == 3


def test_repeated_install_keeps_the_patch_applied(installation):
    target, build_log, run = installation
    for _ in range(2):
        result = run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert target.read_text() == "patched\n"
    assert len(build_log.read_text().splitlines()) == 6


def test_incompatible_source_stops_before_build(installation):
    target, build_log, run = installation
    target.write_text("incompatible source\n")
    result = run()
    assert result.returncode != 0
    assert target.read_text() == "incompatible source\n"
    assert not build_log.exists()
