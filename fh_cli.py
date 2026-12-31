"""Shared CLI arguments for the Function Health exporters.

Every exporter accepts the same flags:

    --out-dir DIR   directory to write output files into (default: .)
    --date DATE     draw date to export, YYYY-MM-DD (mutually exclusive with --all)
    --all           export every draw (mutually exclusive with --date)
    --list          list available draws and exit
    --profile DIR   Chrome profile dir used to persist your login
    --login         force a visible Chrome login window
    --chromium      use Playwright bundled Chromium instead of installed Chrome
"""

from __future__ import annotations

import argparse

from fh_io import DateNotFoundError, parse_cli_date
from fh_session import DEFAULT_PROFILE


def build_parser(description: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--out-dir", default=".", help="directory to write output files into")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--date", default=None, help="draw date (YYYY-MM-DD); default = most recent")
    scope.add_argument("--all", action="store_true", help="export every draw")
    ap.add_argument("--list", action="store_true", help="list available draws and exit")
    ap.add_argument("--profile", default=str(DEFAULT_PROFILE), help="Chrome profile dir")
    ap.add_argument("--login", action="store_true", help="force a visible login window")
    ap.add_argument(
        "--chromium",
        action="store_true",
        help="use Playwright bundled Chromium instead of installed Chrome",
    )
    return ap


def validate_cli_date(args) -> str | None:
    """Validate an explicit --date flag regardless of --list mode."""
    if args.date is None:
        return None
    strict = parse_cli_date(args.date)
    if not strict:
        raise DateNotFoundError(f"Invalid --date format (expected YYYY-MM-DD): {args.date}")
    return strict


def resolve_targets(dates: list[str], args) -> list[str]:
    """Pick which draw dates to process from --all / --date / default-latest.

    Always validates and enforces an explicit --date, even when `dates` is empty.
    Raises DateNotFoundError (rather than SystemExit) when no matching draw exists.
    """
    strict = validate_cli_date(args)
    if strict is not None:
        if strict not in dates:
            avail = ", ".join(dates) if dates else "none"
            raise DateNotFoundError(f"No draw on {strict}. Available: {avail}")
        return [strict]
    if not dates:
        raise DateNotFoundError("No dated draws available.")
    if args.all:
        return list(dates)
    return [dates[0]]
