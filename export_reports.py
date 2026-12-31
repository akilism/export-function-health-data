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

import sys
from collections import Counter
from pathlib import Path
from typing import Any

from fh_cli import build_parser, resolve_targets, validate_cli_date
from fh_io import (
    DateNotFoundError,
    atomic_write_bytes,
    ensure_output_dir,
    first_valid_date,
    safe_extension,
    safe_filename,
    short_hash,
)
from fh_session import FunctionSession


def slugify(text: str) -> str:
    """Sanitize a label for filename usage (backwards-compatible helper)."""
    return safe_filename(text, default="document")


def _doc_location(doc: dict[str, Any]) -> str:
    """Resolve storage location consistently (empty string falls through to `location`)."""
    url_val = doc.get("url") if isinstance(doc.get("url"), str) else ""
    loc_val = doc.get("location") if isinstance(doc.get("location"), str) else ""
    return url_val or loc_val


def inspect_results(
    results: list[Any],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], int]:
    """Aggregate documents from EVERY result record, registering valid draw dates even
    when `urls` is empty and counting any malformed records or document entries.

    Uses only draw-date fields (`date` / `dateOfService`), never creation timestamps.
    """
    by_date: dict[str, list[dict[str, Any]]] = {}
    undated: list[dict[str, Any]] = []
    malformed = 0

    for rec_idx, r in enumerate(results):
        if not isinstance(r, dict):
            malformed += 1
            continue
        draw_date = first_valid_date(r.get("date"), r.get("dateOfService"))
        if draw_date:
            # Register valid draw dates independently of whether documents are already attached.
            by_date.setdefault(draw_date, [])
        draw_id = str(r.get("id") or r.get("requisitionId") or f"record_{rec_idx}")
        urls = r.get("urls")
        if urls is None:
            continue
        if not isinstance(urls, list):
            malformed += 1
            continue
        for doc_idx, doc in enumerate(urls):
            if not isinstance(doc, dict):
                malformed += 1
                continue
            item = {
                "record_index": rec_idx,
                "doc_index": doc_idx,
                "draw_date": draw_date or "undated",
                "draw_id": draw_id,
                "display_name": doc.get("display_name") or doc.get("name") or "document",
                "doc_status": str(doc.get("doc_status") or doc.get("status") or "").strip(),
                "location": _doc_location(doc),
            }
            if draw_date:
                by_date[draw_date].append(item)
            else:
                undated.append(item)

    return by_date, undated, malformed


