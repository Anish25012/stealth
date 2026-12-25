"""Installing signed releases and offering them at startup."""

import base64
import hashlib
import io
import runpy
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from stealth import __version__
from stealth.registry import signing, updater
from stealth_app import app_update, updates
from stealth_app.scheduler import Scheduler
from stealth_app.workspace import RealWorkspace

VERSION = "99.2.0"
NAME = f"Stealth-{VERSION}-windows-setup.exe"
DATA = b"tiny installer"
DIGEST = hashlib.sha256(DATA).hexdigest()
SUMS = f"{DIGEST}  {NAME}\n".encode()
BASE = f"https://github.com/{updater.REPO}/releases/download/v{VERSION}/"


def _private(key):
    return base64.b64encode(key.private_bytes_raw()).decode()


@pytest.fixture
def key(monkeypatch):
    pair = Ed25519PrivateKey.generate()
    public = base64.b64encode(pair.public_key().public_bytes_raw()).decode()
    monkeypatch.setattr(signing, "UPDATE_PUBLIC_KEY", public)
    return _private(pair)


class Response(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


@pytest.fixture
def release(key):
    return {
        "SHA256SUMS": Response(SUMS),
        "SHA256SUMS.sig": Response(signing.sign(SUMS, key).encode()),
        NAME: Response(DATA),
    }


@pytest.fixture
def install(release, tmp_path):
    def open_(url):
        asset = release[url.removeprefix(BASE)]
        if asset is None:
            raise HTTPError(url, 404, "Missing", {}, None)
        return asset

    def attempt(version=VERSION):
        app_update.install(
            version,
            Mock(),
            Mock(),
            open_=attempt.open,
            run=attempt.run,
            home=tmp_path,
            current="1.0.0",
        )

    attempt.open = Mock(side_effect=open_)
    attempt.run = Mock()
    attempt.run.return_value.wait.return_value = 0
    return attempt


def test_install_opens_the_checked_file(install, tmp_path):
    def run(path):
        assert [c.args[0] for c in install.open.call_args_list] == [
            BASE + "SHA256SUMS",
            BASE + "SHA256SUMS.sig",
            BASE + NAME,
        ]
        assert path == tmp_path / "updates" / NAME
        assert path.read_bytes() == DATA
        return install.run.return_value

    install.run.side_effect = run
    install()
    install.run.assert_called_once()
    install.run.return_value.wait.assert_called_once_with(timeout=app_update.INSTALLER_WAIT)
    assert install.open.call_count == 3


@pytest.mark.parametrize(
    "problem",
    [
        "tampered",
        "wrong key",
        "broker-list key",
        "edited sums",
        "missing signature",
        "other version",
        "broker list",
        "duplicate",
        "short",
        "oversized",
        "disconnected",
        "unexpected error",
        "too slow",
        "swapped",
    ],
)
def test_unsafe_downloads_are_removed(problem, install, release, key, tmp_path, monkeypatch):
    if problem == "tampered":
        release[NAME] = Response(b"changed")
    elif problem == "wrong key":
        other = _private(Ed25519PrivateKey.generate())
        release["SHA256SUMS.sig"] = Response(signing.sign(SUMS, other).encode())
    elif problem == "broker-list key":  # a real project key, but not the one for updates
        pair = Ed25519PrivateKey.generate()
        public = base64.b64encode(pair.public_key().public_bytes_raw()).decode()
        monkeypatch.setattr(signing, "BROKER_LIST_PUBLIC_KEY", public)
        release["SHA256SUMS.sig"] = Response(signing.sign(SUMS, _private(pair)).encode())
    elif problem == "edited sums":
        release["SHA256SUMS"] = Response(SUMS.replace(b"  ", b" *"))
    elif problem == "missing signature":
        release["SHA256SUMS.sig"] = None
    elif problem in ("other version", "broker list", "duplicate"):
        sums = {
            "other version": SUMS.replace(VERSION.encode(), b"2.0.0"),
            "broker list": b'{"version":1,"brokers":[]}',
            "duplicate": SUMS + SUMS,
        }[problem]
        release["SHA256SUMS"] = Response(sums)
        release["SHA256SUMS.sig"] = Response(signing.sign(sums, key).encode())
    elif problem == "short":
        release[NAME].headers["Content-Length"] = str(len(DATA) + 1)
    elif problem == "oversized":
        monkeypatch.setattr(app_update, "MAX_INSTALLER", len(DATA) - 1)
    elif problem == "disconnected":
        release[NAME].read1 = Mock(side_effect=[DATA[:3], OSError("lost connection")])
    elif problem == "unexpected error":  # neither an UpdateError nor an OSError
        release[NAME].read1 = Mock(side_effect=[DATA[:3], ValueError("bad port")])
    elif problem == "too slow":
        monkeypatch.setattr(app_update, "MAX_SECONDS", -1)
    elif problem == "swapped":
        check = app_update._check_file

        def swap(path, checksum):
            check(path, checksum)
            path.write_bytes(b"replacement")

        monkeypatch.setattr(app_update, "_check_file", swap)

    with pytest.raises(app_update.UpdateError) as error:
        install()
    install.run.assert_not_called()
    assert not (tmp_path / "updates").exists()
    # A download that merely failed can be fetched by hand; one that failed a check mustn't be.
    broken = problem in ("short", "oversized", "disconnected", "unexpected error", "too slow")
    assert isinstance(error.value, app_update.UnsafeUpdate) is not broken
    assert (app_update.release_page(VERSION) in error.value.hint) is broken
    assert ("Don't install" in error.value.hint) is not broken


def test_a_trickling_download_stops_at_the_deadline(install, release, tmp_path, monkeypatch):
    """A server sending a byte at a time, each just inside the connection's own timeout."""
    clock = [0.0]

    def trickle(_amount):
        clock[0] += app_update.TIMEOUT - 1
        return b"x"

    release[NAME].read1 = Mock(side_effect=trickle)
    release[NAME].read = Mock(side_effect=AssertionError("would wait to fill the whole buffer"))
    monkeypatch.setattr(app_update.time, "monotonic", lambda: clock[0])
    with pytest.raises(app_update.UpdateError, match="took too long"):
        install()
    assert clock[0] <= app_update.MAX_SECONDS + app_update.TIMEOUT
    install.run.assert_not_called()
    assert not (tmp_path / "updates").exists()


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="the installer is Windows only")


