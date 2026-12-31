"""Offline unit tests for the Function Health exporters (synthetic data only)."""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import stat
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import export_all
import export_biomarkers
import export_notes
import export_reports
from fh_cli import build_parser, resolve_targets
from fh_io import (
    DateNotFoundError,
    atomic_write_bytes,
    csv_safe,
    ensure_output_dir,
    ensure_profile_dir,
    normalize_date,
    parse_cli_date,
    safe_extension,
    safe_filename,
)
from fh_session import (
    APP_ORIGIN,
    DownloadResult,
    FunctionSession,
    _expected_decoded_length,
    _is_app_origin,
    _resolve_api_url,
)

PDF_A = b"%PDF-1.4\nA\n%%EOF\n"
PDF_O = b"%PDF-1.4\nO\n%%EOF\n"
PDF_B = b"%PDF-1.4\nB\n%%EOF\n"
PDF_U = b"%PDF-1.4\nU\n%%EOF\n"
PDF_GOOD = b"%PDF-1.7\nbody\n%%EOF\n"


def _make_args(out_dir: Path, *, all_draws: bool = True, date: str | None = None, list_only: bool = False):
    return argparse.Namespace(
        out_dir=str(out_dir),
        all=all_draws,
        date=date,
        list=list_only,
        profile="/tmp/unused",
        login=False,
        chromium=False,
    )


def _make_jwt(exp_offset: int = 3600, sub: str = "tok") -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": sub, "exp": int(time.time()) + exp_offset}).encode()
    ).decode().rstrip("=")
    return f"{hdr}.{payload}.sig"


class FakeSession:
    def __init__(self, responses: dict[str, object], downloads: dict[str, DownloadResult | Exception]):
        self.responses = responses
        self.downloads = downloads

    def api(self, path: str, method: str = "GET"):
        return self.responses[path]

    def api_download(self, path: str, body: dict) -> DownloadResult:
        outcome = self.downloads[body["location"]]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def api_bytes(self, path: str, body: dict) -> bytes:
        return self.api_download(path, body).data


