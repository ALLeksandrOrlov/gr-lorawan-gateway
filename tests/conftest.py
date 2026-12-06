"""Keep the pure-Python test job independent of the native DSP installation."""

# pytest evaluates markers after importing test modules. These integration
# modules import GNU Radio while being collected, so the explicit unit job
# excludes them before import. The full/radio job collects every module and
# therefore still fails on a broken or incomplete native installation.
DSP_COLLECTION_MODULES = frozenset(
    {
        "test_phy.py",
        "test_grc.py",
        "test_hardware_waveform.py",
    }
)


def pytest_addoption(parser):
    parser.addoption(
        "--without-dsp",
        action="store_true",
        help="Exclude modules requiring GNU Radio during collection; combine with -m 'not radio'",
    )


def pytest_ignore_collect(collection_path, config):
    return config.getoption("--without-dsp") and collection_path.name in DSP_COLLECTION_MODULES
