from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import (
    TOOL_VERSION,
    Inspection,
    PatchResult,
    PatcherError,
    PhoenixPatcher,
    discover_executable,
)


def _inspection_dict(inspection: Inspection) -> dict:
    return {
        "executable": str(inspection.executable),
        "state": inspection.state.value,
        "size": inspection.size,
        "sha256": inspection.sha256,
        "running_pids": list(inspection.running_pids),
        "backup_path": str(inspection.backup_path),
        "backup_valid": inspection.backup_valid,
    }


def _print_inspection(inspection: Inspection) -> None:
    labels = {
        "missing": "Phoenix not found",
        "clean": "Clean - ready to patch",
        "patched": "Patched - persistent across restarts",
        "unknown": "Unsupported or modified build",
    }
    print(f"Status:   {labels[inspection.state.value]}")
    print(f"Path:     {inspection.executable}")
    if inspection.size is not None:
        print(f"Size:     {inspection.size} bytes")
    if inspection.sha256:
        print(f"SHA-256:  {inspection.sha256}")
    if inspection.running_pids:
        print(f"Running:  Yes (PID {', '.join(map(str, inspection.running_pids))})")
    else:
        print("Running:  No")
    print(f"Backup:   {inspection.backup_path}")
    print(f"Verified: {'Yes' if inspection.backup_valid else 'No'}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="PhoenixPatcher",
        description="Persistent access-gate, build-expiry, and desktop-notification fixes for Discord Phoenix 0.1.0.2208.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {TOOL_VERSION}")
    parser.add_argument("--path", type=Path, help="Path to Phoenix app\\Discord.exe")
    parser.add_argument("--backup-dir", type=Path, help="Override the verified backup directory")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Inspect Phoenix without changing it")
    patch = commands.add_parser("patch", help="Back up and permanently patch Phoenix")
    patch.add_argument("--launch", action="store_true", help="Launch Phoenix after a successful patch")
    commands.add_parser("fix-window", help="Clear Phoenix's saved minimized-window flag")
    commands.add_parser("restore", help="Restore the original bytes from the verified patch state")
    commands.add_parser("launch", help="Launch Phoenix")
    return parser


def run(argv: list[str]) -> int:
    json_output = "--json" in argv
    try:
        if len(argv) >= 2 and argv[-2] == "notifications-activate":
            from .notifications import activate_notification

            service_parser = argparse.ArgumentParser(prog="PhoenixPatcher", add_help=False)
            service_parser.add_argument("--path", type=Path)
            service_args = service_parser.parse_args(argv[:-2])
            executable = service_args.path or discover_executable()
            activate_notification(executable.absolute(), argv[-1])
            return 0
        if argv and argv[-1] == "notifications-run":
            from .notifications import run_service

            service_parser = argparse.ArgumentParser(prog="PhoenixPatcher", add_help=False)
            service_parser.add_argument("--path", type=Path)
            service_args = service_parser.parse_args(argv[:-1])
            return run_service(service_args.path or discover_executable())
        args = build_parser().parse_args(argv)
        executable = args.path or discover_executable()
        patcher = PhoenixPatcher(executable, backup_dir=args.backup_dir)
        if args.command == "status":
            inspection = patcher.inspect()
            if args.json:
                print(json.dumps(_inspection_dict(inspection), indent=2))
            else:
                _print_inspection(inspection)
            return 0 if inspection.state.value != "missing" else 2
        if args.command == "fix-window":
            changed = patcher.fix_minimized_launch()
            message = (
                "Saved minimized-window flag cleared; Phoenix will open normally."
                if changed
                else "No saved minimized-window flag needed changing."
            )
            if args.json:
                print(json.dumps({"changed": changed, "message": message}, indent=2))
            else:
                print(message)
            return 0
        if args.command == "launch":
            patcher.launch()
            if args.json:
                print(json.dumps({"launched": True, "executable": str(executable)}, indent=2))
            else:
                print(f"Launched {executable}")
            return 0

        result: PatchResult = patcher.patch() if args.command == "patch" else patcher.restore()
        if args.command == "patch" and args.launch:
            patcher.launch()
        if args.json:
            print(
                json.dumps(
                    {
                        "changed": result.changed,
                        "message": result.message,
                        "inspection": _inspection_dict(result.inspection),
                    },
                    indent=2,
                )
            )
        else:
            print(result.message)
            _print_inspection(result.inspection)
        return 0
    except PatcherError as error:
        if json_output:
            print(json.dumps({"error": str(error)}, indent=2), file=sys.stderr)
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        if json_output:
            print(json.dumps({"error": str(error)}, indent=2), file=sys.stderr)
        else:
            print(f"File-system error: {error}", file=sys.stderr)
        return 1
