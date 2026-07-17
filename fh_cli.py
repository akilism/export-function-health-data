"""Shared CLI arguments for the Function Health exporters.

Every exporter accepts the same flags:

    --out-dir DIR   directory to write output files into (default: .)
    --date DATE     draw date to export, YYYY-MM-DD (default: most recent)
    --all           export every draw
    --list          list available draws and exit
    --profile DIR   Chrome profile dir used to persist your login
    --login         force a visible Chrome login window
"""

from __future__ import annotations

import argparse

from fh_session import DEFAULT_PROFILE


def build_parser(description: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--out-dir", default=".", help="directory to write output files into")
    ap.add_argument("--date", default=None, help="draw date (YYYY-MM-DD); default = most recent")
    ap.add_argument("--all", action="store_true", help="export every draw")
    ap.add_argument("--list", action="store_true", help="list available draws and exit")
    ap.add_argument("--profile", default=str(DEFAULT_PROFILE), help="Chrome profile dir")
    ap.add_argument("--login", action="store_true", help="force a visible login window")
    return ap


def resolve_targets(dates: list[str], args) -> list[str]:
    """Pick which draw dates to process from --all / --date / default-latest."""
    if not dates:
        return []
    if args.all:
        return dates
    target = args.date or dates[0]
    if target not in dates:
        raise SystemExit(f"✗ No draw on {target}. Available: {', '.join(dates)}")
    return [target]
