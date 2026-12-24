"""The desktop app's local server, runtime file, agent and smoke test.

The window and tray need a desktop session, so CI covers them by running `--smoke-test` against
the installed build. These tests cover everything else.
"""

import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from stealth_app import agent, launcher, runtime, smoke
from stealth_app.server import COOKIE, TOKEN_HEADER, create_app, start_server

TOKEN = "t" * 43
PORT = 50123
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def shown():
    return []


@pytest.fixture
def client(shown):
    app = create_app(TOKEN, PORT, on_show=lambda: shown.append(True))
    return TestClient(app, base_url=BASE, follow_redirects=False)


def login(client):
    response = client.get("/auth", params={"t": TOKEN})
    assert response.status_code == 303
    return response


def test_other_hosts_are_refused_even_with_a_valid_session(client):
    login(client)
    assert client.get("/", headers={"Host": "attacker.test"}).status_code == 421
    assert client.get("/", headers={"Host": f"127.0.0.1:{PORT + 1}"}).status_code == 421


def test_pages_need_the_session_cookie(client):
    assert client.get("/").status_code == 401
    assert client.get("/static/app.css").status_code == 401


def test_a_wrong_token_gets_no_cookie(client):
    response = client.get("/auth", params={"t": "wrong"})
    assert response.status_code == 401
    assert COOKIE not in response.cookies


def test_the_token_becomes_a_strict_http_only_cookie(client):
    header = login(client).headers["set-cookie"].lower()
    assert "httponly" in header
    assert "samesite=strict" in header
    page = client.get("/")
    assert page.status_code == 200
    assert "Welcome to Stealth" in page.text


