"""Installing a newer Stealth from inside the app, only when the person asks for it.

`updates.py` finds out that there's a newer version. This module does the rest, and only after
the person has chosen "Install now":

1. download the release's `SHA256SUMS` and its signature, and the Windows installer, from GitHub;
2. check the signature against the project's update key built into the app
   (`registry/signing.py`), then check the installer against its line in `SHA256SUMS`;
3. lock the installer's file, check it again, and open it. The lock stays until the installer has
   closed, so the file that runs is the file that was checked.

The installer isn't code-signed, so these checks are what stands between a swapped file and this
computer. If any of them fails, the download is deleted and nothing runs. The installer opens as
a normal window that the person clicks through: Stealth never passes it a "silent" option.

`SHA256SUMS` is signed with a key that signs nothing else: the broker list has its own. The
version is part of the installer's name, so an older signed `SHA256SUMS` is no use.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.parse import urlsplit

from stealth import __version__
from stealth.core import paths, tls
from stealth.core.errors import StealthError
from stealth.registry import signing
from stealth.registry.updater import REPO

log = logging.getLogger("stealth.app.update")

SUMS = "SHA256SUMS"
SIGNATURE = SUMS + ".sig"
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
SUMS_LINE = re.compile(r"^([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)$")
MAX_TEXT = 64 * 1024
MAX_INSTALLER = 300 * 1024 * 1024  # it's about 60 MB
CHUNK = 256 * 1024
TIMEOUT = 30
MAX_SECONDS = (
    60 * 60
)  # for one whole download, however slowly it trickles in (give or take TIMEOUT)
INSTALLER_WAIT = 30 * 60  # how long the installer's window may hold up daily checks

Progress = Callable[[int, int | None], None]


class Response(Protocol):
    headers: Any

    def read1(self, amount: int, /) -> bytes: ...


Open = Callable[[str], AbstractContextManager[Response]]


class UpdateError(StealthError):
    """The update was stopped. Nothing was installed."""


class UnsafeUpdate(UpdateError):
    """The release failed a safety check, so nobody should be sent to install it by hand."""


def release_page(version: str) -> str:
    return f"https://github.com/{REPO}/releases/tag/v{version}"


def asset_url(version: str, name: str) -> str:
    return f"https://github.com/{REPO}/releases/download/v{version}/{name}"


def installer_name(version: str) -> str:
    return f"Stealth-{version}-windows-setup.exe"


def folder(home: Path | None = None) -> Path:
    return (home or paths.app_home()) / "updates"


def supported() -> bool:
    """Only an installed Windows copy: Mac and Linux builds are untested, and a copy running from
    source or an unpacked folder isn't what the installer would replace."""
    return (
        sys.platform == "win32"
        and bool(getattr(sys, "frozen", False))
        and Path(sys.executable).with_name("unins000.exe").exists()
    )


# Downloading ------------------------------------------------------------------------------


def from_github(url: str) -> bool:
    """GitHub itself, or the storage it redirects release downloads to. HTTPS only."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return (
        parts.scheme == "https"
        and parts.port in (None, 443)
        and parts.username is None
        and (host == "github.com" or host.endswith(".githubusercontent.com"))
    )


def _require_github(url: str) -> None:
    if not from_github(url):
        host = urlsplit(url).hostname
        raise UnsafeUpdate(f"The download pointed away from GitHub (to {host}), so it was stopped.")


class _StayOnGitHub(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        _require_github(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str) -> AbstractContextManager[Response]:
    """One HTTPS GET. Sends nothing about the person: only the app's version, as `updates` does."""
    _require_github(url)
    request = urllib.request.Request(  # noqa: S310 - https only, checked above
        url, headers={"User-Agent": f"Stealth/{__version__} (+https://github.com/{REPO})"}
    )
    opener = urllib.request.build_opener(
        _StayOnGitHub, urllib.request.HTTPSHandler(context=tls.context())
    )
    response: AbstractContextManager[Response] = opener.open(request, timeout=TIMEOUT)
    return response


