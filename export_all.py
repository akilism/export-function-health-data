#!/usr/bin/env python3
"""
Run all three Function Health exporters in a single browser session:
biomarkers (CSV), clinician notes (Markdown), and lab report PDFs.

Takes the same flags as the individual scripts.

Usage
-----
    python export_all.py                     # most recent draw -> ./
    python export_all.py --all --out-dir out # every draw into out/
    python export_all.py --list              # list draws for each exporter
"""

from __future__ import annotations

import copy
import sys
from typing import Any

import export_biomarkers
import export_notes
import export_reports
from fh_cli import build_parser, validate_cli_date
from fh_io import DateNotFoundError
from fh_session import FunctionSession


def _discover_latest_date(fetched: dict[str, Any]) -> str | None:
    """Safely find the latest draw date across biomarkers and lab reports."""
    candidate_dates: list[str] = []
    bio_records = export_biomarkers.extract_records(fetched.get("biomarkers"))
    if bio_records is not None:
        try:
            candidate_dates.extend(export_biomarkers.available_dates(bio_records))
        except Exception:
            pass
    rep_list = export_reports.extract_results(fetched.get("reports"))
    if rep_list is not None:
        try:
            candidate_dates.extend(export_reports.draws(rep_list))
        except Exception:
            pass
    return sorted(set(candidate_dates), reverse=True)[0] if candidate_dates else None


def run_all(fh, args) -> int:
    """Run all three exporters in one session without mixing draw dates or aborting early."""
    validate_cli_date(args)
    fetched: dict[str, Any] = {}
    fetch_errors: dict[str, str] = {}
    for key, endpoint in (
        ("biomarkers", "/results-report"),
        ("notes", "/notes"),
        ("reports", "/results"),
    ):
        try:
            fetched[key] = fh.api(endpoint)
        except Exception as e:
            fetch_errors[key] = str(e)

    # In default latest-draw mode, resolve a single consistent latest date across
    # biomarkers and lab reports so newer labs aren't silently paired with older notes.
    effective_args = copy.copy(args)
    if not args.list and not args.all and args.date is None:
        latest = _discover_latest_date(fetched)
        if latest:
            effective_args.date = latest
            print(f"• Latest draw date: {latest}")

    def _run_bio(payload: Any) -> int:
        records = export_biomarkers.extract_records(payload)
        if records is None:
            print("✗ Unexpected /results-report response structure.", file=sys.stderr)
            return 1
        return export_biomarkers.export_records(records, effective_args)

    def _run_notes(payload: Any) -> int:
        notes = export_notes.extract_notes(payload)
        if notes is None:
            print("✗ Unexpected /notes response structure.", file=sys.stderr)
            return 1
        return export_notes.export_notes_data(notes, effective_args, allow_unavailable=True)

    def _run_reports(payload: Any) -> int:
        results = export_reports.extract_results(payload)
        if results is None:
            print("✗ Unexpected /results response structure.", file=sys.stderr)
            return 1
        return export_reports.export_results_data(results, fh, effective_args)

    exporters = [
        ("biomarkers", "Biomarkers", _run_bio),
        ("notes", "Clinician notes", _run_notes),
        ("reports", "Lab reports", _run_reports),
    ]

    worst = 0
    for key, label, runner in exporters:
        print(f"\n=== {label} ===")
        if key in fetch_errors:
            print(f"✗ {label}: {fetch_errors[key]}", file=sys.stderr)
            worst = 1
            continue
        try:
            rc = runner(fetched[key])
            worst = max(worst, rc)
        except DateNotFoundError as e:
            # Preliminary/recent draws often don't have clinician notes yet; report it
            # transparently without preventing lab report PDFs from downloading.
            print(f"• {label}: {e}")
            if key != "notes":
                worst = 1
        except Exception as e:
            print(f"✗ {label}: {e}", file=sys.stderr)
            worst = 1
    return worst


def main() -> int:
    args = build_parser("Run all Function Health exporters in one session.").parse_args()
    try:
        with FunctionSession(
            args.profile,
            force_login=args.login,
            use_chrome=not args.chromium,
        ) as fh:
            return run_all(fh, args)
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
