"""
Shared Function Health session helper.

Function's web app authenticates API calls with a short-lived JWT (`idToken`)
that the SPA keeps in localStorage under `userData` -- not a cookie. The token
also rotates while the app is open, so every request re-reads it fresh from
localStorage inside the page context.

`FunctionSession` drives Chrome via Playwright (`channel="chrome"` with bundled
Chromium fallback and `chromium_sandbox=True`) using a dedicated owner-only
(`0700` on POSIX) persistent profile so your login sticks between runs:

    with FunctionSession() as fh:
        results = fh.api("/results")          # -> parsed JSON
        report = fh.api("/results-report")

Playwright is imported lazily inside `__enter__` so browser-free callers and
offline tests can import shared helpers without installing Playwright.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fh_io import ensure_profile_dir

APP_ORIGIN = "https://my.functionhealth.com"
_APP_PARSED = urlparse(APP_ORIGIN)
BIOMARKERS_URL = f"{APP_ORIGIN}/biomarkers"
LOGIN_URL = f"{APP_ORIGIN}/login"
API_BASE = "https://member-app-mid.functionhealth.com/api/v1"
API_HOST = urlparse(API_BASE).netloc
ALLOWED_API_PATHS = frozenset({"/results-report", "/notes", "/results", "/result"})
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
# redirect: 'error' prevents forwarding bearer credentials to unexpected origins.
_FETCH_JS = """async ([url, method, timeoutMs]) => {
    let token = null;
    try { token = JSON.parse(localStorage.getItem('userData') || '{}').idToken || null; }
    catch (e) {}
    if (!token) return { status: 401, body: '', tokenUsed: null };
    const r = await fetch(url, {
        method: method || 'GET',
        credentials: 'include',
        redirect: 'error',
        signal: AbortSignal.timeout(timeoutMs || 60000),
        headers: { 'Authorization': 'Bearer ' + token },
    });
    return { status: r.status, body: await r.text(), tokenUsed: token };
}"""

# Fallback JS binary fetch if APIRequestContext cannot reach an endpoint.
# Note: Cross-origin CORS can expose compressed Content-Length while hiding Content-Encoding,
# so we rely on Fetch's complete arrayBuffer() stream rather than comparing decoded length to Content-Length.
_FETCH_BYTES_FALLBACK_JS = """async ([url, body, timeoutMs]) => {
    let token = null;
    try { token = JSON.parse(localStorage.getItem('userData') || '{}').idToken || null; }
    catch (e) {}
    if (!token) return { status: 401, contentType: '', b64: '', tokenUsed: null };
    const r = await fetch(url, {
        method: 'POST',
        credentials: 'include',
        redirect: 'error',
        signal: AbortSignal.timeout(timeoutMs || 120000),
        headers: { 'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const base = {
        status: r.status,
        contentType: r.headers.get('content-type') || '',
        tokenUsed: token,
    };
    if (r.status !== 200) {
        return { ...base, b64: '' };
    }
    const bytes = new Uint8Array(await r.arrayBuffer());
    let binary = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return { ...base, b64: btoa(binary) };
}"""


@dataclass(frozen=True)
class DownloadResult:
    status: int
    content_type: str
    expected_length: int | None
    data: bytes


def _is_app_origin(url: str | None) -> bool:
    """Exact scheme + host (+ port) match against APP_ORIGIN."""
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme == _APP_PARSED.scheme and parsed.netloc == _APP_PARSED.netloc


def _resolve_api_url(path: str) -> str:
    """Restrict authenticated API requests strictly to approved relative routes."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("API path must be a relative route starting with '/'")
    if ".." in path or "\\" in path or "@" in path:
        raise ValueError(f"Rejected unsafe API path: {path}")
    route = path.split("?", 1)[0]
    if route not in ALLOWED_API_PATHS:
        raise ValueError(f"Rejected unapproved API route: {route}")
    url = API_BASE + path
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != API_HOST:
        raise ValueError("Resolved URL escaped configured API origin")
    return url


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


def _expected_decoded_length(headers: dict[str, str]) -> int | None:
    """Return expected decoded byte length only when no Content-Encoding transform applies."""
    encoding = headers.get("content-encoding", "").strip().lower()
    if encoding and encoding != "identity":
        return None
    cl_raw = headers.get("content-length", "").strip()
    return int(cl_raw) if cl_raw.isdigit() else None


class FunctionSession:
    def __init__(
        self,
        profile_dir: Path | str = DEFAULT_PROFILE,
        force_login: bool = False,
        use_chrome: bool = True,
        timeout_ms: int = 120_000,
    ):
        self.profile_dir = Path(profile_dir).expanduser()
        self.force_login = force_login
        self.use_chrome = use_chrome
        self.timeout_ms = timeout_ms
        self._pw = None
        self._ctx = None
        self._page = None
        self._is_headless = True

    # -- context manager -------------------------------------------------- #
    def __enter__(self) -> "FunctionSession":
        try:
            self.profile_dir = ensure_profile_dir(self.profile_dir)
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            if self.force_login:
                self._open(headless=False)
                self._wait_for_login()
            else:
                self._open(headless=True)
                token = self._read_token()
                if not _usable(token):
                    self._login_flow()
                else:
                    left = _seconds_left(token)
                    print(f"✓ Reusing saved session (token hint ~{left // 60} min left).")
            return self
        except Exception:
            self._cleanup()
            raise

    def __exit__(self, *exc) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        ctx, self._ctx = self._ctx, None
        pw, self._pw = self._pw, None
        self._page = None
        try:
            if ctx is not None:
                ctx.close()
        finally:
            if pw is not None:
                pw.stop()

    # -- internals -------------------------------------------------------- #
    def _launch_context(self, headless: bool):
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": headless,
            "chromium_sandbox": True,
        }
        if self.use_chrome:
            try:
                return self._pw.chromium.launch_persistent_context(channel="chrome", **kwargs)
            except Exception as e:
                msg = str(e).lower()
                # Fall back to bundled Chromium only when installed Chrome is missing/unlaunchable
                if not any(k in msg for k in ("executable", "channel", "not found", "chrome")):
                    raise
        return self._pw.chromium.launch_persistent_context(**kwargs)

    def _open(self, headless: bool, url: str = BIOMARKERS_URL) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            finally:
                self._ctx = None
                self._page = None
        self._ctx = self._launch_context(headless=headless)
        self._is_headless = headless
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)

    def _read_token(self) -> str | None:
        """Read idToken ONLY from pages at the exact APP_ORIGIN."""
        if self._ctx is None:
            return None
        for page in list(self._ctx.pages):
            try:
                if page.is_closed() or not _is_app_origin(page.url):
                    continue
                token = page.evaluate(_READ_TOKEN_JS)
                if token:
                    self._page = page
                    return token
            except Exception:
                continue
        return None

    def _wait_for_login(self, timeout_seconds: int = 300, stale_token: str | None = None) -> None:
        current = self._read_token()
        if _usable(current) and (stale_token is None or current != stale_token):
            print("  ✓ Session active.")
            return
        print("  → Log in to Function Health in the browser window that opened.", flush=True)
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            if self._ctx is None or not any(not p.is_closed() for p in self._ctx.pages):
                raise RuntimeError("Browser window was closed before login completed.")
            token = self._read_token()
            if (
                _usable(token)
                and (stale_token is None or token != stale_token)
                and self._page is not None
                and _is_app_origin(self._page.url)
            ):
                try:
                    self._page.wait_for_load_state("domcontentloaded", timeout=10_000)
                except Exception:
                    pass
                print("  ✓ Session captured.", flush=True)
                return
            time.sleep(1.5)
        raise TimeoutError("Timed out waiting for login.")

    def _login_flow(self, stale_token: str | None = None) -> None:
        print("• Need to log in.")
        target_url = LOGIN_URL if stale_token is not None else BIOMARKERS_URL
        if self._is_headless or self._ctx is None:
            self._open(headless=False, url=target_url)
        elif stale_token is not None and self._page is not None:
            self._page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)
        self._wait_for_login(stale_token=stale_token)

    # -- public API ------------------------------------------------------- #
    def api(self, path: str, method: str = "GET", retries: int = 3) -> Any:
        """GET/POST an approved API path (relative to /api/v1) and return parsed JSON."""
        url = _resolve_api_url(path)
        reauth_attempted = False
        transient_attempts = 0
        last_status = 0

        while True:
            if self._page is None or not _is_app_origin(self._page.url):
                raise RuntimeError(f"{path} -> session page is not on {APP_ORIGIN}")
            try:
                res = self._page.evaluate(_FETCH_JS, [url, method, self.timeout_ms])
            except Exception as e:
                transient_attempts += 1
                if transient_attempts < retries:
                    time.sleep(2 ** (transient_attempts - 1))
                    continue
                raise RuntimeError(f"{path} -> network error ({type(e).__name__})") from None

            status = int(res.get("status", 0))
            last_status = status

            if status == 401 and not reauth_attempted:
                reauth_attempted = True
                self._login_flow(stale_token=res.get("tokenUsed"))
                continue

            if status in (429, 500, 502, 503, 504):
                transient_attempts += 1
                if transient_attempts < retries:
                    time.sleep(2 ** (transient_attempts - 1))
                    continue
                raise RuntimeError(f"{path} -> failed after retries (last HTTP {last_status})")

            if status != 200:
                raise RuntimeError(f"{path} -> HTTP {status}")

            try:
                return json.loads(res.get("body", ""))
            except json.JSONDecodeError:
                raise RuntimeError(f"{path} -> invalid JSON response") from None

    def api_download(
        self,
        path: str,
        body: dict[str, Any],
        timeout_ms: int | None = None,
        retries: int = 3,
    ) -> DownloadResult:
        """POST an approved API path and return complete HTTP 200 raw bytes + metadata.

        Enforces the same no-redirect policy (`max_redirects=0`) as JSON fetches and
        explicitly disposes completed Playwright APIResponse buffers.
        """
        url = _resolve_api_url(path)
        req_timeout = timeout_ms or self.timeout_ms
        reauth_attempted = False
        transient_attempts = 0
        last_status = 0

        while True:
            token = self._read_token()
            if not token and not reauth_attempted:
                reauth_attempted = True
                self._login_flow()
                token = self._read_token()
            if not token:
                raise RuntimeError(f"{path} -> missing auth token")

            token_used = token
            used_browser_fallback = False
            try:
                resp = self._ctx.request.post(
                    url,
                    data=json.dumps(body),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Origin": APP_ORIGIN,
                        "Referer": f"{APP_ORIGIN}/",
                    },
                    timeout=req_timeout,
                    max_redirects=0,
                )
                try:
                    status = resp.status
                    headers = {k.lower(): v for k, v in resp.headers.items()}
                    if 300 <= status < 400:
                        raise RuntimeError(f"{path} -> refused HTTP {status} redirect")
                    data = resp.body() if status == 200 else b""
                finally:
                    resp.dispose()
            except RuntimeError:
                raise
            except Exception as e:
                if self._page is not None and _is_app_origin(self._page.url):
                    try:
                        res = self._page.evaluate(_FETCH_BYTES_FALLBACK_JS, [url, body, req_timeout])
                        used_browser_fallback = True
                        status = int(res.get("status", 0))
                        token_used = res.get("tokenUsed") or token
                        headers = {"content-type": res.get("contentType", "")}
                        data = base64.b64decode(res["b64"]) if status == 200 and res.get("b64") else b""
                    except Exception:
                        transient_attempts += 1
                        if transient_attempts < retries:
                            time.sleep(2 ** (transient_attempts - 1))
                            continue
                        raise RuntimeError(f"{path} -> download error ({type(e).__name__})") from None
                else:
                    transient_attempts += 1
                    if transient_attempts < retries:
                        time.sleep(2 ** (transient_attempts - 1))
                        continue
                    raise RuntimeError(f"{path} -> download error ({type(e).__name__})") from None

            last_status = status

            if status == 401 and not reauth_attempted:
                reauth_attempted = True
                self._login_flow(stale_token=token_used)
                continue

            if status in (429, 500, 502, 503, 504):
                transient_attempts += 1
                if transient_attempts < retries:
                    time.sleep(2 ** (transient_attempts - 1))
                    continue
                raise RuntimeError(f"{path} -> download failed after retries (last HTTP {last_status})")

            if status != 200:
                raise RuntimeError(f"{path} -> HTTP {status}")

            expected_len = None if used_browser_fallback else _expected_decoded_length(headers)
            if expected_len is not None and len(data) != expected_len:
                transient_attempts += 1
                if transient_attempts < retries:
                    time.sleep(2 ** (transient_attempts - 1))
                    continue
                raise RuntimeError(
                    f"{path} -> truncated response ({len(data)} of {expected_len} bytes)"
                )

            return DownloadResult(
                status=status,
                content_type=headers.get("content-type", ""),
                expected_length=expected_len,
                data=data,
            )

    def api_bytes(self, path: str, body: dict[str, Any]) -> bytes:
        """Backwards-compatible wrapper returning raw bytes from api_download()."""
        return self.api_download(path, body).data