@windows_only
def test_the_installer_cant_be_changed_while_it_is_open(install, tmp_path):
    attempts = []

    def run(path):
        for change in (
            lambda: path.write_bytes(b"replacement"),
            path.unlink,
            lambda: path.rename(path.with_name("moved.exe")),
        ):
            with pytest.raises(PermissionError):
                change()
            attempts.append(path.read_bytes())
        return install.run.return_value

    install.run.side_effect = run
    install()
    assert attempts == [DATA] * 3
    (tmp_path / "updates" / NAME).unlink()  # unlocked again once the installer has closed


@windows_only
def test_a_locked_installer_still_runs(tmp_path, monkeypatch):
    """The lock mustn't stop Windows starting the program: a real one, through the real launcher.

    The program is the Python that is running these tests, locked where it stands. Nothing is
    copied: a copy of a Windows program under an installer's name is what an attack looks like,
    and an antivirus blocked it every time the tests ran."""
    program = Path(sys.executable)
    checksum = hashlib.sha256(program.read_bytes()).hexdigest()
    monkeypatch.setattr(app_update, "download", lambda *_, **__: (program, checksum))
    # The launcher passes the environment on and gives no arguments. This makes that Python
    # say it ran and stop at once, before it would wait for anything to be typed.
    ran = tmp_path / "ran"
    (tmp_path / "sitecustomize.py").write_text(
        "import os\n\ntry:\n"
        '    open(os.environ["STEALTH_TEST_RAN"], "w").close()\n'
        "finally:\n    os._exit(0)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("STEALTH_TEST_RAN", str(ran))
    said = []
    app_update.install(VERSION, said.append, Mock(), home=tmp_path, current="1.0.0")
    assert said[-1].startswith("Installed.")
    assert ran.exists()


@windows_only
def test_something_still_writing_to_the_installer_stops_the_update(install, monkeypatch):
    check = app_update._check_file
    held = []

    def hold_open(path, checksum):
        check(path, checksum)
        held.append(path.open("ab"))  # as a program still writing to it would

    monkeypatch.setattr(app_update, "_check_file", hold_open)
    try:
        with pytest.raises(app_update.UpdateError, match="Couldn't save the download"):
            install()
    finally:
        for handle in held:
            handle.close()
    install.run.assert_not_called()


@pytest.mark.parametrize("version", ["1.0.0", "0.9.9", "2.0.0-beta"])
def test_only_newer_versions_are_downloaded(install, version):
    with pytest.raises(app_update.UpdateError):
        install(version)
    install.open.assert_not_called()
    install.run.assert_not_called()


@pytest.mark.parametrize("blocked", [True, False])
def test_installer_failure(install, blocked, tmp_path):
    if blocked:
        install.run.side_effect = OSError("denied")
    else:
        install.run.return_value.wait.return_value = 1
    with pytest.raises(app_update.UpdateError) as error:
        install()
    install.run.assert_called_once()
    if blocked:
        assert "Windows or your antivirus blocked" in error.value.message
    else:
        assert "closed before it finished" in error.value.message
    assert app_update.release_page(VERSION) in error.value.hint
    assert not (tmp_path / "updates").exists()


def test_timeout_keeps_the_installer(install, tmp_path):
    install.run.return_value.wait.side_effect = subprocess.TimeoutExpired(NAME, 1)
    with pytest.raises(app_update.UpdateError, match="stopped waiting"):
        install()
    assert (tmp_path / "updates" / NAME).read_bytes() == DATA


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://github.com/a", True),
        ("https://release-assets.githubusercontent.com:443/a", True),
        ("http://github.com", False),
        ("https://evil.com", False),
        ("https://github.com.evil.com", False),
        ("https://notgithubusercontent.com", False),
        ("https://user@github.com", False),
        ("https://github.com:8443", False),
    ],
)
def test_github_urls(url, allowed):
    assert app_update.from_github(url) is allowed