def _stream(
    url: str, limit: int, open_: Open, sink: Callable[[bytes], object], progress: Progress
) -> None:
    """Pass a download to `sink` piece by piece. Raises unless all of it arrived."""
    name = url.rsplit("/", 1)[-1]
    deadline = time.monotonic() + MAX_SECONDS
    try:
        with open_(url) as response:
            length = str(response.headers.get("Content-Length") or "")
            total = int(length) if length.isdigit() else None
            done = 0
            # read1 hands over what has arrived instead of waiting to fill the buffer, so no single
            # read outlasts TIMEOUT and the deadline below is looked at often enough to hold.
            while chunk := response.read1(CHUNK):
                done += len(chunk)
                if done > limit:
                    raise UpdateError(f"{name} was far bigger than expected, so it was stopped.")
                if time.monotonic() > deadline:
                    raise UpdateError(f"The download of {name} took too long, so it was stopped.")
                sink(chunk)
                progress(done, total)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # Without its signed checksums a release can't be checked at all.
            kind = UnsafeUpdate if name in (SUMS, SIGNATURE) else UpdateError
            raise kind(f"This release has no {name} on GitHub.") from exc
        raise UpdateError(f"GitHub answered {exc.code} for {name}.") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        if tls.refused(exc):  # the connection is fine; something in the middle answered for GitHub
            host = urlsplit(url).hostname or "github.com"
            direct = not urllib.request.getproxies().get("https")
            message, hint = tls.blocked("GitHub", host, exc=exc, direct=direct)
            raise UpdateError(message, hint=hint) from exc
        raise UpdateError(f"Couldn't download {name}: {getattr(exc, 'reason', exc)}.") from exc
    # A connection that drops early just looks like the end of the file.
    if total is not None and done != total:
        raise UpdateError(f"The download of {name} was cut off.")


def _text(version: str, name: str, open_: Open) -> bytes:
    pieces: list[bytes] = []
    _stream(asset_url(version, name), MAX_TEXT, open_, pieces.append, lambda _done, _total: None)
    return b"".join(pieces)


# Checking ---------------------------------------------------------------------------------


def parse_sums(data: bytes) -> dict[str, str]:
    """`SHA256SUMS` as {file name: checksum}. Anything unexpected in it is refused."""
    sums: dict[str, str] = {}
    try:
        lines = data.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise UnsafeUpdate("The release's list of checksums is garbled.") from exc
    for line in lines:
        match = SUMS_LINE.match(line)
        if match is None or match[2] in sums:
            raise UnsafeUpdate("The release's list of checksums is garbled.")
        sums[match[2]] = match[1]
    return sums


def expected_checksum(version: str, sums: bytes, signature: bytes) -> str:
    """The installer's checksum, from a list that's signed by the project."""
    if not signing.verify(sums, signature, signing.UPDATE_PUBLIC_KEY):
        raise UnsafeUpdate("The release's checksums aren't signed by the Stealth project.")
    checksum = parse_sums(sums).get(installer_name(version))
    if checksum is None:
        raise UnsafeUpdate(f"The release's checksums don't cover Stealth {version} for Windows.")
    return checksum


def _check_file(path: Path, checksum: str) -> None:
    with path.open("rb") as handle:
        actual = hashlib.file_digest(handle, "sha256").hexdigest()
    if not hmac.compare_digest(actual, checksum):
        raise UnsafeUpdate("The installer doesn't match its published checksum.")


# Installing -------------------------------------------------------------------------------


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Keep the file from being changed, replaced or deleted until the block ends.

    Windows only, where the installer runs. Reading and running the file still work. Raises
    OSError if something has it open for writing.
    """
    if sys.platform != "win32":  # only tests get here
        yield
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    generic_read, share_read, open_existing = 0x80000000, 0x1, 3
    # Sharing for reading only: while this handle is open, Windows refuses anyone else's attempt
    # to write to, delete or rename the file.
    handle = kernel32.CreateFileW(str(path), generic_read, share_read, None, open_existing, 0, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def launch(installer: Path) -> subprocess.Popen[bytes]:
    """Open the installer's normal window. It asks this copy of Stealth to quit when it needs to."""
    # The installer can reopen Stealth when it's done. PyInstaller's own variables would make
    # that new copy think it was part of this one.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI"))}
    command = [str(installer)]
    if sys.platform != "win32":  # only tests get here
        return subprocess.Popen(command, cwd=installer.parent, env=env)  # noqa: S603
    import ctypes

    # A PyInstaller app adds its own folder to the DLL search path, and programs it starts inherit
    # that. The installer must not load (and so lock) the files it's about to replace.
    kernel32 = ctypes.windll.kernel32
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        kernel32.SetDllDirectoryW(None)
    try:
        return subprocess.Popen(command, cwd=installer.parent, env=env)  # noqa: S603
    finally:
        if bundle:
            kernel32.SetDllDirectoryW(str(bundle))