def collect_documents(results: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Aggregate documents from EVERY result record, preserving `date: null` records separately."""
    by_date, undated, _ = inspect_results(results)
    return by_date, undated


def draws(results: list[dict[str, Any]]) -> list[str]:
    by_date, _ = collect_documents(results)
    return sorted(by_date.keys(), reverse=True)


def docs_for(results: list[dict[str, Any]], date: str) -> list[dict[str, Any]]:
    """Return every document across all records matching `date`."""
    by_date, undated = collect_documents(results)
    if date == "undated":
        return undated
    return by_date.get(date, [])


def _base_stem_and_ext(item: dict[str, Any]) -> tuple[str, str]:
    name = safe_filename(item["display_name"], default="document", max_len=64)
    status = safe_filename(item["doc_status"], default="", max_len=24) if item["doc_status"] else ""
    suffix = f"_{status}" if status and status.lower() != "final" else ""
    ext = safe_extension(item["location"], default="pdf")
    return f"{item['draw_date']}_{name}{suffix}", ext


def _assign_filenames(queue: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Keep clean `<date>_<name>[_<status>].<ext>` when unique across case-insensitive
    filesystems; disambiguate collisions deterministically with a short hash."""
    base_names: list[str] = []
    for item in queue:
        stem, ext = _base_stem_and_ext(item)
        base_names.append(f"{stem}.{ext}")
    folded_counts = Counter(b.casefold() for b in base_names)

    used_folded: set[str] = set()
    assigned: list[tuple[dict[str, Any], str]] = []
    for item, base_name in zip(queue, base_names):
        stem, ext = _base_stem_and_ext(item)
        if folded_counts[base_name.casefold()] == 1 and base_name.casefold() not in used_folded:
            filename = base_name
        else:
            tag = short_hash(
                f"{item['record_index']}:{item['doc_index']}:{item['draw_id']}:{item['location']}",
                length=8,
            )
            candidate = f"{stem}_{tag}.{ext}"
            if candidate.casefold() not in used_folded:
                filename = candidate
            else:
                counter = 2
                while f"{stem}_{tag}_{counter}.{ext}".casefold() in used_folded:
                    counter += 1
                filename = f"{stem}_{tag}_{counter}.{ext}"
        used_folded.add(filename.casefold())
        assigned.append((item, filename))
    return assigned


def _fetch_document(fh, item: dict[str, Any]) -> tuple[bytes, str]:
    """Fetch document bytes and validate complete HTTP 200 status & length when available."""
    if hasattr(fh, "api_download_doc"):
        dl = fh.api_download_doc(item)
    elif hasattr(fh, "api_download"):
        dl = fh.api_download("/result", {"location": item["location"]})
    else:
        return fh.api_bytes("/result", {"location": item["location"]}), ""

    if dl.status != 200:
        raise RuntimeError(f"/result -> unexpected HTTP {dl.status}")
    if dl.expected_length is not None and len(dl.data) != dl.expected_length:
        raise RuntimeError(f"truncated response ({len(dl.data)} of {dl.expected_length} bytes)")
    return dl.data, dl.content_type


def extract_results(payload: Any) -> list[dict[str, Any]] | None:
    """Safely validate and extract the results list from /results payload."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return payload["data"]
    return None


def _is_valid_pdf_bytes(data: bytes) -> bool:
    """Basic PDF framing check: starts with %PDF- and ends with %%EOF."""
    return data.lstrip().startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")


def export_results_data(results: list[dict[str, Any]], fh, args) -> int:
    """Export an already-fetched /results list using `fh` to download PDFs."""
    validate_cli_date(args)
    if not isinstance(results, list) or not results:
        print("✗ No lab results found.", file=sys.stderr)
        return 1

    by_date, undated, malformed = inspect_results(results)
    dates = sorted(by_date.keys(), reverse=True)

    if args.list:
        for d in dates:
            print(d)
            if not by_date[d]:
                print("    (no documents yet)")
            for item in by_date[d]:
                loc_warn = "" if item["location"] else " [MISSING LOCATION]"
                print(f"    - {item['display_name']} [{item['doc_status']}]{loc_warn}")
        if undated:
            print("undated")
            for item in undated:
                loc_warn = "" if item["location"] else " [MISSING LOCATION]"
                print(f"    - {item['display_name']} [{item['doc_status']}]{loc_warn}")
        if malformed:
            print(f"✗ Detected {malformed} malformed result/document entry(ies).", file=sys.stderr)
            return 1
        return 0

    # Always enforce an explicit --date even when only undated records exist.
    if args.date is not None:
        targets = resolve_targets(dates, args)
        include_undated = False
    elif dates:
        targets = resolve_targets(dates, args)
        include_undated = bool(undated) and bool(args.all)
    else:
        targets = []
        include_undated = bool(undated)

    queue: list[dict[str, Any]] = []
    for d in targets:
        queue.extend(by_date[d])
    if include_undated:
        queue.extend(undated)

    if not queue:
        msg = "No downloadable documents found for the selected draw(s)."
        if malformed:
            msg += f" ({malformed} malformed entry(ies) detected)"
        print(f"✗ {msg}", file=sys.stderr)
        return 1

    out_dir = ensure_output_dir(Path(args.out_dir))
    downloaded = 0
    skipped_missing = 0
    failed = 0

    for item, filename in _assign_filenames(queue):
        location = item["location"]
        if not location:
            skipped_missing += 1
            print(f"  ✗ Missing storage location for {filename}", file=sys.stderr)
            continue

        ext = safe_extension(location, default="pdf")
        out_path = out_dir / filename
        try:
            data, content_type = _fetch_document(fh, item)
            if not data:
                raise RuntimeError("empty document response (0 bytes)")
            ct_lower = content_type.split(";", 1)[0].strip().lower()
            expect_pdf = (ext == "pdf") or (ct_lower == "application/pdf")
            if expect_pdf and not _is_valid_pdf_bytes(data):
                raise RuntimeError(
                    f"invalid or truncated PDF framing (content-type={content_type or 'unknown'})"
                )
            atomic_write_bytes(out_path, data, out_dir)
            downloaded += 1
            print(f"  ✓ {out_path.name} ({len(data):,} bytes)")
        except Exception as e:
            failed += 1
            print(f"  ✗ {out_path.name}: {e}", file=sys.stderr)

    complete = (
        (failed == 0)
        and (skipped_missing == 0)
        and (malformed == 0)
        and (downloaded == len(queue))
    )
    details = []
    if failed:
        details.append(f"{failed} failed")
    if skipped_missing:
        details.append(f"{skipped_missing} missing location")
    if malformed:
        details.append(f"{malformed} malformed entry(ies)")
    suffix = f" ({', '.join(details)})" if details else ""
    print(f"{'✓' if complete else '✗'} Downloaded {downloaded}/{len(queue)} document(s) to {out_dir}{suffix}")
    return 0 if complete else 1


def run(fh, args) -> int:
    """Do the export using an already-open session. Returns an exit code."""
    results = extract_results(fh.api("/results"))
    if results is None:
        print("✗ Unexpected /results response structure.", file=sys.stderr)
        return 1
    return export_results_data(results, fh, args)


def main() -> int:
    args = build_parser("Download Function Health lab report PDFs.").parse_args()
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