def test_redirects_cannot_leave_github():
    with pytest.raises(app_update.UpdateError):
        app_update._StayOnGitHub().redirect_request(
            Request(BASE), io.BytesIO(), 302, "Found", {}, "https://evil.com/"
        )


@pytest.mark.parametrize(
    ("latest", "expected"), [(VERSION, VERSION), ("1.0.0", None), (None, None)]
)
def test_newer_app(latest, expected):
    assert updates.newer_app(updates.UpdateState(latest_app=latest), current="1.0.0") == expected


def test_source_installs_are_unsupported():
    assert app_update.supported() is False


@pytest.mark.parametrize(("enabled", "ok"), [(True, True), (True, False), (False, True)])
def test_launch_checks_and_retries(store, enabled, ok):
    now = datetime.now(UTC)
    state = updates.UpdateState(
        enabled=enabled,
        checked_at=(now - timedelta(hours=1)).isoformat(),
        latest_app=VERSION,
        announced=VERSION,
    )
    for _ in range(2):
        check = Mock(return_value=updates.CheckResult(state, False, None, ok=ok))
        notify = Mock()
        scheduler = Scheduler(RealWorkspace(store), notify, lambda: now, check, lambda: state)
        assert scheduler.update_check_pending is enabled
        scheduler.stop()
        scheduler._loop()
        assert check.call_count == int(enabled)
        assert scheduler.update_check_pending is (enabled and not ok)
        if enabled and ok:
            notify.assert_called_once()
            assert VERSION in notify.call_args.args[1]
        scheduler.tick(force=True)
        assert not scheduler.update_check_pending
        assert check.call_count == (0 if not enabled else 1 if ok else 2)
        check.reset_mock()
        scheduler.tick(force=True)
        check.assert_not_called()


@pytest.fixture
def client(store, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from stealth_app.server import create_app

    monkeypatch.setattr(app_update, "supported", lambda: True)
    monkeypatch.setattr(app_update, "install", Mock())
    updates.save(updates.UpdateState(latest_app=VERSION))
    token = "t" * 43
    app = create_app(token, 50124, workspace=RealWorkspace(store))
    with TestClient(app, base_url="http://127.0.0.1:50124", follow_redirects=False) as client:
        assert client.get("/auth", params={"t": token}).status_code == 303
        yield client


def post(client, action, version=VERSION):
    return client.post(
        f"/updates/{action}", data={"csrf": client.app.state.dashboard.csrf, "version": version}
    )


def test_offer_can_be_declined(client):
    offer = client.get("/updates/offer")
    assert offer.status_code == 200
    assert "Install now?" in offer.text
    assert post(client, "later").status_code == 204
    assert client.get("/updates/offer").status_code == 204
    app_update.install.assert_not_called()


@pytest.mark.parametrize("reason", ["none", "unsupported", "disabled", "pending"])
def test_no_offer(client, reason, monkeypatch):
    if reason == "unsupported":
        monkeypatch.setattr(app_update, "supported", lambda: False)
    elif reason == "disabled":
        updates.set_enabled(False)
    else:
        updates.save(updates.UpdateState())
        client.app.state.dashboard.updates_pending = lambda: reason == "pending"
    assert client.get("/updates/offer").status_code == (202 if reason == "pending" else 204)


def test_pages_only_ask_when_there_may_be_an_offer(client):
    state = client.app.state.dashboard
    assert "data-ask-for-update" in client.get("/help").text
    post(client, "later")
    assert "data-ask-for-update" not in client.get("/help").text
    state.updates_pending = lambda: True
    assert "data-ask-for-update" in client.get("/help").text


@pytest.mark.parametrize("action", ["install", "later", "check"])
def test_update_posts_need_csrf(client, action, monkeypatch):
    check = Mock()
    monkeypatch.setattr(updates, "check", check)
    assert client.post(f"/updates/{action}", data={"version": VERSION}).status_code == 403
    app_update.install.assert_not_called()
    check.assert_not_called()
    assert client.app.state.dashboard.update_declined is None


def test_install_requires_the_offered_version(client):
    assert post(client, "install", "99.3.0").status_code == 400
    app_update.install.assert_not_called()


def test_install_starts_a_job(client):
    response = post(client, "install")
    assert response.status_code == 303
    client.app.state.dashboard.jobs.wait(response.headers["location"].rsplit("/", 1)[1])
    app_update.install.assert_called_once()
    assert app_update.install.call_args.args[0] == VERSION


def test_install_waits_for_an_idle_workspace(client):
    with client.app.state.dashboard.real.lock:
        response = post(client, "install")
        assert response.status_code == 409
        assert "Stealth is finishing something else" in response.text
    app_update.install.assert_not_called()


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("valid", 0),
        ("wrong key", 1),
        ("no installer", 1),
        ("changed file", 1),
        ("unlisted file", 1),
        ("missing file", 1),
        ("no key", 2),
    ],
)
def test_sign_checksums(case, code, key, tmp_path, monkeypatch):
    sums = SUMS.replace(VERSION.encode(), __version__.encode())
    if case == "no installer":
        sums = f"{DIGEST}  stealth-linux.zip\n".encode()
    if case != "missing file":
        name = sums.decode().split()[1]
        (tmp_path / name).write_bytes(b"changed" if case == "changed file" else DATA)
    if case == "unlisted file":
        (tmp_path / "extra.exe").write_bytes(DATA)
    (tmp_path / "SHA256SUMS").write_bytes(sums)
    if case == "no key":
        monkeypatch.delenv("UPDATE_SIGNING_KEY", raising=False)
    else:
        if case == "wrong key":
            key = _private(Ed25519PrivateKey.generate())
        monkeypatch.setenv("UPDATE_SIGNING_KEY", key)
    monkeypatch.setattr(sys, "argv", ["tools/sign_checksums.py", str(tmp_path)])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(sys.argv[0], run_name="__main__")
    assert exit_info.value.code == code
    signature = tmp_path / "SHA256SUMS.sig"
    if code == 0:
        assert app_update.expected_checksum(__version__, sums, signature.read_bytes()) == DIGEST
    else:
        assert not signature.exists()


