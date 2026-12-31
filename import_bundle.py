#!/usr/bin/env python3
"""
Offline importer for `function-health-raw-export.zip` produced by `browser_export.js`.

Unpacks biomarkers (CSV), clinician notes (Markdown), and verified lab report PDFs
completely offline — no Playwright and no network access required.

Usage
-----
    python import_bundle.py ~/Downloads/function-health-raw-export.zip --out-dir out
    python import_bundle.py ~/Downloads/function-health-raw-export.zip --out-dir out --save-raw
    python import_bundle.py ~/Downloads/function-health-raw-export.zip --date 2026-01-03 --out-dir out
    python import_bundle.py ~/Downloads/function-health-raw-export.zip --list
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import export_all
import export_reports
from fh_io import atomic_write_bytes, ensure_output_dir
from fh_session import DownloadResult

BUNDLE_FORMAT = "function-health-raw-bundle-v1"
MAX_ZIP_ENTRIES = 1_000
RESERVED_ENTRIES = 4  # 3 raw JSON files + bundle_meta.json
MAX_DOCUMENTS = MAX_ZIP_ENTRIES - RESERVED_ENTRIES
MAX_TOTAL_BYTES = 512 * 1024 * 1024  # 512 MiB (matches browser_export.js)
REQUIRED_RAW_MEMBERS = {
    "/results-report": "raw/results-report.json",
    "/notes": "raw/notes.json",
    "/results": "raw/results.json",
}


def _is_exact_int(value: Any) -> bool:
    """True only for plain ints (rejects bool, which subclasses int in Python)."""
    return type(value) is int


def _validate_zip_member(info: zipfile.ZipInfo, seen_names: set[str]) -> None:
    name = info.filename
    if not name or name.startswith("/") or "\\" in name or ".." in Path(name).parts:
        raise ValueError(f"Unsafe ZIP member path: {name}")
    if name in seen_names:
        raise ValueError(f"Duplicate ZIP member name: {name}")
    # Reject Unix symlink entries in ZIP external_attr
    if (info.external_attr >> 16) & 0o170000 == 0o120000:
        raise ValueError(f"Refusing symlink ZIP member: {name}")
    # browser_export.js produces uncompressed STORE (0) archives; reject compressed bombs
    if info.compress_type != zipfile.ZIP_STORED:
        raise ValueError(f"Unsupported ZIP compression method for {name} (expected uncompressed STORE)")
    seen_names.add(name)


def _read_bounded_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    """Read a ZIP member incrementally with an explicit hard byte cap."""
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > max_bytes:
                raise ValueError(f"ZIP member {info.filename} exceeded safety byte limit.")
            chunks.append(chunk)
    return b"".join(chunks)


def _expected_documents_in_order(results_list: list[Any]) -> list[tuple[int, int, str]]:
    """Enumerate valid document occurrences in exact original traversal order,
    matching browser_export.js and export_reports.inspect_results()."""
    ordered: list[tuple[int, int, str]] = []
    for rec_idx, rec in enumerate(results_list):
        if not isinstance(rec, dict):
            continue
        urls = rec.get("urls")
        if not isinstance(urls, list):
            continue
        for doc_idx, doc in enumerate(urls):
            if not isinstance(doc, dict):
                continue
            ordered.append((rec_idx, doc_idx, export_reports._doc_location(doc)))
    return ordered


class BundleSession:
    """Offline session backed by a validated browser_export.js ZIP bundle.

    Validates canonical index -> bundlePath -> (recIdx, docIdx) correspondence
    against `raw/results.json`, and reads individual PDF members on demand so
    `--list` and `--date` do not load unrelated PDFs into memory.
    """

    def __init__(self, bundle_path: Path):
        self.bundle_path = Path(bundle_path).expanduser()
        if not self.bundle_path.is_file():
            raise FileNotFoundError(f"Bundle not found: {self.bundle_path}")

        self._zf: zipfile.ZipFile | None = None
        self._infos: dict[str, zipfile.ZipInfo] = {}
        self.raw_bytes: dict[str, bytes] = {}
        self.bundle_meta: dict[str, Any] = {}
        self._downloads_by_key: dict[tuple[int, int], dict[str, Any]] = {}
        self._bytes_read = 0

        zf = zipfile.ZipFile(self.bundle_path, "r")
        try:
            self._zf = zf
            self._load_and_validate()
        except Exception:
            self.close()
            raise

    def __enter__(self) -> "BundleSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        zf, self._zf = self._zf, None
        if zf is not None:
            zf.close()

    def _read_member(self, name: str) -> bytes:
        if self._zf is None:
            raise RuntimeError("BundleSession is closed.")
        info = self._infos.get(name)
        if info is None:
            raise ValueError(f"Bundle missing referenced member: {name}")
        remaining = MAX_TOTAL_BYTES - self._bytes_read
        data = _read_bounded_member(self._zf, info, remaining)
        self._bytes_read += len(data)
        return data

    def _load_and_validate(self) -> None:
        assert self._zf is not None
        infos = self._zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"Bundle exceeds maximum entry limit ({MAX_ZIP_ENTRIES}).")

        seen_names: set[str] = set()
        declared_total = 0
        for info in infos:
            _validate_zip_member(info, seen_names)
            declared_total += info.file_size
            if declared_total > MAX_TOTAL_BYTES:
                raise ValueError(f"Bundle exceeds maximum uncompressed size limit ({MAX_TOTAL_BYTES} bytes).")
            self._infos[info.filename] = info

        for endpoint, member in REQUIRED_RAW_MEMBERS.items():
            if member not in self._infos:
                raise ValueError(f"Bundle missing required member: {member}")
            self.raw_bytes[endpoint] = self._read_member(member)

        if "bundle_meta.json" not in self._infos:
            raise ValueError("Bundle missing required member: bundle_meta.json")
        meta = json.loads(self._read_member("bundle_meta.json").decode("utf-8-sig"))
        if not isinstance(meta, dict):
            raise ValueError("Invalid bundle_meta.json (expected object).")
        if meta.get("format") != BUNDLE_FORMAT:
            raise ValueError(f"Unsupported bundle format: {meta.get('format')!r}")

        effective_max_entries = MAX_ZIP_ENTRIES
        if "maxZipEntries" in meta:
            mze = meta["maxZipEntries"]
            if not _is_exact_int(mze) or mze <= 0 or mze > MAX_ZIP_ENTRIES:
                raise ValueError(f"Invalid maxZipEntries in bundle_meta.json: {mze!r}")
            effective_max_entries = mze
        if len(infos) > effective_max_entries:
            raise ValueError(
                f"Bundle has {len(infos)} entries, exceeding declared maxZipEntries ({effective_max_entries})."
            )

        effective_max_bytes = MAX_TOTAL_BYTES
        if "maxTotalBytes" in meta:
            mtb = meta["maxTotalBytes"]
            if not _is_exact_int(mtb) or mtb <= 0 or mtb > MAX_TOTAL_BYTES:
                raise ValueError(f"Invalid maxTotalBytes in bundle_meta.json: {mtb!r}")
            effective_max_bytes = mtb
        if declared_total > effective_max_bytes:
            raise ValueError(
                f"Bundle declared total ({declared_total} bytes) exceeds maxTotalBytes ({effective_max_bytes})."
            )

        downloads = meta.get("downloads")
        if not isinstance(downloads, list):
            raise ValueError("Invalid bundle_meta.json (missing downloads list).")

        expected_docs = meta.get("expectedDocuments")
        downloaded_docs = meta.get("downloadedDocuments")
        failed_docs = meta.get("failedDocuments")
        if not all(_is_exact_int(v) and v >= 0 for v in (expected_docs, downloaded_docs, failed_docs)):
            raise ValueError("Invalid bundle_meta.json document counts.")
        max_allowed_docs = min(MAX_DOCUMENTS, max(0, effective_max_entries - RESERVED_ENTRIES))
        if expected_docs > max_allowed_docs:
            raise ValueError(
                f"Bundle declares {expected_docs} documents, exceeding maximum allowed ({max_allowed_docs})."
            )
        if expected_docs != len(downloads) or downloaded_docs + failed_docs != expected_docs:
            raise ValueError("Inconsistent document counts in bundle_meta.json.")

        # Reconcile bundle_meta.json against raw/results.json in exact traversal order
        results_payload = json.loads(self.raw_bytes["/results"].decode("utf-8-sig"))
        results_list = export_reports.extract_results(results_payload)
        if results_list is None:
            raise ValueError("Invalid raw/results.json structure in bundle.")
        _, _, actual_malformed = export_reports.inspect_results(results_list)
        if "malformedDocuments" in meta:
            mal_declared = meta["malformedDocuments"]
            if not _is_exact_int(mal_declared) or mal_declared < 0:
                raise ValueError(f"Invalid malformedDocuments in bundle_meta.json: {mal_declared!r}")
            if mal_declared != actual_malformed:
                raise ValueError(
                    f"malformedDocuments mismatch in bundle_meta.json (declared {mal_declared}, actual {actual_malformed})."
                )
        expected_ordered = _expected_documents_in_order(results_list)
        if len(downloads) != len(expected_ordered):
            raise ValueError("bundle_meta.json downloads do not match document count in raw/results.json.")

        ok_counted = 0
        fail_counted = 0
        used_bundle_paths: set[str] = set()

        for expected_idx, (item, (exp_rec, exp_doc, exp_loc)) in enumerate(zip(downloads, expected_ordered)):
            if not isinstance(item, dict):
                raise ValueError(f"Invalid download entry at index {expected_idx}.")
            idx = item.get("index")
            rec_idx = item.get("recIdx")
            doc_idx = item.get("docIdx")
            if not (_is_exact_int(idx) and _is_exact_int(rec_idx) and _is_exact_int(doc_idx)):
                raise ValueError(f"Download entry {expected_idx} has non-integer index/recIdx/docIdx.")
            if idx != expected_idx or (rec_idx, doc_idx) != (exp_rec, exp_doc):
                raise ValueError(
                    f"Download entry {expected_idx} identity mismatch "
                    f"(got index={idx} key={(rec_idx, doc_idx)}, expected index={expected_idx} key={(exp_rec, exp_doc)})."
                )
            if (item.get("location") or "") != exp_loc:
                raise ValueError(f"Download entry {expected_idx} location does not match raw/results.json.")

            ok_flag = item.get("ok")
            if ok_flag is True:
                ok_counted += 1
                http_status = item.get("httpStatus")
                if not _is_exact_int(http_status) or http_status != 200:
                    raise ValueError(f"Successful download entry {expected_idx} has invalid httpStatus: {http_status!r}")
                expected_bp = f"pdfs/doc_{expected_idx:04d}.bin"
                bp = item.get("bundlePath")
                if bp != expected_bp:
                    raise ValueError(
                        f"Download entry {expected_idx} has non-canonical bundlePath {bp!r} (expected {expected_bp!r})."
                    )
                if bp in used_bundle_paths:
                    raise ValueError(f"Duplicate bundlePath reference: {bp}")
                if bp not in self._infos:
                    raise ValueError(f"Bundle missing referenced PDF member: {bp}")
                used_bundle_paths.add(bp)
                declared_len = item.get("bytes")
                if not _is_exact_int(declared_len) or declared_len <= 0:
                    raise ValueError(f"Invalid declared byte count for document {expected_idx}.")
                if self._infos[bp].file_size != declared_len:
                    raise ValueError(f"ZIP member size mismatch for document {expected_idx}.")
            elif ok_flag is False:
                fail_counted += 1
                if item.get("bundlePath"):
                    raise ValueError(f"Failed download entry {expected_idx} must not reference a bundlePath.")
            else:
                raise ValueError(f"Invalid ok flag for document {expected_idx}.")

            self._downloads_by_key[(rec_idx, doc_idx)] = item

        if ok_counted != downloaded_docs or fail_counted != failed_docs:
            raise ValueError("bundle_meta.json summary counts do not match downloads entries.")

        self.bundle_meta = meta

    def api(self, path: str, method: str = "GET") -> Any:
        if path not in self.raw_bytes:
            raise KeyError(f"Endpoint not present in bundle: {path}")
        return json.loads(self.raw_bytes[path].decode("utf-8-sig"))

    def api_download_doc(self, item: dict[str, Any]) -> DownloadResult:
        """Fetch an exact document occurrence by (record_index, doc_index) on demand."""
        key = (int(item["record_index"]), int(item["doc_index"]))
        meta_item = self._downloads_by_key.get(key)
        if meta_item is None:
            raise RuntimeError(f"document {key} not found in bundle")
        if not meta_item.get("ok"):
            raise RuntimeError(f"browser download failed ({meta_item.get('error', 'unknown error')})")

        status = int(meta_item["httpStatus"])
        expected_len = int(meta_item["bytes"])
        data = self._read_member(meta_item["bundlePath"])
        if len(data) != expected_len:
            raise RuntimeError(f"bundle member byte mismatch ({len(data)} of {expected_len} bytes)")
        return DownloadResult(
            status=status,
            content_type=str(meta_item.get("contentType", "")),
            expected_length=expected_len,
            data=data,
        )


def save_raw_json(sess: BundleSession, out_dir: Path) -> None:
    raw_dir = ensure_output_dir(out_dir / "raw")
    for endpoint, name in (
        ("/results-report", "results-report.json"),
        ("/notes", "notes.json"),
        ("/results", "results.json"),
    ):
        atomic_write_bytes(raw_dir / name, sess.raw_bytes[endpoint], out_dir)
    print(f"✓ Saved full-history raw API JSON to {raw_dir}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Unpack a browser_export.js ZIP bundle completely offline (no Playwright required)."
    )
    ap.add_argument("bundle", help="path to function-health-raw-export.zip")
    ap.add_argument("--out-dir", default=".", help="directory to write output files into")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--date", default=None, help="export only a specific draw date (YYYY-MM-DD)")
    scope.add_argument("--all", action="store_true", help="export every draw (default when --date is omitted)")
    ap.add_argument("--list", action="store_true", help="list available draws in the bundle and exit")
    ap.add_argument(
        "--save-raw",
        action="store_true",
        help="also save full-history raw API JSON under <out-dir>/raw/ (cannot be combined with --date)",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.save_raw and args.date is not None:
        parser.error("--save-raw exports full account history and cannot be combined with --date.")
    if args.date is None:
        args.all = True

    try:
        with BundleSession(Path(args.bundle)) as sess:
            rc = export_all.run_all(sess, args)
            if rc == 0 and args.save_raw and not args.list:
                out_dir = ensure_output_dir(Path(args.out_dir))
                save_raw_json(sess, out_dir)
            return rc
    except Exception as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
