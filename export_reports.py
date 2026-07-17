#!/usr/bin/env python3
"""
Download Function Health lab report PDFs, organized by lab draw.

Each draw has one or more documents (e.g. "Lab Results of Record" and
"Lab Order Request"). `/api/v1/results` lists them with a storage `location`;
the PDF itself is fetched via `POST /api/v1/result` with `{"location": <path>}`.

Usage
-----
    python export_reports.py                     # PDFs for the most recent draw
    python export_reports.py --date 2026-01-03   # a specific draw
    python export_reports.py --all               # every draw
    python export_reports.py --list              # list draws + documents, no download
    python export_reports.py --out-dir reports
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from fh_cli import build_parser, resolve_targets
from fh_session import FunctionSession


def slugify(text: str) -> str:
    return re.sub(r"[^\w.-]+", "_", text).strip("_")


def draws(results: list[dict]) -> list[str]:
    return sorted({r["date"][:10] for r in results if r.get("date")}, reverse=True)


def docs_for(results: list[dict], date: str) -> list[dict]:
    for r in results:
        if r.get("date", "")[:10] == date:
            return r.get("urls") or []
    return []


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    results = fh.api("/results")

    if not isinstance(results, list) or not results:
        print("✗ No lab results found.", file=sys.stderr)
        return 1

    dates = draws(results)

    if args.list:
        for d in dates:
            print(d)
            for doc in docs_for(results, d):
                status = doc.get("doc_status", "")
                print(f"    - {doc.get('display_name','(unnamed)')} [{status}]")
        return 0

    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    for date in resolve_targets(dates, args):
        for doc in docs_for(results, date):
            location = doc.get("url")
            if not location:
                continue
            ext = location.rsplit(".", 1)[-1] if "." in location else "pdf"
            name = slugify(doc.get("display_name") or "document")
            status = doc.get("doc_status", "")
            suffix = f"_{status}" if status and status != "final" else ""
            out_path = out_dir / f"{date}_{name}{suffix}.{ext}"
            try:
                data = fh.api_bytes("/result", {"location": location})
            except Exception as e:
                print(f"  ✗ {out_path.name}: {e}", file=sys.stderr)
                continue
            out_path.write_bytes(data)
            count += 1
            print(f"  ✓ {out_path.name} ({len(data):,} bytes)")

    print(f"✓ Downloaded {count} document(s) to {out_dir}")
    return 0


def main() -> int:
    args = build_parser("Download Function Health lab report PDFs.").parse_args()
    try:
        with FunctionSession(args.profile, force_login=args.login) as fh:
            return run(fh, args)
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