def test_a_download_the_antivirus_blocks_says_so(install, monkeypatch, tmp_path):
    import ssl
    from urllib.error import URLError

    from stealth.core import tls

    def refuse(url):
        raise URLError(ssl.SSLCertVerificationError("root certificate which is not trusted"))

    install.open = refuse
    monkeypatch.setattr(tls, "presented_issuer", lambda *a, **k: "Norton Web/Mail Shield")
    with pytest.raises(app_update.UpdateError) as err:
        install()
    assert err.value.message == (
        "Your antivirus (Norton, or BT Cyber Threat Protect) is blocking Stealth's connection "
        "to GitHub."
    )
    assert "wasn't installed" in err.value.hint and "download it yourself" in err.value.hint
    assert "nothing was sent over that connection" in err.value.hint
    install.run.assert_not_called()
    assert not (tmp_path / "updates").exists()


def _refused_download(install, monkeypatch, code, proxies=None):
    import ssl
    import urllib.request
    from urllib.error import URLError

    from stealth.core import tls

    def refuse(url):
        failure = ssl.SSLCertVerificationError("the certificate could not be trusted")
        failure.verify_code = code
        raise URLError(failure)

    install.open = refuse
    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies or {})
    monkeypatch.setattr(tls, "presented_issuer", lambda *a, **k: "Norton Web/Mail Shield")
    with pytest.raises(app_update.UpdateError) as err:
        install()
    return err.value.message


def test_a_download_refused_for_its_own_bad_certificate_is_not_put_down_to_the_antivirus(
    install, monkeypatch
):
    wrong_name, unknown_signer = 0x800B010F, 0x800B0109
    general = "Stealth couldn't confirm it was really talking to GitHub, so it stopped."
    assert _refused_download(install, monkeypatch, wrong_name) == general
    assert "Norton" in _refused_download(install, monkeypatch, unknown_signer)


def test_a_download_through_a_proxy_does_not_go_round_it_to_look(install, monkeypatch):
    proxies = {"https": "http://proxy.test:3128"}
    assert "Norton" not in _refused_download(install, monkeypatch, 0x800B0109, proxies)


def test_a_download_with_no_connection_keeps_its_message(install, monkeypatch):
    from urllib.error import URLError

    from stealth.core import tls

    def unreachable(url):
        raise URLError(OSError("no route to host"))

    install.open = unreachable
    monkeypatch.setattr(tls, "presented_issuer", lambda *a, **k: "Norton Web/Mail Shield")
    with pytest.raises(app_update.UpdateError, match="Couldn't download SHA256SUMS") as err:
        install()
    assert "othing was sent" not in err.value.hint