class ExporterBugfixTests(unittest.TestCase):
    def test_reports_preserve_same_day_draws_case_collisions_and_undated_records(self):
        results = [
            {
                "id": "draw-1",
                "date": "2026-01-10T08:00:00Z",
                "urls": [
                    {"display_name": "Lab Results of Record", "doc_status": "final", "url": "s3/a/r1.pdf"},
                    {"display_name": "Lab Order Request", "doc_status": "final", "url": "s3/a/o1.pdf"},
                ],
            },
            {
                "id": "draw-2",
                "date": "2026-01-10T14:00:00Z",
                "urls": [
                    # Differing only in capitalization must still be disambiguated for case-insensitive FS
                    {"display_name": "lab results of record", "doc_status": "final", "url": "s3/b/r2.pdf"},
                ],
            },
            {
                "id": "draw-undated",
                "date": None,
                "createdAt": "2026-09-01T00:00:00Z",  # must NOT become draw date
                "urls": [
                    {"display_name": "Lab Results of Record", "doc_status": "final", "url": "", "location": "s3/c/r3.pdf"},
                ],
            },
        ]
        downloads = {
            "s3/a/r1.pdf": DownloadResult(200, "application/pdf", len(PDF_A), PDF_A),
            "s3/a/o1.pdf": DownloadResult(200, "application/pdf", len(PDF_O), PDF_O),
            "s3/b/r2.pdf": DownloadResult(200, "application/pdf", len(PDF_B), PDF_B),
            "s3/c/r3.pdf": DownloadResult(200, "application/pdf", len(PDF_U), PDF_U),
        }
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_reports.export_results_data(
                results, FakeSession({}, downloads), _make_args(out_dir, all_draws=True)
            )
            self.assertEqual(rc, 0)
            pdfs = sorted(out_dir.glob("*.pdf"))
            self.assertEqual(len(pdfs), 4)
            self.assertEqual(len({p.name.casefold() for p in pdfs}), 4)
            self.assertTrue((out_dir / "2026-01-10_Lab_Order_Request.pdf").exists())
            self.assertTrue((out_dir / "undated_Lab_Results_of_Record.pdf").exists())
            contents = {p.read_bytes() for p in pdfs}
            self.assertEqual(contents, {PDF_A, PDF_O, PDF_B, PDF_U})
            if hasattr(os, "getuid"):
                self.assertEqual(stat.S_IMODE(pdfs[0].stat().st_mode), 0o600)

    def test_reports_return_nonzero_on_failure_missing_partial_truncated_or_malformed(self):
        results = [
            {
                "id": "draw-1",
                "date": "2026-02-01",
                "urls": [
                    {"display_name": "Good", "doc_status": "final", "url": "good.pdf"},
                    {"display_name": "NoLoc", "doc_status": "final", "url": ""},
                    {"display_name": "Err", "doc_status": "final", "url": "err.pdf"},
                    {"display_name": "Partial", "doc_status": "final", "url": "partial.pdf"},
                    {"display_name": "TruncPdf", "doc_status": "final", "url": "trunc.pdf"},
                    {"display_name": "TruncUpdate", "doc_status": "final", "url": "trunc_update.pdf"},
                    {"display_name": "HtmlSpoof", "doc_status": "final", "url": "page.html"},
                    {"display_name": "BadPdf", "doc_status": "final", "url": "bad.pdf"},
                ],
            }
        ]
        trunc_update = b"%PDF-1.7\nbody\n%%EOF\n1 0 obj\n<< /T"
        downloads = {
            "good.pdf": DownloadResult(200, "application/pdf", len(PDF_GOOD), PDF_GOOD),
            "err.pdf": RuntimeError("/result -> HTTP 500"),
            "partial.pdf": DownloadResult(206, "application/pdf", len(PDF_GOOD), PDF_GOOD),
            "trunc.pdf": DownloadResult(200, "application/pdf", 9, b"%PDF-1.7\n"),
            "trunc_update.pdf": DownloadResult(200, "application/pdf", len(trunc_update), trunc_update),
            "page.html": DownloadResult(200, "text/html", 16, b"<html>err</html>"),
            "bad.pdf": DownloadResult(200, "text/html", 16, b"<html>err</html>"),
        }
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_reports.export_results_data(
                results, FakeSession({}, downloads), _make_args(out_dir, all_draws=True)
            )
            self.assertEqual(rc, 1)
            self.assertEqual(len(list(out_dir.glob("*.pdf"))), 1)

        # Malformed null item in urls must still download valid PDF but return exit code 1
        results_with_null = [
            {
                "id": "draw-2",
                "date": "2026-02-02",
                "urls": [
                    {"display_name": "Valid", "doc_status": "final", "url": "good.pdf"},
                    None,
                ],
            }
        ]
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_reports.export_results_data(
                results_with_null, FakeSession({}, downloads), _make_args(out_dir, all_draws=True)
            )
            self.assertEqual(rc, 1)
            self.assertTrue((out_dir / "2026-02-02_Valid.pdf").exists())

    def test_empty_urls_newer_draw_is_not_silently_skipped_for_older_draw(self):
        bio_payload = {
            "data": {
                "biomarkerResultsRecord": [
                    {
                        "biomarker": {"name": "Marker A"},
                        "units": "mg/dL",
                        "currentResult": {"id": "o1", "dateOfService": "2026-03-01", "displayResult": "90"},
                    }
                ]
            }
        }
        rep_payload = [
            # Whitespace date must fall through to valid dateOfService
            {"id": "may", "date": " ", "dateOfService": "2026-05-01", "urls": []},
            {"id": "mar", "date": "2026-03-01", "urls": [{"display_name": "Doc", "doc_status": "final", "url": "m.pdf"}]},
        ]
        self.assertEqual(export_reports.draws(rep_payload), ["2026-05-01", "2026-03-01"])
        fh = FakeSession(
            {"/results-report": bio_payload, "/notes": [], "/results": rep_payload},
            {"m.pdf": DownloadResult(200, "application/pdf", len(PDF_GOOD), PDF_GOOD)},
        )
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            # Default export must recognize 2026-05-01 as latest draw instead of silently exporting March as exit 0
            rc = export_all.run_all(fh, _make_args(out_dir, all_draws=False, date=None))
            self.assertEqual(rc, 1)
            self.assertFalse((out_dir / "2026-03-01_Doc.pdf").exists())

    def test_explicit_date_against_undated_only_datasets_and_list_validation(self):
        bio_records = [
            {"biomarker": {"name": "Marker"}, "units": "mg/dL", "currentResult": {"id": "1", "displayResult": "10"}}
        ]
        notes = [{"visits": [], "notes": [{"category": {"categoryName": "Gen"}, "note": "Text"}]}]
        reports = [{"date": None, "urls": [{"display_name": "Doc", "doc_status": "final", "url": "u.pdf"}]}]

        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            args = _make_args(out_dir, all_draws=False, date="2026-01-01")
            with self.assertRaises(DateNotFoundError):
                export_biomarkers.export_records(bio_records, args)
            with self.assertRaises(DateNotFoundError):
                export_notes.export_notes_data(notes, args)
            with self.assertRaises(DateNotFoundError):
                export_reports.export_results_data(reports, FakeSession({}, {}), args)

            # Invalid --date with whitespace or --list must fail validation
            bad_list = _make_args(out_dir, all_draws=False, date=" 2026-01-01 ", list_only=True)
            with self.assertRaises(DateNotFoundError):
                export_reports.export_results_data(reports, FakeSession({}, {}), bad_list)

    def test_biomarkers_unit_compatibility_si_case_sensitivity_and_coherent_ranges(self):
        records = [
            {
                "biomarker": {"name": "Marker A"},
                "units": "mg/dL",
                "rangeString": "65-99",
                "optimalRangeMin": 70,
                "optimalRangeMax": 85,
                "currentResult": {"id": "o2", "dateOfService": "2026-03-01", "displayResult": "92"},
                "previousResult": {
                    "id": "o1",
                    "dateOfService": "2026-03-01",
                    "displayResult": "88",
                    "optimalRangeMin": None,
                    "optimalRangeMax": 60,
                },
                "pastResults": [
                    {"id": "o_mmol", "dateOfService": "2025-09-01", "displayResult": "5.0", "units": "mmol/L"},
                    {"id": "o_none", "dateOfService": "2025-09-01", "displayResult": None},
                    {"id": "o_formula", "dateOfService": "2025-09-01", "displayResult": "=CMD|'/C calc'!A0"},
                ],
            },
            {
                # Parent has NO units -> observation with explicit units must NOT inherit parent ranges
                "biomarker": {"name": "Parent No Units"},
                "rangeString": "65-99 mg/dL",
                "optimalRangeMin": 70,
                "optimalRangeMax": 85,
                "currentResult": {"id": "pnu", "dateOfService": "2026-03-01", "displayResult": "5", "units": "mmol/L"},
            },
            {
                # SI prefix case sensitivity: MIU/L != mIU/L
                "biomarker": {"name": "SI Prefix Marker"},
                "units": "mIU/L",
                "rangeString": "0.5-4.5",
                "optimalRangeMin": 1.0,
                "optimalRangeMax": 2.5,
                "currentResult": {"id": "si1", "dateOfService": "2026-03-01", "displayResult": "2", "units": "MIU/L"},
            },
            {
                "biomarker": {"name": "Reused ID Marker"},
                "units": "years",
                "currentResult": {"id": "SHARED_METRIC_ID", "dateOfService": "2026-03-01", "displayResult": "31"},
                "previousResult": {"id": "SHARED_METRIC_ID", "dateOfService": "2025-09-01", "displayResult": "32"},
            },
        ]
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_biomarkers.export_records(records, _make_args(out_dir, all_draws=True))
            self.assertEqual(rc, 0)

            with (out_dir / "biomarkers_2026-03-01.csv").open() as f:
                rows_new = list(csv.DictReader(f))
            ma_new = {r["result"]: r for r in rows_new if r["test"] == "Marker A"}
            self.assertEqual(ma_new["92 mg/dL"]["ideal"], "70 - 85")
            self.assertEqual(ma_new["88 mg/dL"]["ideal"], "< 60")

            pnu = next(r for r in rows_new if r["test"] == "Parent No Units")
            self.assertEqual(pnu["result"], "5 mmol/L")
            self.assertEqual(pnu["lab range"], "")
            self.assertEqual(pnu["ideal"], "")

            si = next(r for r in rows_new if r["test"] == "SI Prefix Marker")
            self.assertEqual(si["result"], "2 MIU/L")
            self.assertEqual(si["lab range"], "")
            self.assertEqual(si["ideal"], "")

            with (out_dir / "biomarkers_2025-09-01.csv").open() as f:
                rows_old = list(csv.DictReader(f))
            mmol_row = next(r for r in rows_old if r["result"] == "5.0 mmol/L")
            self.assertEqual(mmol_row["lab range"], "")
            self.assertEqual(mmol_row["ideal"], "")
            self.assertIn("", {r["result"] for r in rows_old if r["test"] == "Marker A"})
            self.assertTrue(any(r["result"].startswith("'=") for r in rows_old))
            self.assertEqual(
                [r["result"] for r in rows_old if r["test"] == "Reused ID Marker"], ["32 years"]
            )

        # Malformed biomarker record alongside valid record still writes CSV but returns 1
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_mal"
            rc_mal = export_biomarkers.export_records(
                [records[0], None], _make_args(out_dir, all_draws=True)
            )
            self.assertEqual(rc_mal, 1)
            self.assertTrue((out_dir / "biomarkers_2026-03-01.csv").exists())

    def test_export_all_pending_notes_vs_malformed_notes_and_nested_isolation(self):
        bio_ok = {
            "data": {
                "biomarkerResultsRecord": [
                    {
                        "biomarker": {"name": "Marker B"},
                        "units": "mg/dL",
                        "currentResult": {"id": "o1", "dateOfService": "2026-04-01", "displayResult": "75"},
                    }
                ]
            }
        }
        rep_ok = [
            {
                "id": "r1",
                "date": "2026-04-01",
                "urls": [{"display_name": "Lab Results of Record", "doc_status": "final", "url": "rep.pdf"}],
            }
        ]
        # Clean pending shapes -> exit 0
        for notes_variant in (
            [{"visits": [{"visit_date": "2025-01-01"}], "notes": [{"category": {"categoryName": "G"}, "note": "Old"}]}],
            [],
            [{"visits": [{"visit_date": "2026-04-01"}], "notes": [{"category": {"categoryName": "G"}, "note": "   "}]}],
        ):
            fh = FakeSession(
                {"/results-report": bio_ok, "/notes": notes_variant, "/results": rep_ok},
                {"rep.pdf": DownloadResult(200, "application/pdf", len(PDF_GOOD), PDF_GOOD)},
            )
            with TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "out"
                rc = export_all.run_all(fh, _make_args(out_dir, all_draws=False, date=None))
                self.assertEqual(rc, 0)
                self.assertTrue((out_dir / "biomarkers_2026-04-01.csv").exists())
                self.assertTrue((out_dir / "2026-04-01_Lab_Results_of_Record.pdf").exists())

        # Malformed notes alongside an older populated note MUST exit 1 (not be treated as pending!)
        for bad_notes in (
            [{"visits": [{"visit_date": "2026-04-01"}], "notes": {"text": "malformed"}}],
            [
                {"visits": [{"visit_date": "2025-01-01"}], "notes": [{"category": {"categoryName": "G"}, "note": "Old"}]},
                {"visits": [{"visit_date": "2026-04-01"}], "notes": [None]},
            ],
            [{"visits": [{"visit_date": "2026-04-01"}], "notes": [{"category": {"categoryName": "G"}, "note": {"bad": 1}}]}],
        ):
            fh_bad_notes = FakeSession(
                {"/results-report": bio_ok, "/notes": bad_notes, "/results": rep_ok},
                {"rep.pdf": DownloadResult(200, "application/pdf", len(PDF_GOOD), PDF_GOOD)},
            )
            with TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "out"
                rc = export_all.run_all(fh_bad_notes, _make_args(out_dir, all_draws=False, date=None))
                self.assertEqual(rc, 1)
                self.assertTrue((out_dir / "2026-04-01_Lab_Results_of_Record.pdf").exists())

        # Malformed nested biomarkers payload (data is list) must NOT abort notes/reports
        fh_bad_bio = FakeSession(
            {
                "/results-report": {"data": [{}]},
                "/notes": [{"visits": [{"visit_date": "2026-04-01"}], "notes": [{"category": {"categoryName": "G"}, "note": "Reviewed"}]}],
                "/results": rep_ok,
            },
            {"rep.pdf": DownloadResult(200, "application/pdf", len(PDF_GOOD), PDF_GOOD)},
        )
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_all.run_all(fh_bad_bio, _make_args(out_dir, all_draws=False, date=None))
            self.assertEqual(rc, 1)
            self.assertTrue((out_dir / "doctor_notes_2026-04-01.md").exists())
            self.assertTrue((out_dir / "2026-04-01_Lab_Results_of_Record.pdf").exists())

    def test_standalone_notes_picks_latest_populated_draw_and_escapes_html(self):
        notes_payload = [
            {
                "visits": [{"visit_date": "2026-05-01"}],
                "notes": [{"category": {"categoryName": "Pending"}, "note": "   "}],
            },
            {
                "visits": [{"visit_date": "2025-11-12T10:00:00Z"}, {"visit_date": "2025-11-08T09:00:00Z"}, None],
                "notes": [{"category": {"categoryName": "Summary"}, "note": "Check <script>x</script>"}],
            },
        ]
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rc = export_notes.export_notes_data(notes_payload, _make_args(out_dir, all_draws=False, date=None))
            self.assertEqual(rc, 0)
            md = (out_dir / "doctor_notes_2025-11-12.md").read_text()
            self.assertIn("2025-11-12, 2025-11-08", md)
            self.assertIn("&lt;script&gt;x&lt;/script&gt;", md)
            self.assertFalse((out_dir / "doctor_notes_2026-05-01.md").exists())

    def test_parent_directory_permissions_with_dotdot_and_security_controls(self):
        # Pre-existing parent/output permissions must NOT be mutated even with `missing/../existing`
        with TemporaryDirectory() as tmp:
            parent = Path(tmp) / "existing_parent"
            parent.mkdir(mode=0o755)
            os.chmod(parent, 0o755)
            profile = parent / "missing" / ".." / "profile"
            created = ensure_profile_dir(profile)
            out_existing = ensure_output_dir(parent / "missing" / ".." / "existing_parent")
            if hasattr(os, "getuid"):
                self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(created.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(out_existing.stat().st_mode), 0o700)
            out_same = ensure_output_dir(parent / "missing" / "..")
            if hasattr(os, "getuid"):
                self.assertEqual(stat.S_IMODE(out_same.stat().st_mode), 0o755)

        self.assertTrue(_is_app_origin(f"{APP_ORIGIN}/biomarkers"))
        self.assertFalse(_is_app_origin("https://my.functionhealth.com.evil.example/biomarkers"))
        self.assertFalse(_is_app_origin("http://my.functionhealth.com/biomarkers"))

        self.assertEqual(parse_cli_date("2026-01-15"), "2026-01-15")
        self.assertIsNone(parse_cli_date(" 2026-01-15 "))
        self.assertIsNone(parse_cli_date("2026-01-15trailing"))
        self.assertEqual(normalize_date("2026-01-15T12:00:00Z"), "2026-01-15")
        self.assertIsNone(normalize_date("2026-01-15trailing"))

        self.assertEqual(_expected_decoded_length({"content-length": "100"}), 100)
        self.assertIsNone(_expected_decoded_length({"content-length": "100", "content-encoding": "gzip"}))
        self.assertEqual(_expected_decoded_length({"content-length": "100", "content-encoding": "identity"}), 100)

        self.assertEqual(_resolve_api_url("/results"), "https://member-app-mid.functionhealth.com/api/v1/results")
        for bad in ("https://evil.example/steal", "/../evil", "/unapproved"):
            with self.assertRaises(ValueError):
                _resolve_api_url(bad)
        self.assertEqual(safe_filename("../../etc/passwd"), "etc_passwd")
        self.assertEqual(safe_extension("foo/bar.pdf?sig=x.exe"), "pdf")
        self.assertEqual(safe_extension("foo/bar.exe"), "pdf")
        self.assertEqual(csv_safe("-1.5 mg/dL"), "-1.5 mg/dL")
        self.assertEqual(csv_safe("-SUM(A1:A2)"), "'-SUM(A1:A2)")

        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "out"
            outside = Path(tmp) / "outside.txt"
            outside.write_text("orig")
            base.mkdir()
            link = base / "escape.txt"
            os.symlink(outside, link)
            with self.assertRaises(ValueError):
                atomic_write_bytes(link, b"bad", base)

        with self.assertRaises(SystemExit):
            build_parser("test").parse_args(["--all", "--date", "2026-01-01"])
        with self.assertRaises(DateNotFoundError):
            resolve_targets(["2026-01-01"], _make_args(Path("/tmp"), all_draws=False, date="2025-01-01"))

    def test_session_401_after_transient_retries_and_browser_fallback_compressed(self):
        stale = _make_jwt(3600, "old")
        fresh = _make_jwt(3600, "new")
        tokens = [stale]
        disposed = {"count": 0}
        login_calls: list[str | None] = []

        class FakePage:
            url = f"{APP_ORIGIN}/biomarkers"

            def is_closed(self):
                return False

            def evaluate(self, js, arg=None):
                if arg is None:
                    return tokens[0]
                # Browser fallback returning PDF bytes (even if CORS hid Content-Encoding)
                return {
                    "status": 200,
                    "contentType": "application/pdf",
                    "b64": base64.b64encode(PDF_GOOD).decode(),
                    "tokenUsed": tokens[0],
                }

        class FakeResp:
            def __init__(self, status, data, headers):
                self.status = status
                self._data = data
                self.headers = headers

            def body(self):
                return self._data

            def dispose(self):
                disposed["count"] += 1

        class FakeRequest:
            def __init__(self):
                self.calls = 0

            def post(self, url, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return FakeResp(503, b"", {})
                if self.calls == 2:
                    # 401 on the final retry must still get a post-reauth request
                    return FakeResp(401, b"", {})
                return FakeResp(
                    200,
                    PDF_GOOD,
                    {"content-type": "application/pdf", "content-length": "5", "content-encoding": "gzip"},
                )

        class FakeCtx:
            def __init__(self):
                self.pages = [FakePage()]
                self.request = FakeRequest()

            def close(self):
                pass

        sess = FunctionSession("/tmp/unused")
        sess._ctx = FakeCtx()
        sess._page = sess._ctx.pages[0]

        def fake_login_flow(stale_token=None):
            login_calls.append(stale_token)
            tokens[0] = fresh

        sess._login_flow = fake_login_flow
        # retries=2: attempt 1 -> 503 (transient_attempts=1), attempt 2 -> 401 -> reauth -> 200!
        dl = sess.api_download("/result", {"location": "x.pdf"}, retries=2)
        self.assertEqual(dl.status, 200)
        self.assertEqual(dl.data, PDF_GOOD)
        self.assertEqual(login_calls, [stale])
        self.assertEqual(disposed["count"], 3)

        # Browser fallback returns decoded bytes without rejecting CORS-filtered Content-Encoding
        class BrokenRequest:
            def post(self, *a, **kw):
                raise ConnectionError("request context unavailable")

        sess._ctx.request = BrokenRequest()
        dl_fb = sess.api_download("/result", {"location": "x.pdf"}, retries=2)
        self.assertEqual(dl_fb.status, 200)
        self.assertEqual(dl_fb.data, PDF_GOOD)
        self.assertIsNone(dl_fb.expected_length)

        # Verify _cleanup stops Playwright even if ctx.close() raises
        events: list[str] = []

        class BadCtx:
            def close(self):
                events.append("ctx_close")
                raise RuntimeError("close failed")

        class FakePW:
            def stop(self):
                events.append("pw_stop")

        sess._ctx = BadCtx()
        sess._pw = FakePW()
        with self.assertRaises(RuntimeError):
            sess._cleanup()
        self.assertEqual(events, ["ctx_close", "pw_stop"])


if __name__ == "__main__":
    unittest.main()
