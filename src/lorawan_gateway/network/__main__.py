"""Bootstrap the credentials used by the README's Compose commands."""

import argparse
from pathlib import Path

from .stack import DEFAULT_STATE_DIRECTORY, initialize


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-directory", type=Path, default=DEFAULT_STATE_DIRECTORY)
    parser.add_argument("command", choices=("init",))
    args = parser.parse_args(argv)
    initialize(args.state_directory)
    print(f"Stack credentials ready in {args.state_directory}; existing credentials preserved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