def clean_up(home: Path | None = None) -> None:
    """Delete downloaded installers. Run at start-up, so the last update's isn't kept."""
    where = folder(home)
    if where.exists():
        paths.remove_folder(where)


def download(
    version: str,
    say: Callable[[str], None],
    progress: Progress,
    open_: Open = open_url,
    home: Path | None = None,
) -> tuple[Path, str]:
    """Fetch and check the installer. Returns it with its checksum, for a last look before use."""
    say("Checking the release's signature")
    checksum = expected_checksum(
        version, _text(version, SUMS, open_), _text(version, SIGNATURE, open_)
    )
    clean_up(home)
    where = paths.ensure_private_dir(folder(home))
    installer = where / installer_name(version)
    say("Downloading from GitHub")
    with installer.open("wb") as handle:
        _stream(asset_url(version, installer.name), MAX_INSTALLER, open_, handle.write, progress)
    say("Checking the installer")
    _check_file(installer, checksum)
    return installer, checksum


def install(
    version: str,
    say: Callable[[str], None],
    progress: Progress,
    open_: Open = open_url,
    run: Callable[[Path], subprocess.Popen[bytes]] = launch,
    home: Path | None = None,
    current: str = __version__,
) -> None:
    """Download, check and open the installer, then wait for it.

    On success this normally never returns: the installer asks Stealth to quit. Returning, or
    raising, means the installer finished or was closed with Stealth still running.
    """
    if not VERSION.match(version) or _numbers(version) <= _numbers(current):
        raise UpdateError(f"Stealth {version} isn't newer than this version.")
    try:
        installer, checksum = download(version, say, progress, open_, home)
        with locked(installer):
            _check_file(installer, checksum)  # again, now that nothing can change it
            process = _start(run, installer)
            say("The installer is open. Follow its steps: it closes Stealth while it updates")
            code = process.wait(timeout=INSTALLER_WAIT)
        if code != 0:
            raise UpdateError("The installer was closed before it finished.")
    except subprocess.TimeoutExpired:  # still open, so its file stays
        raise UpdateError(
            "The installer has been open for a while, so Stealth stopped waiting for it.",
            hint="Finish or close the installer whenever you like.",
        ) from None
    except UnsafeUpdate as exc:
        clean_up(home)
        raise UnsafeUpdate(
            exc.message,
            hint="Nothing was installed. Don't install this version by hand either. Try again "
            f"later, and if it still fails, report it: https://github.com/{REPO}/issues",
        ) from exc
    except (UpdateError, OSError) as exc:
        clean_up(home)
        message = (
            exc.message
            if isinstance(exc, UpdateError)
            else f"Couldn't save the download: {exc.strerror or exc}."
        )
        why = f"{exc.hint} " if isinstance(exc, UpdateError) and exc.hint else ""
        raise UpdateError(
            message,
            hint=f"{why}The new version wasn't installed. You can try again from Settings, or "
            f"download it yourself: {release_page(version)}",
        ) from exc
    except Exception as exc:  # such as a redirect to an address that makes no sense
        log.exception("the update stopped unexpectedly")
        clean_up(home)
        raise UpdateError(
            "The update stopped because of an unexpected problem.",
            hint="The new version wasn't installed. You can try again from Settings, or download "
            f"it yourself: {release_page(version)}",
        ) from exc
    say("Installed. Quit Stealth and open it again to use the new version")


def _start(run: Callable[[Path], subprocess.Popen[bytes]], installer: Path) -> Any:
    try:
        return run(installer)
    except OSError as exc:
        log.warning("the installer didn't start: %s", exc)
        raise UpdateError("Windows or your antivirus blocked the installer.") from exc


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))
