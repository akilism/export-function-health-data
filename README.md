# Function Health exporters

Export your [Function Health](https://my.functionhealth.com) data from the command
line — biomarker results, clinician notes, and the raw lab report PDFs.

Requires Python 3.9+.

| Script                | Exports                          | Output               |
|-----------------------|----------------------------------|----------------------|
| `export_biomarkers.py`| Biomarker results by lab draw    | CSV                  |
| `export_notes.py`     | Physician/clinician notes by draw| Markdown             |
| `export_reports.py`   | Lab report PDFs by draw          | PDF (binary)         |
| `export_all.py`       | All of the above, one session    | CSV + Markdown + PDF |

All three share `fh_session.py` (login/session), `fh_cli.py` (the common CLI),
and `fh_io.py` (validation and atomic file writes), so they take the **same set
of flags**:

```
--out-dir DIR   directory to write output files into (default: .)
--date DATE     draw date to export, YYYY-MM-DD (mutually exclusive with --all)
--all           export every draw (mutually exclusive with --date)
--list          list available draws and exit
--profile DIR   Chrome profile dir used to persist your login
--login         force a visible Chrome login window
--chromium      use Playwright's bundled Chromium instead of installed Chrome
```

Output filenames are derived automatically per draw:
`biomarkers_<date>.csv`, `doctor_notes_<date>.md`, and
`<date>_<document name>[_<status>].pdf`. When `--all` is used (or when only
undated records exist), undated records are saved as `biomarkers_undated.csv`,
`doctor_notes_undated.md`, and `undated_<document name>[_<status>].pdf`.
Case-insensitive filename collisions among lab reports are disambiguated with a
short hash so distinct documents never overwrite each other.

## How it works

Function's web app authenticates its API calls with a short-lived JWT (`idToken`)
that the SPA keeps in the browser's **localStorage** under the key `userData` —
*not* in a cookie (the API returns `401` for cookies alone), and the token rotates
while the app is open. So the exporters drive Chrome via
[Playwright](https://playwright.dev/python/) (`channel="chrome"` with bundled
Chromium fallback and Chrome's sandbox enabled) using a **dedicated persistent
profile** (`0700` on POSIX):

1. Open the profile **headlessly** and read the saved `idToken` from localStorage.
2. Decode the JWT's `exp` claim as a local hint. If it appears valid, proceed
   silently (if the API still returns `401`, the script opens a visible login
   window once and waits for a fresh token).
3. If the token is **missing or expired**, open Chrome **visibly**, wait for you
   to log in, then capture the fresh token automatically.
4. Make authenticated API requests only to Function Health's own API endpoints
   (`https://member-app-mid.functionhealth.com/api/v1`) with redirects disabled,
   re-reading the token fresh on each request.

## Setup

```bash
pip install -r requirements.txt
# Needed if Google Chrome is not installed on your system (or if using --chromium):
python -m playwright install chromium
```

On the very first run the profile is empty, so a Chrome window opens on the login
page (requires a graphical display on Linux). Log in and reach your dashboard —
the script continues as soon as it sees a valid session (up to 5 minutes). After
that your login is cached until the token expires.

## Biomarkers → CSV

Columns: `test, result, lab range, ideal`. Older draws include the full panel
(e.g. markers not yet re-tested in the latest draw).

```bash
python export_biomarkers.py                      # most recent draw
python export_biomarkers.py --date 2026-01-03    # a specific draw
python export_biomarkers.py --all --out-dir out  # every draw
python export_biomarkers.py --list               # show available draws
```

- The `ideal` column is blank for markers with no defined optimal range (e.g.
  qualitative urine tests). One-sided ranges render as `< x` / `> x`.
- Distinct observations on the same date (repeats/corrections) are preserved,
  observation-level range metadata is kept coherent when present, and common
  spreadsheet formula prefixes (`=`, `+`, `@`, non-numeric `-`) are prefixed
  with `'` on CSV export.

## Clinician notes → Markdown

Function's clinicians write a note per biomarker category once a draw is reviewed
(preliminary/unreviewed draws have none). One Markdown file per reviewed draw.

```bash
python export_notes.py                      # most recent reviewed draw
python export_notes.py --all --out-dir out  # every draw with notes
python export_notes.py --list               # draws that have notes
```

## Lab reports → PDF

Downloads the report PDFs (e.g. "Lab Results of Record", "Lab Order Request") as
raw binary files, via `POST /api/v1/result`. `--list` also shows each draw's
documents and their status. Preliminary (not yet finalized) reports are tagged
`_preliminary`, and any documents returned with `date: null` are preserved as
`undated_<name>.pdf` when using `--all`. Missing, empty, or malformed PDF
downloads (`%PDF-` header / `%%EOF` trailer checks) return a nonzero exit code.

```bash
python export_reports.py                     # PDFs for the most recent draw
python export_reports.py --all --out-dir out # every draw
python export_reports.py --list              # list draws + documents, no download
```

## Everything at once

`export_all.py` runs all three exporters in a **single browser session** (one
login), using the same flags. In default single-draw mode it aligns all three
exporters to the latest draw date (skipping clinician notes gracefully if that
draw has not been reviewed yet):

```bash
python export_all.py                     # most recent draw -> ./
python export_all.py --all --out-dir out # every draw into out/
python export_all.py --list              # list draws for each exporter
```

## Browser fallback (Google Sign-In / no Playwright)

If your Function Health account uses **Continue with Google** (Google Sign-In
blocks automated Playwright browser sessions), or if you prefer not to install
Playwright, you can export directly from your already-signed-in browser tab and
unpack the bundle offline with Python 3.9+ standard library only:

1. Sign in to `https://my.functionhealth.com` in your normal browser and open
   the DevTools Console (`Ctrl+Shift+J` / `Cmd+Option+J`).
2. **Inspect `browser_export.js` before running it**, then paste it into the
   Console and press Enter. It calls only the 4 official Function Health API
   routes from your active tab with redirects disabled (your session token is
   sent only as `Authorization` to those Function Health endpoints and is never
   written into the ZIP) and initiates download of a single
   `function-health-raw-export.zip` (up to 1,000 ZIP entries / 996 lab PDFs and
   512 MiB uncompressed).
3. Unpack and convert the bundle completely offline (no Playwright needed).
   Unlike the live scripts, `import_bundle.py` defaults to exporting **all
   draws** unless you pass `--date` or `--list`:

```bash
python import_bundle.py ~/Downloads/function-health-raw-export.zip --out-dir out
python import_bundle.py ~/Downloads/function-health-raw-export.zip --out-dir out --save-raw
python import_bundle.py ~/Downloads/function-health-raw-export.zip --date 2026-01-03 --out-dir out
python import_bundle.py ~/Downloads/function-health-raw-export.zip --list
```

- `--save-raw` writes the full-history API JSON files under `<out-dir>/raw/`
  (only on a clean full export; it cannot be combined with `--date`).
- **Privacy note:** `function-health-raw-export.zip` is an **unencrypted,
  sensitive archive** containing your complete raw Function Health API payloads
  (including storage identifiers and metadata) and all downloaded PDFs. Store
  it on encrypted storage, keep it outside any git repository, and delete it
  from `~/Downloads` when no longer needed. `import_bundle.py` returns a
  nonzero exit code if bundle integrity validation fails or if any PDF within
  the selected export scope failed during the browser pass (use `--all` to
  verify every draw; `--list` or a `--date` excluding an unrelated failed draw
  succeeds if the selected scope is valid).

## Tests

Run the offline unit test suite (synthetic data only, no network calls
required; the live `browser_export.js` roundtrip test runs automatically when
Playwright and a Chrome/Chromium binary are available and skips cleanly
otherwise):

```bash
python -m unittest discover -s tests -v
```

## Notes & privacy

- **Dedicated profile:** The scripts use a dedicated Chrome profile
  (`~/.function-health-export/chrome-profile`, `0700` on POSIX), not your
  everyday profile. Delete `~/.function-health-export` manually whenever you
  want to remove the cached browser session from disk.
- **Network scope & local files:** Authenticated requests are restricted to
  `https://my.functionhealth.com` and
  `https://member-app-mid.functionhealth.com/api/v1` (`/results-report`,
  `/notes`, `/results`, `/result`). Exported CSV, Markdown, and PDF files are
  written in plaintext (mode `0600` on POSIX; OS-dependent on Windows) — store
  `--out-dir` on encrypted storage and outside any git repository.

## Files

- `fh_session.py` — shared Chrome/Playwright session + API helper.
- `fh_cli.py` — shared CLI args (`--out-dir/--date/--all/--list/--profile/--login/--chromium`).
- `fh_io.py` — date validation, filename/CSV/HTML sanitization, and atomic file writes.
- `export_biomarkers.py`, `export_notes.py`, `export_reports.py` — the exporters.
- `export_all.py` — runs all three in one session.
- `browser_export.js` + `import_bundle.py` — zero-Playwright browser export + offline ZIP importer (for Google Sign-In accounts).
- `tests/test_exporters.py`, `tests/test_browser_export.py` — offline unit tests.
- `requirements.txt` — Python dependencies (Playwright).
