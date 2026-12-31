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
import io
import json
import sys
from pathlib import Path
from typing import Any

from fh_cli import build_parser, resolve_targets, validate_cli_date
from fh_io import (
    DateNotFoundError,
    atomic_write_text,
    csv_safe,
    ensure_output_dir,
    first_valid_date,
    normalize_date,
    short_hash,
)
from fh_session import FunctionSession


def _has(v: Any) -> bool:
    return v is not None and v != ""


def _format_bounds(lo: Any, hi: Any) -> str:
    if _has(lo) and _has(hi):
        return f"{lo} - {hi}"
    if _has(hi):
        return f"< {hi}"
    if _has(lo):
        return f"> {lo}"
    return ""


def format_ideal(rec: dict[str, Any]) -> str:
    """Format optimal range from a biomarker or observation dictionary."""
    return _format_bounds(rec.get("optimalRangeMin"), rec.get("optimalRangeMax"))


def _resolve_units_and_ranges(obs: dict[str, Any], parent: dict[str, Any]) -> tuple[str, str, str]:
    """Resolve (units, lab_range, ideal) coherently without mixing incompatible metadata.

    - Requires positively established, case-sensitive unit compatibility (preserving SI
      prefixes such as `mIU/L` vs `MIU/L`) before inheriting parent ranges when an
      observation specifies its own units.
    - If the observation explicitly includes either optimalRangeMin or optimalRangeMax,
      the pair is read solely from the observation so a parent bound is never combined
      with a historical observation bound (e.g. preventing impossible `70 - 60` ranges).
    """
    parent_units = parent.get("units") if _has(parent.get("units")) else parent.get("unit")
    obs_units = obs.get("units") if _has(obs.get("units")) else obs.get("unit")
    if _has(obs_units):
        units_str = str(obs_units).strip()
        # Require positively established, case-sensitive match against parent units
        units_compatible = _has(parent_units) and (units_str == str(parent_units).strip())
    else:
        units_str = "" if not _has(parent_units) else str(parent_units).strip()
        units_compatible = True

    if "rangeString" in obs or "referenceRange" in obs:
        obs_range = obs.get("rangeString") if "rangeString" in obs else obs.get("referenceRange")
        lab_range = "" if not _has(obs_range) else str(obs_range).strip()
    elif units_compatible:
        parent_range = parent.get("rangeString") or parent.get("referenceRange")
        lab_range = "" if not _has(parent_range) else str(parent_range).strip()
    else:
        lab_range = ""

    if "optimalRangeMin" in obs or "optimalRangeMax" in obs:
        ideal = _format_bounds(obs.get("optimalRangeMin"), obs.get("optimalRangeMax"))
    elif units_compatible:
        ideal = format_ideal(parent)
    else:
        ideal = ""

    return units_str, lab_range, ideal


def _obs_dedupe_key(obs: dict[str, Any]) -> str:
    """Deduplicate exact copies across current/previous/past slots while preserving
    distinct same-day observations and distinct observations reusing an ID across draws."""
    canonical = json.dumps(obs, sort_keys=True, ensure_ascii=False, default=str)
    obs_id = obs.get("id") or obs.get("resultId") or obs.get("observationId")
    h = short_hash(canonical, length=16)
    return f"{obs_id}:{h}" if obs_id is not None else h


