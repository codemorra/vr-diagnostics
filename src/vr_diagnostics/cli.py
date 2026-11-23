"""Command-line entry point for VR Diagnostics."""

import argparse
from collections.abc import Sequence
from importlib.metadata import version


def main(argv: Sequence[str] | None = None) -> int:
    """Parse command-line arguments and return the process exit code."""
    parser = argparse.ArgumentParser(
        prog="vr-diagnostics", description="Record and analyze VR performance on Linux."
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('vr-diagnostics')}"
    )
    parser.parse_args(argv)
    parser.print_help()
    return 0
