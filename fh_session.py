"""
Shared Function Health session helper.

Function's web app authenticates API calls with a short-lived JWT (`idToken`)
that the SPA keeps in localStorage under `userData` -- not a cookie. The token
also rotates while the app is open, so every request re-reads it fresh from
localStorage inside the page context.

`FunctionSession` drives a real Chrome via Playwright using a persistent profile
so your login sticks between runs. Use it as a context manager:

    with FunctionSession() as fh:
        results = fh.api("/results")          # -> parsed JSON
        report = fh.api("/results-report")

If the saved session is missing or expired it opens Chrome visibly and waits for
you to log in.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

APP_ORIGIN = "https://my.functionhealth.com"
BIOMARKERS_URL = f"{APP_ORIGIN}/biomarkers"
API_BASE = "https://member-app-mid.functionhealth.com/api/v1"
DEFAULT_PROFILE = Path.home() / ".function-health-export" / "chrome-profile"
EXP_BUFFER_SECONDS = 120  # treat a token expiring within this window as stale

# JS run in the page: read the freshest idToken straight from localStorage.
_READ_TOKEN_JS = """() => {
    try {
        const raw = localStorage.getItem('userData');
        if (!raw) return null;
        return JSON.parse(raw).idToken || null;
    } catch (e) { return null; }
}"""

# JS run in the page: authenticated fetch using a freshly-read token.
_FETCH_JS = """async ([url, method]) => {
    let token = null;
    try { token = JSON.parse(localStorage.getItem('userData') || '{}').idToken || null; }
    catch (e) {}
    const r = await fetch(url, {
        method: method || 'GET',
        credentials: 'include',
        headers: { 'Authorization': 'Bearer ' + token },
    });
    return { status: r.status, body: await r.text() };
}"""

# JS run in the page: authenticated POST that returns a binary body as base64.
_FETCH_BYTES_JS = """async ([url, body]) => {
    let token = null;
    try { token = JSON.parse(localStorage.getItem('userData') || '{}').idToken || null; }
    catch (e) {}
    const r = await fetch(url, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!r.ok) return { status: r.status, error: (await r.text()).slice(0, 300) };
    const bytes = new Uint8Array(await r.arrayBuffer());
    let binary = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return { status: 200, contentType: r.headers.get('content-type'), b64: btoa(binary) };
}"""


def _seconds_left(token: str) -> int:
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        exp = payload.get("exp")
        return int(exp - time.time()) if exp else 0
    except Exception:
        return 0


def _usable(token: str | None) -> bool:
    return bool(token) and _seconds_left(token) > EXP_BUFFER_SECONDS


class FunctionSession:
    def __init__(self, profile_dir: Path | str = DEFAULT_PROFILE, force_login: bool = False):
        self.profile_dir = Path(profile_dir).expanduser()
        self.force_login = force_login
        self._pw = None
        self._ctx = None
        self._page = None

    # -- context manager -------------------------------------------------- #
    def __enter__(self) -> "FunctionSession":
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._open(headless=not self.force_login)
        if self.force_login or not _usable(self._page.evaluate(_READ_TOKEN_JS)):
            self._login_flow()
        else:
            left = _seconds_left(self._page.evaluate(_READ_TOKEN_JS))
            print(f"✓ Reusing saved session (valid ~{left // 60} min).")
        return self

    def __exit__(self, *exc) -> None:
        if self._ctx:
            self._ctx.close()
        if self._pw:
            self._pw.stop()

    # -- internals -------------------------------------------------------- #
    def _open(self, headless: bool) -> None:
        if self._ctx:
            self._ctx.close()
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self.profile_dir), headless=headless
        )
        self._page = self._ctx.new_page()
        self._page.goto(BIOMARKERS_URL, wait_until="domcontentloaded")

    def _login_flow(self) -> None:
        if self._ctx and self._page.context.browser is None:
            pass  # (persistent context has no .browser; ignore)
        print("• Need to log in.")
        self._open(headless=False)
        if _usable(self._page.evaluate(_READ_TOKEN_JS)):
            return
        print("  → Log in to Function Health in the Chrome window that opened.")
        deadline = time.time() + 300
        while time.time() < deadline:
            if _usable(self._page.evaluate(_READ_TOKEN_JS)):
                print("  ✓ Session captured.")
                return
            time.sleep(1.5)
        raise TimeoutError("Timed out waiting for login.")

    # -- public API ------------------------------------------------------- #
    def api(self, path: str, method: str = "GET"):
        """GET/POST an API path (relative to /api/v1) and return parsed JSON."""
        url = path if path.startswith("http") else API_BASE + path
        res = self._page.evaluate(_FETCH_JS, [url, method])
        if res["status"] != 200:
            raise RuntimeError(f"{path} -> HTTP {res['status']}: {res['body'][:200]}")
        return json.loads(res["body"])

    def api_bytes(self, path: str, body: dict) -> bytes:
        """POST an API path with a JSON body and return the raw binary response."""
        url = path if path.startswith("http") else API_BASE + path
        res = self._page.evaluate(_FETCH_BYTES_JS, [url, body])
        if res["status"] != 200:
            raise RuntimeError(f"{path} -> HTTP {res['status']}: {res.get('error', '')}")
        return base64.b64decode(res["b64"])
