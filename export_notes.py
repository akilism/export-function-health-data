#!/usr/bin/env python3
"""
Export Function Health physician notes to a Markdown file, per lab draw.

Function's clinicians write a note for each biomarker category after a draw is
reviewed. This pulls `/api/v1/notes`, groups the notes by the draw's visit date,
and writes a readable Markdown document.

Usage
-----
    python export_notes.py                     # most recent reviewed draw
    python export_notes.py --date 2026-01-03   # a specific draw
    python export_notes.py --all               # every draw with notes
    python export_notes.py --list              # show draws that have notes
    python export_notes.py --out-dir notes
"""

from __future__ import annotations

import sys
from pathlib import Path

from fh_cli import build_parser, resolve_targets
from fh_session import FunctionSession


def draw_date_of(entry: dict) -> str | None:
    """The lab-draw date a notes entry belongs to (from its visit)."""
    visits = entry.get("visits") or []
    if visits and visits[0].get("visit_date"):
        return visits[0]["visit_date"][:10]
    if entry.get("date"):
        return entry["date"][:10]
    return None


def available_dates(notes: list[dict]) -> list[str]:
    dates = {d for e in notes if (d := draw_date_of(e))}
    return sorted(dates, reverse=True)


def build_markdown(entries: list[dict], draw_date: str) -> tuple[str, int]:
    lines = [f"# Function Health — Physician Notes ({draw_date})", ""]
    n = 0
    for entry in entries:
        for note in entry.get("notes") or []:
            category = (note.get("category") or {}).get("categoryName") or "General"
            text = (note.get("note") or "").strip()
            if not text:
                continue
            n += 1
            lines.append(f"## {category}")
            lines.append("")
            lines.append(text)
            lines.append("")
    return "\n".join(lines).rstrip() + "\n", n


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    notes = fh.api("/notes")

    if not isinstance(notes, list) or not notes:
        print("✗ No physician notes available yet (draws are reviewed after results finalize).", file=sys.stderr)
        return 1

    dates = available_dates(notes)
    if args.list:
        print("Draws with physician notes:")
        for d in dates:
            print(f"  {d}")
        return 0

    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    for draw_date in resolve_targets(dates, args):
        entries = [e for e in notes if draw_date_of(e) == draw_date]
        markdown, n = build_markdown(entries, draw_date)
        out_path = out_dir / f"doctor_notes_{draw_date}.md"
        out_path.write_text(markdown)
        print(f"✓ {out_path} ({n} category notes)")
    return 0


def main() -> int:
    args = build_parser("Export Function Health physician notes to Markdown.").parse_args()
    try:
        with FunctionSession(args.profile, force_login=args.login) as fh:
            return run(fh, args)
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
