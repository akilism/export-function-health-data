"""Offline unit & full-script JS->Python interoperability tests for browser_export.js + import_bundle.py."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import import_bundle

REPO_ROOT = Path(__file__).resolve().parent.parent

PDF_0 = b"%PDF-1.7\nFIRST-DOCUMENT\n%%EOF\n"
PDF_1 = b"%PDF-1.7\nSECOND-DISTINCT-BYTES\n%%EOF\n"
PDF_2 = b"%PDF-1.7\nUNDATED-DOCUMENT\n%%EOF\n"


def _write_test_bundle(
    bundle_path: Path,
    *,
    bio_payload: dict | None = None,
    notes_payload: list | None = None,
    rep_payload: list | None = None,
    pdf_map: dict[int, bytes] | None = None,
    download_overrides: dict[int, dict] | None = None,
    meta_overrides: dict | None = None,
) -> None:
    bio = bio_payload or {
        "data": {
            "biomarkerResultsRecord": [
                {
                    "biomarker": {"name": "Marker X"},
                    "units": "mg/dL",
                    "rangeString": "< 100",
                    "currentResult": {"id": "o1", "dateOfService": "2026-05-01", "displayResult": "85"},
                }
            ]
        }
    }
    notes = notes_payload if notes_payload is not None else [
        {
            "visits": [{"visit_date": "2026-05-01"}],
            "notes": [{"category": {"categoryName": "Summary"}, "note": "Synthetic test note."}],
        }
    ]
    reps = rep_payload if rep_payload is not None else [
        {
            "id": "r1",
            "date": "2026-05-01",
            "urls": [
                {"display_name": "Lab Results of Record", "doc_status": "final", "url": "s3/shared.pdf"},
                {"display_name": "Lab Order Request", "doc_status": "final", "url": "s3/shared.pdf"},
            ],
        },
        {
            "id": "r2",
            "date": None,
            "urls": [{"display_name": "Lab Results of Record", "doc_status": "final", "url": "", "location": "s3/u1.pdf"}],
        },
    ]
    pdfs = pdf_map if pdf_map is not None else {0: PDF_0, 1: PDF_1, 2: PDF_2}
    overrides = download_overrides or {}

    downloads = []
    ok_count = 0
    fail_count = 0
    idx = 0
    for rec_idx, rec in enumerate(reps):
        for doc_idx, doc in enumerate(rec.get("urls") or []):
            if not isinstance(doc, dict):
                continue
            loc = (doc.get("url") if isinstance(doc.get("url"), str) else "") or (
                doc.get("location") if isinstance(doc.get("location"), str) else ""
            )
            ov = overrides.get(idx, {})
            is_ok = ov.get("ok", True)
            if is_ok:
                ok_count += 1
                data = pdfs[idx]
                entry = {
                    "index": ov.get("index", idx),
                    "recIdx": ov.get("recIdx", rec_idx),
                    "docIdx": ov.get("docIdx", doc_idx),
                    "location": ov.get("location", loc),
                    "bundlePath": ov.get("bundlePath", f"pdfs/doc_{idx:04d}.bin"),
                    "httpStatus": ov.get("httpStatus", 200),
                    "contentType": ov.get("contentType", "application/pdf"),
                    "bytes": ov.get("bytes", len(data)),
                    "ok": True,
                }
            else:
                fail_count += 1
                entry = {
                    "index": ov.get("index", idx),
                    "recIdx": ov.get("recIdx", rec_idx),
                    "docIdx": ov.get("docIdx", doc_idx),
                    "location": ov.get("location", loc),
                    "ok": False,
                    "error": ov.get("error", "/result -> HTTP 500"),
                }
            downloads.append(entry)
            idx += 1

    meta = {
        "format": import_bundle.BUNDLE_FORMAT,
        "maxZipEntries": import_bundle.MAX_ZIP_ENTRIES,
        "maxTotalBytes": import_bundle.MAX_TOTAL_BYTES,
        "expectedDocuments": len(downloads),
        "downloadedDocuments": ok_count,
        "failedDocuments": fail_count,
        "downloads": downloads,
    }
    if meta_overrides:
        meta.update(meta_overrides)

    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("raw/results-report.json", json.dumps(bio))
        zf.writestr("raw/notes.json", json.dumps(notes))
        zf.writestr("raw/results.json", json.dumps(reps))
        written_paths: set[str] = set()
        for item in downloads:
            if item["ok"]:
                bp = f"pdfs/doc_{item['index']:04d}.bin" if isinstance(item["index"], int) else ""
                if bp and bp not in written_paths and item["index"] in pdfs:
                    zf.writestr(bp, pdfs[item["index"]])
                    written_paths.add(bp)
        zf.writestr("bundle_meta.json", json.dumps(meta))


def _is_missing_browser_error(exc: Exception) -> bool:
    """True only for explicit missing-browser-binary errors, not runtime/shared-lib failures."""
    msg = str(exc).lower()
    return (
        "executable doesn't exist" in msg
        or "chromium distribution 'chrome' is not found" in msg
        or "cannot find chrome" in msg
    )


def _launch_headless_browser(pw):
    last_missing_err = None
    for kwargs in (
        {"channel": "chrome", "headless": True, "chromium_sandbox": True},
        {"headless": True, "chromium_sandbox": True},
    ):
        try:
            return pw.chromium.launch(**kwargs)
        except Exception as e:
            if _is_missing_browser_error(e):
                last_missing_err = e
                continue
            raise
    return last_missing_err


class BrowserBundleTests(unittest.TestCase):
    def test_importer_runs_completely_without_playwright(self):
        code = (
            "import sys; sys.modules['playwright'] = None; "
            "import import_bundle; import_bundle.build_parser().parse_args(['x.zip', '--list'])"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_duplicate_locations_preserve_distinct_bytes_and_failed_status(self):
        with TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "distinct.zip"
            out_dir = Path(tmp) / "out"
            _write_test_bundle(bundle)

            rc = import_bundle.main([str(bundle), "--out-dir", str(out_dir), "--save-raw"])
            self.assertEqual(rc, 0)
            self.assertEqual((out_dir / "2026-05-01_Lab_Results_of_Record.pdf").read_bytes(), PDF_0)
            self.assertEqual((out_dir / "2026-05-01_Lab_Order_Request.pdf").read_bytes(), PDF_1)
            self.assertEqual((out_dir / "undated_Lab_Results_of_Record.pdf").read_bytes(), PDF_2)
            self.assertTrue((out_dir / "raw" / "results-report.json").exists())
            if hasattr(os, "getuid"):
                self.assertEqual(stat.S_IMODE((out_dir / "raw" / "results-report.json").stat().st_mode), 0o600)

            bundle_fail = Path(tmp) / "one_failed.zip"
            out_fail = Path(tmp) / "out_fail"
            _write_test_bundle(bundle_fail, download_overrides={1: {"ok": False, "error": "HTTP 500"}})
            rc_fail = import_bundle.main([str(bundle_fail), "--out-dir", str(out_fail), "--save-raw"])
            self.assertEqual(rc_fail, 1)
            self.assertTrue((out_fail / "2026-05-01_Lab_Results_of_Record.pdf").exists())
            self.assertFalse((out_fail / "2026-05-01_Lab_Order_Request.pdf").exists())
            self.assertFalse((out_fail / "raw").exists())

    def test_manifest_tampering_swapped_or_duplicate_bundle_paths_rejected(self):
        equal_a = b"%PDF-1.7\nAAAA\n%%EOF\n"
        equal_b = b"%PDF-1.7\nBBBB\n%%EOF\n"
        with TemporaryDirectory() as tmp:
            # 1. Duplicate bundlePath pointing both docs to PDF 0 -> rejected!
            dup_bp = Path(tmp) / "dup_bp.zip"
            _write_test_bundle(
                dup_bp,
                pdf_map={0: equal_a, 1: equal_b, 2: equal_a},
                download_overrides={1: {"bundlePath": "pdfs/doc_0000.bin"}},
            )
            with self.assertRaisesRegex(ValueError, "non-canonical bundlePath"):
                import_bundle.BundleSession(dup_bp)

            # 2. Swapped bundlePaths between doc 0 and doc 1 -> rejected!
            swapped = Path(tmp) / "swapped.zip"
            _write_test_bundle(
                swapped,
                pdf_map={0: equal_a, 1: equal_b, 2: equal_a},
                download_overrides={
                    0: {"bundlePath": "pdfs/doc_0001.bin"},
                    1: {"bundlePath": "pdfs/doc_0000.bin"},
                },
            )
            with self.assertRaisesRegex(ValueError, "non-canonical bundlePath"):
                import_bundle.BundleSession(swapped)

            # 3. HTTP 206 marked ok: true -> rejected at validation time!
            partial = Path(tmp) / "partial.zip"
            _write_test_bundle(partial, download_overrides={0: {"ok": True, "httpStatus": 206}})
            with self.assertRaisesRegex(ValueError, "invalid httpStatus"):
                import_bundle.BundleSession(partial)

            # 4. Boolean index / recIdx -> rejected (type(v) is int)!
            bool_idx = Path(tmp) / "bool_idx.zip"
            _write_test_bundle(bool_idx, download_overrides={1: {"index": True}})
            with self.assertRaisesRegex(ValueError, "non-integer"):
                import_bundle.BundleSession(bool_idx)

            # 5. Inconsistent declared limits (exceeding ceiling OR smaller than actual archive) -> rejected!
            bad_limits = Path(tmp) / "bad_limits.zip"
            _write_test_bundle(bad_limits, meta_overrides={"maxZipEntries": 99999})
            with self.assertRaisesRegex(ValueError, "Invalid maxZipEntries"):
                import_bundle.BundleSession(bad_limits)

            tiny_entries = Path(tmp) / "tiny_entries.zip"
            _write_test_bundle(tiny_entries, meta_overrides={"maxZipEntries": 1})
            with self.assertRaisesRegex(ValueError, "exceeding declared maxZipEntries"):
                import_bundle.BundleSession(tiny_entries)

            tiny_bytes = Path(tmp) / "tiny_bytes.zip"
            _write_test_bundle(tiny_bytes, meta_overrides={"maxTotalBytes": 1})
            with self.assertRaisesRegex(ValueError, "exceeds maxTotalBytes"):
                import_bundle.BundleSession(tiny_bytes)

            # 6. Boolean / mismatched malformedDocuments -> rejected!
            bool_mal = Path(tmp) / "bool_mal.zip"
            _write_test_bundle(bool_mal, meta_overrides={"malformedDocuments": True})
            with self.assertRaisesRegex(ValueError, "Invalid malformedDocuments"):
                import_bundle.BundleSession(bool_mal)

            wrong_mal = Path(tmp) / "wrong_mal.zip"
            _write_test_bundle(wrong_mal, meta_overrides={"malformedDocuments": 3})
            with self.assertRaisesRegex(ValueError, "malformedDocuments mismatch"):
                import_bundle.BundleSession(wrong_mal)

            # 7. 997-document manifest (even with failed downloads) exceeds MAX_DOCUMENTS (996) -> rejected!
            over_docs = Path(tmp) / "over_docs.zip"
            n_docs = import_bundle.MAX_DOCUMENTS + 1
            reps_many = [
                {
                    "id": "r_many",
                    "date": "2026-05-01",
                    "urls": [{"display_name": f"D{i}", "doc_status": "final", "url": ""} for i in range(n_docs)],
                }
            ]
            dls_many = [
                {"index": i, "recIdx": 0, "docIdx": i, "location": "", "ok": False, "error": "missing_location"}
                for i in range(n_docs)
            ]
            with zipfile.ZipFile(over_docs, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("raw/results-report.json", '{"data":{"biomarkerResultsRecord":[]}}')
                zf.writestr("raw/notes.json", "[]")
                zf.writestr("raw/results.json", json.dumps(reps_many))
                zf.writestr(
                    "bundle_meta.json",
                    json.dumps(
                        {
                            "format": import_bundle.BUNDLE_FORMAT,
                            "expectedDocuments": n_docs,
                            "downloadedDocuments": 0,
                            "failedDocuments": n_docs,
                            "downloads": dls_many,
                        }
                    ),
                )
            with self.assertRaisesRegex(ValueError, "exceeding maximum allowed"):
                import_bundle.BundleSession(over_docs)

            # 8. --save-raw with --date rejected by CLI
            with self.assertRaises(SystemExit):
                import_bundle.main([str(dup_bp), "--date", "2026-05-01", "--save-raw"])

    def test_zip_safety_limits_and_gitignore_nested_raw(self):
        with TemporaryDirectory() as tmp:
            bad = Path(tmp) / "slip.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("../escape.txt", "x")
            with self.assertRaisesRegex(ValueError, "Unsafe ZIP member path"):
                import_bundle.BundleSession(bad)

            sym = Path(tmp) / "symlink.zip"
            with zipfile.ZipFile(sym, "w") as zf:
                info = zipfile.ZipInfo("raw/link.json")
                info.external_attr = 0o120777 << 16
                zf.writestr(info, "/etc/passwd")
            with self.assertRaisesRegex(ValueError, "Refusing symlink ZIP member"):
                import_bundle.BundleSession(sym)

            comp = Path(tmp) / "compressed.zip"
            with zipfile.ZipFile(comp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("raw/notes.json", "[]")
            with self.assertRaisesRegex(ValueError, "Unsupported ZIP compression method"):
                import_bundle.BundleSession(comp)

            too_many = Path(tmp) / "many.zip"
            with zipfile.ZipFile(too_many, "w", compression=zipfile.ZIP_STORED) as zf:
                for i in range(import_bundle.MAX_ZIP_ENTRIES + 1):
                    zf.writestr(f"f{i}.txt", "a")
            with self.assertRaisesRegex(ValueError, "exceeds maximum entry limit"):
                import_bundle.BundleSession(too_many)

            # UTF-8 BOM in raw JSON members must import cleanly while preserving raw bytes
            bom_zip = Path(tmp) / "bom.zip"
            bio_bom = b"\xef\xbb\xbf" + json.dumps(
                {
                    "data": {
                        "biomarkerResultsRecord": [
                            {
                                "biomarker": {"name": "BOM Marker"},
                                "units": "mg/dL",
                                "currentResult": {"id": "1", "dateOfService": "2026-05-01", "displayResult": "55"},
                            }
                        ]
                    }
                }
            ).encode("utf-8")
            with zipfile.ZipFile(bom_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("raw/results-report.json", bio_bom)
                zf.writestr("raw/notes.json", b"\xef\xbb\xbf[]")
                zf.writestr(
                    "raw/results.json",
                    b"\xef\xbb\xbf" + json.dumps(
                        [{"id": "r1", "date": "2026-05-01", "urls": [{"display_name": "Doc", "doc_status": "final", "url": "d.pdf"}]}]
                    ).encode("utf-8"),
                )
                zf.writestr("pdfs/doc_0000.bin", PDF_0)
                zf.writestr(
                    "bundle_meta.json",
                    b"\xef\xbb\xbf" + json.dumps(
                        {
                            "format": import_bundle.BUNDLE_FORMAT,
                            "expectedDocuments": 1,
                            "downloadedDocuments": 1,
                            "failedDocuments": 0,
                            "downloads": [
                                {
                                    "index": 0,
                                    "recIdx": 0,
                                    "docIdx": 0,
                                    "location": "d.pdf",
                                    "bundlePath": "pdfs/doc_0000.bin",
                                    "httpStatus": 200,
                                    "contentType": "application/pdf",
                                    "bytes": len(PDF_0),
                                    "ok": True,
                                }
                            ],
                        }
                    ).encode("utf-8"),
                )
            bom_out = Path(tmp) / "bom_out"
            rc_bom = import_bundle.main([str(bom_zip), "--out-dir", str(bom_out), "--save-raw"])
            self.assertEqual(rc_bom, 0)
            self.assertTrue((bom_out / "biomarkers_2026-05-01.csv").exists())
            self.assertEqual((bom_out / "raw" / "results-report.json").read_bytes(), bio_bom)

        # Verify .gitignore covers nested custom output dirs like archive/raw/results-report.json
        for rel in (
            "function-health-raw-export.zip",
            "archive/raw/results-report.json",
            "archive/raw/notes.json",
            "archive/raw/results.json",
        ):
            proc = subprocess.run(
                ["git", "check-ignore", "-q", rel],
                cwd=str(REPO_ROOT),
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Expected {rel} to be git-ignored")

    def test_full_browser_export_js_end_to_end_roundtrip(self):
        """Run the ACTUAL complete browser_export.js script against synthetic Fetch responses
        (including compressed CORS headers, location fallback, null url item, duplicate locations,
        and HTTP 206 rejection) and import the resulting ZIP through import_bundle.main()."""
        src = (REPO_ROOT / "browser_export.js").read_text(encoding="utf-8")
        self.assertIn(f"MAX_ZIP_ENTRIES = {import_bundle.MAX_ZIP_ENTRIES}", src)
        self.assertIn("MAX_TOTAL_BYTES = 512 * 1024 * 1024", src)
        self.assertIn("r.status !== 200", src)
        self.assertIn("DOS_DATE = 0x0021", src)

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright not installed in this Python environment")

        bio = {
            "data": {
                "biomarkerResultsRecord": [
                    {
                        "biomarker": {"name": "Marker JS"},
                        "units": "mg/dL",
                        "currentResult": {"id": "1", "dateOfService": "2026-06-01", "displayResult": "42"},
                    }
                ]
            }
        }
        notes = [
            {"visits": [{"visit_date": "2026-06-01"}], "notes": [{"category": {"categoryName": "G"}, "note": "Café ok"}]}
        ]
        reps = [
            {
                "id": "r1",
                "date": "2026-06-01",
                "urls": [
                    None,  # malformed entry must NOT break alignment for subsequent docs
                    {"display_name": "Lab Results of Record", "doc_status": "final", "url": "s3/dup.pdf"},
                    {"display_name": "Lab Order Request", "doc_status": "final", "url": "", "location": "s3/dup.pdf"},
                ],
            },
            {
                "id": "r2",
                "date": "2026-06-02",
                "urls": [
                    {"display_name": "Partial Report", "doc_status": "final", "url": "s3/partial.pdf"},
                ],
            },
        ]
        pdf0 = b"%PDF-1.7\nJS-DOC-0\xff\x00\n%%EOF\n"
        pdf1 = b"%PDF-1.7\nJS-DOC-1\xfe\x01\n%%EOF\n"

        with sync_playwright() as p:
            b = _launch_headless_browser(p)
            if isinstance(b, Exception):
                self.skipTest(f"No Chrome/Chromium browser binary available: {b}")
            try:
                ctx = b.new_context()
                page = ctx.new_page()
                # Route https://my.functionhealth.com locally so exact origin check succeeds offline
                page.route(
                    "https://my.functionhealth.com/**",
                    lambda route: route.fulfill(status=200, content_type="text/html", body="<html></html>"),
                )
                page.goto("https://my.functionhealth.com/biomarkers")
                zip_b64 = page.evaluate(
                    """async ([scriptSrc, bioJson, notesJson, repsJson, pdf0B64, pdf1B64]) => {
                        localStorage.setItem("userData", JSON.stringify({ idToken: "synthetic-session-token" }));
                        const toBytes = (b64) => Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                        let dupCalls = 0;
                        window.fetch = async (url, init) => {
                            if (url.endsWith("/results-report")) {
                                // Simulate CORS hiding Content-Encoding while exposing shorter compressed Content-Length
                                return new Response(bioJson, {
                                    status: 200,
                                    headers: { "content-type": "application/json", "content-length": "40" },
                                });
                            }
                            if (url.endsWith("/notes")) {
                                return new Response(notesJson, { status: 200, headers: { "content-type": "application/json" } });
                            }
                            if (url.endsWith("/results")) {
                                return new Response(repsJson, { status: 200, headers: { "content-type": "application/json" } });
                            }
                            if (url.endsWith("/result")) {
                                const body = JSON.parse(init.body);
                                if (body.location === "s3/dup.pdf") {
                                    dupCalls += 1;
                                    const data = dupCalls === 1 ? toBytes(pdf0B64) : toBytes(pdf1B64);
                                    return new Response(data, { status: 200, headers: { "content-type": "application/pdf" } });
                                }
                                if (body.location === "s3/partial.pdf") {
                                    return new Response(toBytes(pdf0B64), { status: 206, headers: { "content-type": "application/pdf" } });
                                }
                            }
                            return new Response("not found", { status: 404 });
                        };

                        let capturedBlob = null;
                        const origCreate = URL.createObjectURL.bind(URL);
                        URL.createObjectURL = (blob) => {
                            capturedBlob = blob;
                            return origCreate(blob);
                        };
                        const origClick = HTMLAnchorElement.prototype.click;
                        HTMLAnchorElement.prototype.click = () => {};
                        try {
                            await (0, eval)(scriptSrc);
                        } finally {
                            HTMLAnchorElement.prototype.click = origClick;
                            URL.createObjectURL = origCreate;
                            if (typeof window.__cleanupFunctionHealthZip === "function") {
                                window.__cleanupFunctionHealthZip();
                            }
                        }
                        if (!capturedBlob) throw new Error("No ZIP blob captured");
                        const bytes = new Uint8Array(await capturedBlob.arrayBuffer());
                        let bin = "";
                        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
                        return btoa(bin);
                    }""",
                    [
                        src,
                        json.dumps(bio),
                        json.dumps(notes),
                        json.dumps(reps),
                        base64.b64encode(pdf0).decode(),
                        base64.b64encode(pdf1).decode(),
                    ],
                )
            finally:
                b.close()

        raw_zip = base64.b64decode(zip_b64)
        # Ensure synthetic session token never leaked into the generated ZIP
        self.assertNotIn(b"synthetic-session-token", raw_zip)

        with TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "from_full_js.zip"
            bundle.write_bytes(raw_zip)
            with zipfile.ZipFile(bundle, "r") as zf:
                self.assertIsNone(zf.testzip())
                for info in zf.infolist():
                    self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))

            out_dir = Path(tmp) / "out"
            # Expect exit 1 because of the null malformed entry and the HTTP 206 partial doc,
            # while the two valid 2026-06-01 docs MUST both be exported with distinct bytes!
            rc = import_bundle.main([str(bundle), "--out-dir", str(out_dir)])
            self.assertEqual(rc, 1)
            self.assertEqual((out_dir / "2026-06-01_Lab_Results_of_Record.pdf").read_bytes(), pdf0)
            self.assertEqual((out_dir / "2026-06-01_Lab_Order_Request.pdf").read_bytes(), pdf1)
            self.assertFalse((out_dir / "2026-06-02_Partial_Report.pdf").exists())
            self.assertIn("Café ok", (out_dir / "doctor_notes_2026-06-01.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
