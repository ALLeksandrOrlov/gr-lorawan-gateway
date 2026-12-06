"""One launcher for independently deployable gateway and server bootstrap tools."""

import importlib
import sys

COMMANDS = {
    "gateway": "lorawan_gateway.service.__main__",
    "network": "lorawan_gateway.network.__main__",
}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(
            "usage: lorawan-system {gateway,network} [options]\n\n"
            "gateway  GNU Radio packet gateway with an external network server\n"
            "network  Initialize ChirpStack deployment credentials\n\n"
            "Use lorawan-system COMMAND --help for component options."
        )
        return 0
    command = args.pop(0)
    if command not in COMMANDS:
        print(f"Unknown component: {command}", file=sys.stderr)
        return 2
    return importlib.import_module(COMMANDS[command]).main(args)


if __name__ == "__main__":
    raise SystemExit(main())
