"""CLI entry point: `python -m context_pilot` or `contextpilot scan ...`"""

import sys
from .scan import main as _scan_main


def main():
    # Pass through: if first arg is "scan", strip it and run the scanner
    args = sys.argv[1:]
    if args and args[0] == "scan":
        args = args[1:]  # strip "scan" so argparse sees the positional arg
    _scan_main(args if args else None)


if __name__ == "__main__":
    main()