def test_pages_carry_a_strict_content_security_policy(client):
    login(client)
    headers = client.get("/").headers
    policy = headers["content-security-policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy
    assert headers["cache-control"] == "no-store"


def test_pages_have_no_inline_styles_or_scripts(client):
    # The policy above would silently block them, which is how the first build lost its styling.
    login(client)
    page = client.get("/").text
    assert "<style" not in page
    assert "<script>" not in page


def test_health_says_nothing_without_the_token(client):
    assert client.get("/health").json() == {"ok": True}
    body = client.get("/health", headers={TOKEN_HEADER: TOKEN}).json()
    assert body["app"] == "stealth"


def test_show_needs_the_token(client, shown):
    assert client.post("/show").status_code == 403
    assert shown == []
    assert client.post("/show", headers={TOKEN_HEADER: TOKEN}).status_code == 200
    assert shown == [True]


def test_show_is_refused_when_there_is_no_window_to_show():
    app = TestClient(create_app(TOKEN, PORT), base_url=BASE)
    assert app.post("/show", headers={TOKEN_HEADER: TOKEN}).status_code == 403


def test_static_files_are_served_with_their_type(client):
    login(client)
    response = client.get("/static/app.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")


@pytest.mark.parametrize("name", ["..%2F__init__.py", ".hidden.css", "app.py", "missing.css"])
def test_static_files_are_names_only(client, name):
    login(client)
    assert client.get(f"/static/{name}").status_code == 404


def test_runtime_file_round_trip(tmp_path):
    info = runtime.AgentInfo(port=1234, token="abc", pid=99)
    runtime.write(info, tmp_path)
    assert runtime.read(tmp_path) == info
    assert info.login_url == "http://127.0.0.1:1234/auth?t=abc"
    runtime.remove(info, tmp_path)
    assert runtime.read(tmp_path) is None


def test_an_old_agent_never_deletes_a_newer_agents_file(tmp_path):
    old = runtime.AgentInfo(port=1, token="old", pid=1)
    new = runtime.AgentInfo(port=2, token="new", pid=2)
    runtime.write(new, tmp_path)
    runtime.remove(old, tmp_path)
    assert runtime.read(tmp_path) == new


@pytest.mark.parametrize("content", ["", "not json", "{}", '{"port": "x", "token": 1, "pid": 2}'])
def test_a_damaged_runtime_file_reads_as_no_agent(tmp_path, content):
    runtime.runtime_file(tmp_path).write_text(content)
    assert runtime.read(tmp_path) is None


def test_a_real_server_answers_and_takes_show_requests():
    calls = []
    server = start_server(on_show=lambda: calls.append(1))
    try:
        info = runtime.AgentInfo(port=server.port, token=server.token, pid=0)
        assert runtime.is_alive(info)
        assert not runtime.is_alive(runtime.AgentInfo(port=server.port, token="wrong", pid=0))
        assert runtime.request_show(info)
        assert calls == [1]
    finally:
        server.stop()
    assert not runtime.is_alive(info, timeout=0.5)


def test_running_agent_ignores_a_stale_file(tmp_path):
    server = start_server()
    port = server.port
    server.stop()
    runtime.write(runtime.AgentInfo(port=port, token="gone", pid=0), tmp_path)
    assert runtime.running_agent(tmp_path) is None


def test_self_command_from_source():
    assert runtime.self_command("window") == [sys.executable, "-m", "stealth_app", "window"]


class FakeProcess:
    def __init__(self):
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False


def test_agent_keeps_one_window_and_closes_it_on_quit(monkeypatch, tmp_path):
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    opened = []
    monkeypatch.setattr(agent, "open_window", lambda: opened.append(FakeProcess()) or opened[-1])
    server = start_server()
    the_agent = agent.Agent(server)
    runtime.write(the_agent.info)
    the_agent.show()
    the_agent.show()
    assert len(opened) == 1
    the_agent.shutdown()
    assert not opened[0].running
    assert runtime.read() is None
    opened[0].running = False
    the_agent.show()
    assert len(opened) == 2


def test_launcher_arguments():
    assert launcher.parse([]).role == "agent"
    assert launcher.parse(["window"]).role == "window"
    args = launcher.parse(["--smoke-test", "--with-window"])
    assert args.smoke_test and args.with_window


def test_smoke_checks_pass_without_a_window(monkeypatch, tmp_path):
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    checks = {c.name: c for c in smoke.run_checks(with_window=False)}
    assert "window" not in checks
    # The tray and keychain depend on the desktop session, so CI's installed-build test owns them.
    for name in ("registry", "database", "demo", "server"):
        assert checks[name].ok, checks[name].detail


def test_smoke_report_is_written_and_failures_set_the_exit_code(monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    monkeypatch.setattr(smoke, "run_checks", lambda with_window: [smoke.Check("x", True)])
    assert smoke.main(with_window=False, report=report) == 0
    assert json.loads(report.read_text())["passed"] is True
    monkeypatch.setattr(
        smoke,
        "run_checks",
        lambda with_window: [smoke.Check("x", True), smoke.Check("y", False, "broke")],
    )
    assert smoke.main(with_window=False, report=report) == 1
    optional = [smoke.Check("y", False, required=False)]
    monkeypatch.setattr(smoke, "run_checks", lambda with_window: optional)
    assert smoke.main(with_window=False, report=report) == 0


def test_a_failing_check_reports_the_error_rather_than_raising():
    def broken():
        raise ValueError("no luck")

    check = smoke._run("broken", broken)
    assert not check.ok
    assert "no luck" in check.detail


def test_quit_needs_the_token():
    quits = []
    app = create_app(TOKEN, PORT, on_quit=lambda: quits.append(1))
    client = TestClient(app, base_url=BASE)
    assert client.post("/quit").status_code == 403
    assert client.post("/quit", headers={TOKEN_HEADER: "wrong"}).status_code == 403
    assert quits == []
    assert client.post("/quit", headers={TOKEN_HEADER: TOKEN}).status_code == 200
    assert quits == [1]


def test_quit_is_refused_when_nothing_can_quit():
    client = TestClient(create_app(TOKEN, PORT), base_url=BASE)
    assert client.post("/quit", headers={TOKEN_HEADER: TOKEN}).status_code == 403


def test_quitting_a_running_agent_waits_until_it_has_gone(monkeypatch, tmp_path):
    """What the installer relies on before replacing files a running copy holds open."""
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    holder = []
    server = start_server(on_quit=lambda: holder[0].stop())
    holder.append(server)
    runtime.write(runtime.AgentInfo(port=server.port, token=server.token, pid=1))
    assert runtime.running_agent() is not None
    assert runtime.quit_running_agent(wait=15) is True
    assert runtime.running_agent() is None


def test_quitting_when_nothing_is_running_succeeds(monkeypatch, tmp_path):
    home = tmp_path / "never-opened"
    monkeypatch.setenv("STEALTH_HOME", str(home))
    assert runtime.quit_running_agent() is True
    assert launcher.main(["--quit"]) == 0
    assert not home.exists()  # an uninstall asks this too, and mustn't leave a data folder behind


class FakeIcon:
    """A tray icon that runs until it is stopped, as the real one does."""

    def __init__(self):
        self.stopped = threading.Event()

    def run(self):
        assert self.stopped.wait(30)

    def stop(self):
        self.stopped.set()


class FakeScheduler:
    update_check_pending = False

    def __init__(self, *_, **__):
        pass

    def start(self):
        pass

    def stop(self):
        pass


@pytest.fixture
def launches(monkeypatch, tmp_path):
    """What `run_agent` starts besides the server, replaced with stand-ins that are counted."""
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    seen = SimpleNamespace(servers=[], icons=[], windows=[], asked=[])
    real_start = agent.start_server

    def slow_start(**kwargs):
        # A start that takes a moment, as a real one does: time for a second launch to arrive.
        seen.servers.append(None)
        time.sleep(0.6)
        seen.servers[-1] = real_start(**kwargs)
        return seen.servers[-1]

    real_show = runtime.request_show
    monkeypatch.setattr(agent, "start_server", slow_start)
    monkeypatch.setattr(agent, "Scheduler", FakeScheduler)
    monkeypatch.setattr(
        agent, "build_icon", lambda **_: seen.icons.append(FakeIcon()) or seen.icons[-1]
    )
    monkeypatch.setattr(
        agent, "open_window", lambda: seen.windows.append(FakeProcess()) or seen.windows[-1]
    )
    monkeypatch.setattr(agent.app_update, "clean_up", lambda: None)
    monkeypatch.setattr(
        runtime, "request_show", lambda info, *a: seen.asked.append(info.pid) or real_show(info, *a)
    )
    yield seen
    for icon in seen.icons:
        icon.stop()


def _launch(results):
    thread = threading.Thread(target=lambda: results.append(agent.run_agent()), daemon=True)
    thread.start()
    return thread


def test_opening_stealth_several_times_at_once_starts_one_copy(launches):
    """An antivirus can hold every launch for a minute and let them all go together.

    Each then found no copy running and became one: four tray icons, four daily checks, and an
    installer that could ask only one of them to quit, so it couldn't replace the others' files."""
    results = []
    threads = [_launch(results) for _ in range(4)]
    deadline = time.monotonic() + 30
    while len(results) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(launches.servers) == 1  # one copy; the others never started a server
    assert results == [0, 0, 0]  # the other three finished, having asked the first for a window
    assert len(launches.asked) == 3
    assert len(launches.windows) == 1  # and the person sees one window
    launches.icons[0].stop()
    for thread in threads:
        thread.join(30)
    assert results == [0, 0, 0, 0]
    assert runtime.read() is None


def test_stealth_can_be_opened_again_after_it_has_quit(launches):
    for _ in range(2):
        results = []
        thread = _launch(results)
        deadline = time.monotonic() + 30
        while not launches.icons and time.monotonic() < deadline:
            time.sleep(0.05)
        launches.icons.pop().stop()
        thread.join(30)
        assert results == [0]
    assert len(launches.servers) == 2


def test_the_place_of_the_one_copy_is_free_again_however_its_holder_ended(tmp_path):
    with runtime.only_agent(tmp_path) as mine:
        assert mine
        with runtime.only_agent(tmp_path) as second:
            assert not second
        assert runtime.agent_starting(tmp_path)
    assert not runtime.agent_starting(tmp_path)
    with runtime.only_agent(tmp_path) as again:
        assert again


def test_quitting_waits_for_a_copy_that_is_still_starting(monkeypatch, tmp_path):
    """The installer asks Stealth to quit. A copy that has started but can't be reached yet
    must not be taken for "nothing is running": its files would be held when they are replaced."""
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    quit_asked = []
    holder = []
    gone = threading.Event()

    def quit_it():
        quit_asked.append(1)
        holder[0].stop()
        gone.set()

    def start_late():
        with runtime.only_agent() as mine:
            assert mine
            time.sleep(0.8)
            server = start_server(on_quit=quit_it)
            holder.append(server)
            runtime.write(runtime.AgentInfo(port=server.port, token=server.token, pid=1))
            assert gone.wait(30)

    thread = threading.Thread(target=start_late, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert runtime.quit_running_agent(wait=20) is True
    assert quit_asked == [1]
    thread.join(30)
    assert not runtime.agent_starting()


def test_quitting_gives_up_on_a_copy_that_never_becomes_reachable(monkeypatch, tmp_path):
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    with runtime.only_agent() as mine:
        assert mine
        assert runtime.quit_running_agent(wait=1) is False


def _wait_until(done, seconds=30):
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done()


def test_opening_stealth_while_it_is_quitting_opens_it_again(launches, monkeypatch):
    """The copy on its way out still has the place, and can no longer be asked for a window."""
    first = []
    thread = _launch(first)
    _wait_until(lambda: launches.icons)
    real_stop = launches.servers[0].stop
    leaving = threading.Event()

    def slow_stop():
        leaving.set()
        time.sleep(1.5)
        real_stop()

    monkeypatch.setattr(launches.servers[0], "stop", slow_stop)
    launches.icons[0].stop()
    assert leaving.wait(30)
    second = []
    again = _launch(second)
    _wait_until(lambda: len(launches.icons) == 2)
    thread.join(30)
    assert first == [0]
    assert len(launches.servers) == 2 and len(launches.windows) == 2
    launches.icons[1].stop()
    again.join(30)
    assert second == [0]


def test_when_the_first_of_several_launches_fails_another_takes_its_place(launches, monkeypatch):
    slow_start = agent.start_server
    attempts = []

    def first_one_fails(**kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            time.sleep(0.6)
            raise OSError("no port to listen on")
        return slow_start(**kwargs)

    monkeypatch.setattr(agent, "start_server", first_one_fails)
    results = []

    def launch():
        try:
            results.append(agent.run_agent())
        except OSError:
            results.append("failed")

    threads = [threading.Thread(target=launch, daemon=True) for _ in range(3)]
    for thread in threads:
        thread.start()
    _wait_until(lambda: launches.icons and len(results) == 2)
    assert sorted(map(str, results)) == ["0", "failed"]  # one failed, one asked for a window
    assert len(launches.windows) == 1
    launches.icons[0].stop()
    for thread in threads:
        thread.join(30)
    assert len(attempts) == 2


def test_a_quit_that_arrives_before_the_tray_icon_is_not_lost(launches, monkeypatch):
    """The installer asks as soon as the copy can be reached, which is before it has finished
    starting. The request used to fail there, and the copy ran on, holding its files."""
    icon_wanted = threading.Event()
    make_icon = agent.build_icon

    def slow_icon(**kwargs):
        icon_wanted.set()
        time.sleep(1.0)
        return make_icon(**kwargs)

    monkeypatch.setattr(agent, "build_icon", slow_icon)
    results = []
    thread = _launch(results)
    assert icon_wanted.wait(30)
    assert runtime.quit_running_agent(wait=20) is True
    thread.join(30)
    assert results == [0]
    assert not runtime.agent_starting()


def test_a_copy_that_was_not_ready_to_quit_is_asked_again(monkeypatch, tmp_path):
    monkeypatch.setenv("STEALTH_HOME", str(tmp_path))
    holder = []
    asked = []

    def deaf_at_first():
        asked.append(1)
        if len(asked) == 1:
            raise RuntimeError("not ready")
        holder[0].stop()

    server = start_server(on_quit=deaf_at_first)
    holder.append(server)
    runtime.write(runtime.AgentInfo(port=server.port, token=server.token, pid=1))
    assert runtime.quit_running_agent(wait=20) is True
    assert len(asked) == 2


def test_stealth_still_starts_where_files_cannot_be_locked(launches, monkeypatch):
    """Some network folders refuse every lock. That isn't another copy having the place."""
    import errno

    def no_locks(*_):
        raise OSError(errno.ENOLCK, "No locks available")

    if sys.platform == "win32":
        import msvcrt

        monkeypatch.setattr(msvcrt, "locking", no_locks)
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "flock", no_locks)
    results = []
    thread = _launch(results)
    _wait_until(lambda: launches.icons)
    launches.icons[0].stop()
    thread.join(30)
    assert results == [0] and len(launches.servers) == 1


def test_a_launch_gives_up_on_a_copy_that_never_answers(launches, monkeypatch):
    monkeypatch.setattr(agent, "STARTING_WAIT", 1.0)
    with runtime.only_agent() as mine:
        assert mine
        assert agent.run_agent() == 1
    assert launches.servers == []


@pytest.mark.parametrize("answer", [b"SSH-2.0-OpenSSH_9.6\r\n", b"HTTP/1.1 200 OK\r\n\r\n[1]"])
def test_another_program_on_a_dead_copys_port_is_not_taken_for_stealth(tmp_path, answer):
    """After a crash the runtime file stays behind, and its port can be anybody's."""
    import socket

    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(2):
            connection, _ = listener.accept()
            with connection:
                connection.recv(1024)
                connection.sendall(answer)

    threading.Thread(target=serve, daemon=True).start()
    port = listener.getsockname()[1]
    runtime.write(runtime.AgentInfo(port=port, token="gone", pid=0), tmp_path)
    assert runtime.running_agent(tmp_path) is None
    assert runtime.quit_running_agent(tmp_path, wait=1) is True
    listener.close()


def test_a_lock_file_that_cannot_be_opened_for_a_moment_is_waited_for(tmp_path, monkeypatch):
    """Two launches that both hit the same moment must not both go on without the lock."""
    import builtins

    real_open = builtins.open
    refused = []

    def busy_at_first(path, *args, **kwargs):
        if str(path).endswith(runtime.AGENT_LOCK) and len(refused) < 3:
            refused.append(1)
            raise PermissionError(13, "being used by another process")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", busy_at_first)
    monkeypatch.setattr(runtime, "OPEN_PAUSE", 0.01)
    with runtime.only_agent(tmp_path) as mine:
        assert mine and len(refused) == 3
        with runtime.only_agent(tmp_path) as second:
            assert not second  # the lock is really held: the wait led to it, not round it
