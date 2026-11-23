"""Command-line entry point for VR Diagnostics."""

import argparse
from collections.abc import Sequence
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
import sys
from uuid import UUID

from .config import Settings, config_path, convert_setting, load_settings, save_settings


def _parse_session_id(value: str) -> str:
    try:
        return UUID(value).hex
    except ValueError as error:
        raise argparse.ArgumentTypeError("invalid recording ID") from error


def _config(args) -> None:
    if args.config_command == "devices":
        from .sources.gpu import gpus
        from .sources.network import adapters

        print("Network adapters")
        for adapter in adapters():
            connected = {True: "up", False: "down", None: "unknown"}[adapter.connected]
            print(f"  {adapter.path.name}  {adapter.kind}  {connected}"
                  + (f"  USB {adapter.usb_id}" if adapter.usb_id else ""))
        print("GPUs")
        for gpu in gpus():
            print(f"  {gpu.card}  {gpu.device.name}  {gpu.vendor or 'unknown'}  {gpu.driver or 'unknown'}")
        return
    values = asdict(load_settings(args.config))
    if args.config_command == "show":
        print(args.config)
        for key, value in values.items():
            print(f"{key} = {value!r}")
        return
    values[args.key] = convert_setting(args.key, args.value)
    save_settings(args.config, Settings.from_values(values))


def main(argv: Sequence[str] | None = None) -> int:
    """Parse command-line arguments and return the process exit code."""
    parser = argparse.ArgumentParser(
        prog="vr-diagnostics", description="Record and analyze VR performance on Linux."
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('vr-diagnostics')}"
    )
    parser.add_argument("--config", type=Path, default=config_path(), help="use this TOML settings file")
    subparsers = parser.add_subparsers(dest="command")
    capture = subparsers.add_parser("record", help="record a diagnosis session")
    capture.add_argument("--output-directory", dest="session_dir", help="override the session directory")
    capture.add_argument("--network-adapter", help="override the configured network interface")
    capture.add_argument("--gpu", help="override the configured DRM card or PCI address")
    capture.add_argument("--steamvr-dir", help="override the SteamVR installation directory")
    capture.add_argument("--session-id", type=_parse_session_id, help=argparse.SUPPRESS)
    report = subparsers.add_parser("report", help="summarize a diagnosis session")
    report.add_argument("session", type=Path)
    compare = subparsers.add_parser("compare", help="compare two diagnosis sessions")
    compare.add_argument("first", type=Path)
    compare.add_argument("second", type=Path)
    subparsers.add_parser("gui", help="open the desktop interface")
    config = subparsers.add_parser("config", help="view and change local settings")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("show", help="show current settings")
    config_commands.add_parser("devices", help="list available local adapters and GPUs")
    set_config = config_commands.add_parser("set", help="set one configuration value")
    set_config.add_argument("key", choices=tuple(asdict(Settings())))
    set_config.add_argument("value")
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            from .recorder import record

            values = asdict(load_settings(args.config))
            for key in ("session_dir", "network_adapter", "gpu", "steamvr_dir"):
                value = getattr(args, key)
                if value is not None:
                    values[key] = value
            record(Settings.from_values(values), session_id=args.session_id)
        elif args.command in ("report", "compare"):
            from .analysis import analyze
            from .presentation import render_compare, render_report

            print(render_report(analyze(args.session)) if args.command == "report"
                  else render_compare(analyze(args.first), analyze(args.second)))
        elif args.command == "gui":
            try:
                from .gui import run_gui
            except ImportError as error:
                print(f"{parser.prog}: GUI unavailable ({error}). Install vr-diagnostics[gui].", file=sys.stderr)
                return 1
            return run_gui(args.config)
        elif args.command == "config":
            _config(args)
        else:
            parser.print_help()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return 1
    return 0
