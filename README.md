# Function Health exporters

Export your [Function Health](https://my.functionhealth.com) data from the command
line — biomarker results, clinician notes, and the raw lab report PDFs.

| Script                | Exports                          | Output               |
|-----------------------|----------------------------------|----------------------|
| `export_biomarkers.py`| Biomarker results by lab draw    | CSV                  |
| `export_notes.py`     | Physician/clinician notes by draw| Markdown             |
| `export_reports.py`   | Lab report PDFs by draw          | PDF (binary)         |
| `export_all.py`       | All of the above, one session    | CSV + Markdown + PDF |

All three share `fh_session.py` (login/session) and `fh_cli.py` (the common CLI),
so they take the **same set of flags**:

```
--out-dir DIR   directory to write output files into (default: .)
--date DATE     draw date to export, YYYY-MM-DD (default: most recent draw)
--all           export every draw
--list          list available draws and exit
--profile DIR   Chrome profile dir used to persist your login
--login         force a visible Chrome login window
```

Output filenames are derived automatically per draw:
`biomarkers_<date>.csv`, `doctor_notes_<date>.md`,
`<date>_<document name>[_<status>].pdf`.

## How it works

Function's web app authenticates its API calls with a short-lived JWT (`idToken`)
that the SPA keeps in the browser's **localStorage** under the key `userData` —
*not* in a cookie (the API returns `401` for cookies alone), and the token rotates
while the app is open. So the exporters drive a real Chrome via
[Playwright](https://playwright.dev/python/) using a **persistent profile**:

1. Open the profile **headlessly** and read the saved `idToken` from localStorage.
2. Decode the JWT's `exp` claim. If it's valid, proceed silently.
3. If the token is **missing or expired**, re-open Chrome **visibly**, wait for you
   to log in, then capture the fresh token automatically.
4. Make API calls from within the page context (so the bearer token and
   cross-origin requests are handled for you), re-reading the token fresh each call.

## Setup

```bash
pip install -r requirements.txt
python -m playwright install chromium   # first time only
```

On the very first run the profile is empty, so a Chrome window opens on the login
page. Log in and reach your dashboard — the script continues as soon as it sees a
valid session (up to 5 minutes). After that your login is cached and subsequent
runs are silent until the token expires.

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

## Clinician notes → Markdown

Function's clinicians write a note per biomarker category once a draw is reviewed
(preliminary/unreviewed draws have none). One Markdown file per draw.

```bash
python export_notes.py                      # most recent reviewed draw
python export_notes.py --all --out-dir out  # every draw with notes
python export_notes.py --list               # draws that have notes
```

## Lab reports → PDF

Downloads the report PDFs (e.g. "Lab Results of Record", "Lab Order Request") as
raw binary files, via `POST /api/v1/result`. `--list` also shows each draw's
documents and their status. Preliminary (not yet finalized) reports are tagged
`_preliminary`.

```bash
python export_reports.py                     # PDFs for the most recent draw
python export_reports.py --all --out-dir out # every draw
python export_reports.py --list              # list draws + documents, no download
```

## Everything at once

`export_all.py` runs all three exporters in a **single browser session** (one
login), using the same flags:

```bash
python export_all.py                     # most recent draw -> ./
python export_all.py --all --out-dir out # every draw into out/
python export_all.py --list              # list draws for each exporter
```

## Notes

- The scripts use a **dedicated** Chrome profile, not your everyday one. Chrome
  locks a profile while it's open, so reusing your main profile would force you to
  quit Chrome on every run. The tradeoff: you log in once inside this profile.
- Nothing is sent anywhere — the token stays local and is only used to call
  Function's own API from your machine.

## Files

- `fh_session.py` — shared Chrome/Playwright session + API helper.
- `fh_cli.py` — shared CLI args (`--out-dir/--date/--all/--list/--profile/--login`).
- `export_biomarkers.py`, `export_notes.py`, `export_reports.py` — the exporters.
- `export_all.py` — runs all three in one session.
- `requirements.txt` — Python dependencies (Playwright).