def all_results(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Every distinct observation for one biomarker across current, previous, and past draws."""
    raw_items: list[dict[str, Any]] = []
    for key in ("currentResult", "previousResult"):
        v = rec.get(key)
        if isinstance(v, dict):
            raw_items.append(v)
    past = rec.get("pastResults")
    if isinstance(past, list):
        raw_items.extend(x for x in past if isinstance(x, dict))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        key = _obs_dedupe_key(item)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _obs_date(obs: dict[str, Any]) -> str | None:
    return first_valid_date(obs.get("dateOfService"), obs.get("collectedAt"), obs.get("date"))


def _inspect_records(
    records: list[Any],
) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, str]], int]:
    """Single-pass extraction into dated row groups, undated rows, and malformed count."""
    by_date: dict[str, list[dict[str, str]]] = {}
    undated: list[dict[str, str]] = []
    malformed = 0

    for r in records:
        if not isinstance(r, dict):
            malformed += 1
            continue
        for key in ("currentResult", "previousResult"):
            v = r.get(key)
            if v is not None and not isinstance(v, dict):
                malformed += 1
        past = r.get("pastResults")
        if past is not None:
            if not isinstance(past, list):
                malformed += 1
            else:
                malformed += sum(1 for item in past if not isinstance(item, dict))

        bio = r.get("biomarker")
        if bio is not None and not isinstance(bio, dict):
            malformed += 1
        name = str(bio.get("name") or "").strip() if isinstance(bio, dict) else ""
        for match in all_results(r):
            display = match.get("displayResult")
            val_str = "" if display is None else str(display).strip()
            units_str, lab_range, ideal = _resolve_units_and_ranges(match, r)
            result = f"{val_str} {units_str}" if (val_str and units_str) else val_str

            row = {
                "test": name,
                "result": result,
                "lab range": lab_range,
                "ideal": ideal,
            }
            d = _obs_date(match)
            if d:
                by_date.setdefault(d, []).append(row)
            else:
                undated.append(row)

    return by_date, undated, malformed


def _index_rows(records: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, str]]]:
    by_date, undated, _ = _inspect_records(records)
    return by_date, undated


def available_dates(records: list[dict[str, Any]]) -> list[str]:
    by_date, _ = _index_rows(records)
    return sorted(by_date.keys(), reverse=True)


def rows_for(records: list[dict[str, Any]], draw_date: str | None) -> list[dict[str, str]]:
    """Build CSV rows for a normalized YYYY-MM-DD draw_date (or None for undated)."""
    by_date, undated = _index_rows(records)
    if draw_date is None:
        return undated
    normalized = normalize_date(draw_date)
    return by_date.get(normalized, []) if normalized else []


def write_csv(path: Path, rows: list[dict[str, str]], base_dir: Path | None = None) -> None:
    fields = ["test", "result", "lab range", "ideal"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({k: csv_safe(row.get(k, "")) for k in fields})
    atomic_write_text(path, buf.getvalue(), base_dir or path.parent)


def extract_records(payload: Any) -> list[dict[str, Any]] | None:
    """Safely validate and extract `biomarkerResultsRecord` from /results-report payload."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    records = data.get("biomarkerResultsRecord")
    return records if isinstance(records, list) else None


def export_records(records: list[dict[str, Any]], args) -> int:
    """Export an already-fetched biomarkerResultsRecord list."""
    validate_cli_date(args)
    by_date, undated_rows, malformed = _inspect_records(records)
    dates = sorted(by_date.keys(), reverse=True)

    if not dates and not undated_rows:
        print("✗ No biomarker results found.", file=sys.stderr)
        return 1

    if args.list:
        print("Available draw dates:")
        for d in dates:
            print(f"  {d}")
        if undated_rows:
            print(f"  undated ({len(undated_rows)} observations)")
        if malformed:
            print(f"✗ Detected {malformed} malformed biomarker record(s).", file=sys.stderr)
            return 1
        return 0

    # Always enforce an explicit --date even if only undated rows exist.
    if args.date is not None:
        targets = resolve_targets(dates, args)
        include_undated = False
    elif dates:
        targets = resolve_targets(dates, args)
        include_undated = bool(undated_rows) and bool(args.all)
    else:
        targets = []
        include_undated = bool(undated_rows)

    out_dir = ensure_output_dir(Path(args.out_dir))

    for date in targets:
        rows = by_date[date]
        out_path = out_dir / f"biomarkers_{date}.csv"
        write_csv(out_path, rows, out_dir)
        print(f"✓ {out_path} ({len(rows)} biomarkers)")

    if include_undated:
        out_path = out_dir / "biomarkers_undated.csv"
        write_csv(out_path, undated_rows, out_dir)
        print(f"✓ {out_path} ({len(undated_rows)} undated biomarkers)")

    if malformed:
        print(f"✗ Detected {malformed} malformed biomarker record(s).", file=sys.stderr)
        return 1
    return 0


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    records = extract_records(fh.api("/results-report"))
    if records is None:
        print("✗ Unexpected /results-report response structure.", file=sys.stderr)
        return 1
    return export_records(records, args)


def main() -> int:
    args = build_parser("Export Function Health biomarker results to CSV.").parse_args()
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
