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

import sys

import export_biomarkers
import export_notes
import export_reports
from fh_cli import build_parser
from fh_session import FunctionSession

EXPORTERS = [
    ("Biomarkers", export_biomarkers.run),
    ("Clinician notes", export_notes.run),
    ("Lab reports", export_reports.run),
]


def main() -> int:
    args = build_parser("Run all Function Health exporters in one session.").parse_args()

    try:
        with FunctionSession(args.profile, force_login=args.login) as fh:
            worst = 0
            for label, run in EXPORTERS:
                print(f"\n=== {label} ===")
                try:
                    worst = max(worst, run(fh, args))
                except Exception as e:
                    print(f"✗ {label}: {e}", file=sys.stderr)
                    worst = 1
            return worst
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
