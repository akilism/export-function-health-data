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
from typing import Any

from fh_cli import build_parser, resolve_targets, validate_cli_date
from fh_io import (
    DateNotFoundError,
    atomic_write_text,
    ensure_output_dir,
    escape_html_brackets,
    first_valid_date,
    normalize_date,
)
from fh_session import FunctionSession


def visit_dates_of(entry: dict[str, Any]) -> list[str]:
    """Return unique valid YYYY-MM-DD draw/visit dates for a notes entry."""
    dates: list[str] = []
    seen: set[str] = set()
    visits = entry.get("visits")
    if isinstance(visits, list):
        for v in visits:
            if isinstance(v, dict):
                d = first_valid_date(v.get("visit_date"), v.get("visitDate"), v.get("date"))
                if d and d not in seen:
                    seen.add(d)
                    dates.append(d)
    if not dates:
        d = normalize_date(entry.get("date"))
        if d:
            dates.append(d)
    return dates


def draw_date_of(entry: dict[str, Any]) -> str | None:
    """Primary lab-draw date a notes entry belongs to (backwards-compatible helper)."""
    vdates = visit_dates_of(entry)
    return vdates[0] if vdates else None


def _count_malformed_notes(notes: list[Any]) -> int:
    """Count malformed note entries, non-list note collections, or non-string note bodies."""
    malformed = 0
    for entry in notes:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        raw_items = entry.get("notes")
        if raw_items is None:
            continue
        if not isinstance(raw_items, list):
            malformed += 1
            continue
        for item in raw_items:
            if not isinstance(item, dict):
                malformed += 1
                continue
            body = item.get("note")
            if body is not None and not isinstance(body, str):
                malformed += 1
    return malformed


def _has_populated_notes(entries: list[dict[str, Any]]) -> bool:
    for entry in entries:
        raw_items = entry.get("notes")
        if not isinstance(raw_items, list):
            continue
        for note in raw_items:
            if isinstance(note, dict) and isinstance(note.get("note"), str) and note["note"].strip():
                return True
    return False


def group_entries(notes: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Group note entries by primary draw date while retaining undated entries."""
    by_date: dict[str, list[dict[str, Any]]] = {}
    undated: list[dict[str, Any]] = []
    for entry in notes:
        if not isinstance(entry, dict):
            continue
        vdates = visit_dates_of(entry)
        if not vdates:
            undated.append(entry)
        else:
            by_date.setdefault(vdates[0], []).append(entry)
    return by_date, undated


def available_dates(notes: list[dict[str, Any]]) -> list[str]:
    """Return draw dates that contain at least one populated clinician note."""
    by_date, _ = group_entries(notes)
    return sorted((d for d, entries in by_date.items() if _has_populated_notes(entries)), reverse=True)


def build_markdown(entries: list[dict[str, Any]], label: str) -> tuple[str, int]:
    lines = [f"# Function Health — Physician Notes ({label})", ""]
    n = 0
    for entry in entries:
        vdates = visit_dates_of(entry)
        if len(vdates) > 1:
            lines.append(f"_Associated visit dates: {', '.join(vdates)}_")
            lines.append("")
        raw_items = entry.get("notes")
        if not isinstance(raw_items, list):
            continue
        for note in raw_items:
            if not isinstance(note, dict):
                continue
            cat = note.get("category")
            category = (cat.get("categoryName") if isinstance(cat, dict) else None) or "General"
            body = note.get("note")
            if not isinstance(body, str) or not body.strip():
                continue
            text = body.strip()
            n += 1
            lines.append(f"## {escape_html_brackets(str(category).strip())}")
            lines.append("")
            lines.append(escape_html_brackets(text))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n", n


def extract_notes(payload: Any) -> list[dict[str, Any]] | None:
    """Safely validate and extract the notes list from /notes payload."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return payload["data"]
    return None


def export_notes_data(notes: list[dict[str, Any]], args, *, allow_unavailable: bool = False) -> int:
    """Export an already-fetched /notes list.

    When `allow_unavailable=True` (used by `export_all.py`), cleanly empty or pending
    draws print an informational message and return 0, while malformed note records
    always report an error and return 1.
    """
    validate_cli_date(args)
    if not isinstance(notes, list):
        print("✗ Unexpected /notes response structure.", file=sys.stderr)
        return 1

    malformed = _count_malformed_notes(notes)
    by_date, undated = group_entries(notes)
    populated_dates = sorted(
        (d for d, entries in by_date.items() if _has_populated_notes(entries)),
        reverse=True,
    )
    has_populated_undated = _has_populated_notes(undated)

    if args.list:
        print("Draws with physician notes:")
        for d in populated_dates:
            print(f"  {d}")
        if has_populated_undated:
            print("  undated")
        if not populated_dates and not has_populated_undated:
            print("  (none yet)")
        if malformed:
            print(f"✗ Detected {malformed} malformed note record(s).", file=sys.stderr)
            return 1
        return 0

    if not populated_dates and not has_populated_undated:
        if malformed:
            print(f"✗ Detected {malformed} malformed note record(s) in /notes.", file=sys.stderr)
            return 1
        if args.date is not None:
            raise DateNotFoundError(f"No populated physician notes available for {args.date}.")
        msg = "No physician notes available yet (draws are reviewed after results finalize)."
        if allow_unavailable:
            print(f"• {msg}")
            return 0
        print(f"✗ {msg}", file=sys.stderr)
        return 1

    # Always enforce an explicit --date even when only undated notes exist.
    # If malformed note records exist and the requested date has no populated notes,
    # report the malformed records (exit 1) instead of letting export_all treat it as pending.
    if args.date is not None:
        try:
            targets = resolve_targets(populated_dates, args)
        except DateNotFoundError:
            if malformed:
                print(f"✗ Detected {malformed} malformed note record(s) in /notes.", file=sys.stderr)
                return 1
            raise
        include_undated = False
    elif populated_dates:
        targets = resolve_targets(populated_dates, args)
        include_undated = has_populated_undated and bool(args.all)
    else:
        targets = []
        include_undated = has_populated_undated

    out_dir = ensure_output_dir(Path(args.out_dir))
    files_written = 0

    for draw_date in targets:
        markdown, n = build_markdown(by_date[draw_date], draw_date)
        if n == 0:
            continue
        out_path = out_dir / f"doctor_notes_{draw_date}.md"
        atomic_write_text(out_path, markdown, out_dir)
        files_written += 1
        print(f"✓ {out_path} ({n} category notes)")

    if include_undated:
        markdown, n = build_markdown(undated, "undated")
        if n > 0:
            out_path = out_dir / "doctor_notes_undated.md"
            atomic_write_text(out_path, markdown, out_dir)
            files_written += 1
            print(f"✓ {out_path} ({n} undated category notes)")

    if malformed:
        print(f"✗ Detected {malformed} malformed note record(s) in /notes.", file=sys.stderr)
        return 1

    if files_written == 0:
        if allow_unavailable:
            print("• No populated physician notes found for the selected draw(s).")
            return 0
        print("✗ No populated physician notes found for the selected draw(s).", file=sys.stderr)
        return 1
    return 0


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    notes = extract_notes(fh.api("/notes"))
    if notes is None:
        print("✗ Unexpected /notes response structure.", file=sys.stderr)
        return 1
    return export_notes_data(notes, args)


def main() -> int:
    args = build_parser("Export Function Health physician notes to Markdown.").parse_args()
    try:
        with FunctionSession(
            args.profile,
            force_login=args.login,
            use_chrome=not args.chromium,
        ) as fh:
            return run(fh, args)
    except (DateNotFoundError, Exception) as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
