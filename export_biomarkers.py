#!/usr/bin/env python3
"""
Export Function Health biomarker results to CSV, by lab draw.

Pulls `/api/v1/results-report` and, for the requested draw, writes a CSV with
columns: test, result, lab range, ideal. Older draws include the full panel
(e.g. markers not re-tested in the latest draw). Session/login is handled by
fh_session.FunctionSession.

Usage
-----
    python export_biomarkers.py                    # most recent draw
    python export_biomarkers.py --date 2026-01-03  # a specific draw
    python export_biomarkers.py --all              # every draw
    python export_biomarkers.py --list             # list draws, no export
    python export_biomarkers.py --out-dir results
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from fh_cli import build_parser, resolve_targets
from fh_session import FunctionSession


def format_ideal(rec: dict) -> str:
    lo, hi = rec.get("optimalRangeMin"), rec.get("optimalRangeMax")
    has = lambda v: v is not None and v != ""
    if has(lo) and has(hi):
        return f"{lo} - {hi}"
    if has(hi):
        return f"< {hi}"
    if has(lo):
        return f"> {lo}"
    return ""


def all_results(rec: dict) -> list[dict]:
    """Every dated result for one biomarker: current + previous + past draws."""
    out = []
    for key in ("currentResult", "previousResult"):
        v = rec.get(key)
        if isinstance(v, dict):
            out.append(v)
    past = rec.get("pastResults")
    if isinstance(past, list):
        out.extend(x for x in past if isinstance(x, dict))
    return out


def available_dates(records: list[dict]) -> list[str]:
    dates = set()
    for r in records:
        for res in all_results(r):
            if res.get("dateOfService"):
                dates.add(res["dateOfService"])
    return sorted(dates, reverse=True)


def rows_for(records: list[dict], draw_date: str) -> list[dict]:
    rows = []
    for r in records:
        match = next(
            (res for res in all_results(r) if res.get("dateOfService") == draw_date),
            None,
        )
        if not match:
            continue
        units = r.get("units") or ""
        result = f"{match.get('displayResult', '')}"
        if units:
            result = f"{result} {units}"
        rows.append(
            {
                "test": (r.get("biomarker") or {}).get("name", "").strip(),
                "result": result.strip(),
                "lab range": r.get("rangeString") or "",
                "ideal": format_ideal(r),
            }
        )
    return rows


def write_csv(path: Path, rows: list[dict]) -> None:
    fields = ["test", "result", "lab range", "ideal"]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    records = fh.api("/results-report")["data"]["biomarkerResultsRecord"]

    dates = available_dates(records)
    if not dates:
        print("✗ No dated results found.", file=sys.stderr)
        return 1

    if args.list:
        print("Available draw dates:")
        for d in dates:
            print(f"  {d}")
        return 0

    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    for date in resolve_targets(dates, args):
        rows = rows_for(records, date)
        out_path = out_dir / f"biomarkers_{date}.csv"
        write_csv(out_path, rows)
        print(f"✓ {out_path} ({len(rows)} biomarkers)")
    return 0


def main() -> int:
    args = build_parser("Export Function Health biomarker results to CSV.").parse_args()
    try:
        with FunctionSession(args.profile, force_login=args.login) as fh:
            return run(fh, args)
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
