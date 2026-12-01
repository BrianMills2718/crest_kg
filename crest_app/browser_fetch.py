"""Headless-browser fetcher for the CIA Reading Room.

The Reading Room answers a real browser session but redirects plain HTTP
clients (urllib, curl) to its landing page, so the live connector fetches
through Chromium. Every request is a ``fetch()`` run inside a page already on
the cia.gov origin, which reuses the browser's own TLS stack and cookies.

Playwright's sync objects are bound to the thread that created them and the
API serves requests from a thread pool, so all browser work runs on one
dedicated worker thread.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

# A top-level navigation to the search page (not just the landing page) is what
# makes later in-page fetches return real pages instead of blank ones.
PRIME_URL = "https://www.cia.gov/readingroom/advanced-search-view"

_FETCH_JS = """
async (url) => {
  const response = await fetch(url, {credentials: 'include'});
  const bytes = new Uint8Array(await response.arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 32768) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 32768));
  }
  return {
    status: response.status,
    finalUrl: response.url,
    contentType: response.headers.get('content-type') || '',
    body: btoa(binary),
  };
}
"""


class BrowserUnavailable(RuntimeError):
    """The browser could not be started or could not complete a fetch."""


@dataclass(frozen=True)
class Fetched:
    status: int
    body: bytes
    final_url: str
    content_type: str


@runtime_checkable
class Fetcher(Protocol):
    """Fetch one URL; the seam the connector tests replace with a fake."""

    def fetch(self, url: str) -> Fetched: ...

    def reset(self) -> None: ...


class BrowserFetcher:
    """Fetch URLs through one lazily started headless Chromium page."""

    def __init__(self, *, timeout_seconds: float = 60.0) -> None:
        self.timeout_seconds = timeout_seconds
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="crest-browser")
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    def fetch(self, url: str) -> Fetched:
        future = self._worker.submit(self._fetch_on_worker, url)
        try:
            return future.result(timeout=self.timeout_seconds + 15)
        except BrowserUnavailable:
            raise
        except Exception as exc:
            raise BrowserUnavailable(f"Browser fetch failed: {exc}") from exc

    def reset(self) -> None:
        """Reopen the search page after the site starts answering blank pages."""
        try:
            self._worker.submit(self._reset_on_worker).result(timeout=self.timeout_seconds + 15)
        except Exception as exc:
            raise BrowserUnavailable(f"Browser reset failed: {exc}") from exc

    def close(self) -> None:
        self._worker.submit(self._close_on_worker).result(timeout=30)
        self._worker.shutdown(wait=True)

    # Everything below runs only on the worker thread.

    def _start(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrowserUnavailable("The Playwright package is not installed.") from exc
        try:
            self._playwright = sync_playwright().start()
            # The site redirects the "HeadlessChrome" user agent to its landing
            # page. Playwright's new headless mode (channel="chromium") with
            # the ordinary Chrome user agent is served normally.
            self._browser = self._playwright.chromium.launch(
                channel="chromium",
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            self._context = self._browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{self._browser.version} Safari/537.36"
                ),
                locale="en-US",
            )
        except Exception as exc:
            raise BrowserUnavailable(f"Chromium could not start: {exc}") from exc
        self._prime()

    def _prime(self) -> None:
        """(Re)open the search page so later fetches run on the cia.gov origin.

        The session goes stale after a few hundred requests: fetches then come
        back as blank pages until a page is navigated to again.
        """
        if self._page is not None:
            self._page.close()
        self._page = self._context.new_page()
        self._page.goto(
            PRIME_URL,
            wait_until="domcontentloaded",
            timeout=int(self.timeout_seconds * 1000),
        )

    def _reset_on_worker(self) -> None:
        if self._browser is None:
            self._start()
        else:
            self._prime()

    def _fetch_on_worker(self, url: str) -> Fetched:
        if self._browser is None:
            self._start()
        for attempt in (1, 2):
            try:
                raw = self._page.evaluate(_FETCH_JS, url)
                return Fetched(
                    status=int(raw["status"]),
                    body=base64.b64decode(raw["body"]),
                    final_url=str(raw["finalUrl"]),
                    content_type=str(raw["contentType"]),
                )
            except Exception as exc:
                if attempt == 2:
                    raise BrowserUnavailable(f"Browser fetch failed: {exc}") from exc
                self._prime()
        raise AssertionError("unreachable")  # pragma: no cover

    def _close_on_worker(self) -> None:
        for resource in (self._page, self._context, self._browser):
            try:
                if resource is not None:
                    resource.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._page = self._context = self._browser = self._playwright = None
