"""A logged-in demo in a real browser, for testing how the interface feels.

    from tools.polish_lab import session, film

    with session(theme="dark", width=1024, height=640, scale=1.5) as page:
        page.goto(page.base + "/needs")
        film(page, lambda: page.click(".theme-switch button[value=light]"), "out/theme")

Everything is made up: a throwaway data folder, the built-in demo person, local mail servers.
Nothing here can reach a real profile or send a real email. `page.problems` collects console
errors, script errors, failed requests and HTTP errors as they happen.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tools import screenshots


@contextmanager
def session(
    *,
    theme: str = "light",
    width: int = 1280,
    height: int = 860,
    scale: float = 1,
    reduced_motion: bool = False,
    slow: float = 1,
    video: Path | None = None,
) -> Iterator[Any]:
    """A page in the demo. `slow` is a CPU slow-down factor (4 is like an old laptop)."""
    from playwright.sync_api import sync_playwright

    from stealth_app import appearance

    with sync_playwright() as playwright, screenshots.demo_server() as server:
        browser: Any = screenshots._browser(playwright)
        appearance.set_theme(theme)
        options: dict[str, Any] = {
            "viewport": {"width": width, "height": height},
            "device_scale_factor": scale,
            "color_scheme": "dark" if theme == "dark" else "light",
            "reduced_motion": "reduce" if reduced_motion else "no-preference",
        }
        if video:
            options["record_video_dir"] = str(video)
            options["record_video_size"] = {"width": width, "height": height}
        context = browser.new_context(**options)
        page = context.new_page()
        page.problems = []
        page.on(
            "console",
            lambda m: (
                m.type in ("error", "warning")
                and "favicon" not in (m.location or {}).get("url", "")
                and page.problems.append(f"console: {m.text}")
            ),
        )
        page.on("pageerror", lambda e: page.problems.append(f"script error: {e}"))
        page.on(
            "requestfailed",
            # No page.route here: routing switches the browser's cache off, which the real
            # window has. The missing favicon is not the app's fault.
            lambda r: "favicon" not in r.url and page.problems.append(f"request failed: {r.url}"),
        )
        page.on(
            "response",
            lambda r: (
                r.status >= 400
                and "favicon" not in r.url
                and page.problems.append(f"HTTP {r.status}: {r.url}")
            ),
        )
        page.goto(server.login_url())  # type: ignore[attr-defined]
        base = server.base_url  # type: ignore[attr-defined]
        csrf = server.dashboard.csrf  # type: ignore[attr-defined]
        page.request.post(f"{base}/demo/start", form={"csrf": csrf})
        # The demo is somebody else, with a token of their own.
        page.base, page.csrf = base, server.dashboard.csrf  # type: ignore[attr-defined]
        if slow > 1:
            context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slow})
        try:
            yield page
        finally:
            context.close()
            browser.close()


def film(
    page: Any, action: Callable[[], object], out: str | Path, *, lasts: int = 600
) -> list[Path]:
    """Do `action` and save every frame the browser draws in the next `lasts` ms.

    These are the frames as composited (a screencast), so a fade is caught part-way through.
    A plain screenshot would wait for the page to settle. Each file is named by its time since
    the action, in ms. Returns the frames, in order.
    """
    import base64

    folder = Path(out)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.png"):
        old.unlink()
    cdp = page.context.new_cdp_session(page)
    frames: list[tuple[float, bytes]] = []

    def got(event: dict[str, Any]) -> None:
        frames.append((event["metadata"]["timestamp"], base64.b64decode(event["data"])))
        cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

    cdp.on("Page.screencastFrame", got)
    cdp.send("Page.startScreencast", {"format": "png", "everyNthFrame": 1})
    page.wait_for_timeout(120)  # the first frame is the page as it stands
    began = time.time()
    action()
    page.wait_for_timeout(lasts)
    cdp.send("Page.stopScreencast")
    cdp.detach()
    saved = []
    for n, (when, data) in enumerate(frames):
        path = folder / f"{n:02d}-{round((when - began) * 1000):+05d}ms.png"
        path.write_bytes(data)
        saved.append(path)
    return saved


def tab_order(page: Any, presses: int = 40) -> list[str]:
    """What gets focus, in order, when Tab is pressed: a short description of each stop."""
    stops = []
    for _ in range(presses):
        page.keyboard.press("Tab")
        stops.append(
            page.evaluate(
                """() => { const e = document.activeElement;
                if (!e || e === document.body) return '';
                const name = e.getAttribute('aria-label') || e.innerText || e.value || e.name || '';
                const ring = getComputedStyle(e).outlineStyle !== 'none' ||
                             getComputedStyle(e).boxShadow !== 'none';
                return `${e.localName}${e.type ? ':' + e.type : ''} "${name.trim().slice(0, 40)}"` +
                       (ring ? '' : '  [NO VISIBLE FOCUS]'); }"""
            )
        )
    return stops
