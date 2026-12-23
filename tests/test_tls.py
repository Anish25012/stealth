"""Every TLS connection verifies against the operating system's trust store.

HTTPS-inspecting antivirus (Norton, Avast) adds its own root there; a bundled certifi list
doesn't have it, which broke update checks on machines running it.
"""

import ssl
import urllib.request

from stealth.core import tls
from stealth.custom import policy_fetch
from stealth.registry import updater


def test_the_context_is_the_operating_systems_and_still_strict():
    ctx = tls.context()
    assert type(ctx).__module__.startswith("truststore")
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_downloads_use_it(monkeypatch):
    seen = []

    class Answer:
        status = 200
        headers = type("H", (), {"get_content_charset": staticmethod(lambda: "utf-8")})()

        def read(self, n):
            return b"ok"

        def geturl(self):
            return "https://example.test/x"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(request, timeout, context=None):
        seen.append(context)
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    updater.fetch_bytes("https://example.test/x")
    assert seen and type(seen[0]).__module__.startswith("truststore")


def test_reading_a_companys_website_uses_it(monkeypatch):
    # The website reader dials the address it checked, so it doesn't go through urlopen. This
    # runs its real request step and records the context that wraps the connection.
    import socket

    wrapped = []

    class Sock:
        def sendall(self, data):
            pass

        def makefile(self, *a, **k):
            import io

            return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

        def close(self):
            pass

    def wrap(self, raw, server_hostname=None, **kwargs):
        wrapped.append((self, server_hostname))
        return Sock()

    monkeypatch.setattr(policy_fetch, "_addresses", lambda host, port=443: ["93.184.216.34"])
    monkeypatch.setattr(socket, "create_connection", lambda address, timeout=None: object())
    monkeypatch.setattr(type(tls.context()), "wrap_socket", wrap)
    assert policy_fetch.http_get("https://example.test/x").text == "ok"
    ((context, name),) = wrapped
    assert type(context).__module__.startswith("truststore")
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert name == "example.test"


def test_mail_uses_it(monkeypatch):
    import smtplib

    from stealth.mail.smtp_imap import SmtpTransport
    from stealth.profiles.models import MailAccount

    contexts = []
    monkeypatch.setattr(
        smtplib, "SMTP_SSL", lambda *a, context=None, **k: contexts.append(context) or object()
    )
    account = MailAccount("smtp", "a@b.test", "smtp.b.test", 465, "ssl")
    SmtpTransport(account, "pw")._connect()
    assert type(contexts[0]).__module__.startswith("truststore")


# Naming the antivirus when it blocks a mail connection --------------------------------------


def test_a_certificate_signed_by_norton_names_norton_and_the_setting():
    import ssl

    from stealth.mail import smtp_imap

    def norton(host, port):
        return "Norton Web/Mail Shield"

    error = smtp_imap._network_error(
        "imap.gmail.com", ssl.SSLCertVerificationError("untrusted root"), 993, issuer=norton
    )
    # BT Cyber Threat Protect is Norton under another name, and signs as Norton: someone who
    # has it has never heard that they have Norton.
    assert error.message == (
        "Your antivirus (Norton, or BT Cyber Threat Protect) is blocking Stealth's connection "
        "to imap.gmail.com."
    )
    assert "Settings, Antivirus, Email Protection" in error.hint


def test_an_unknown_issuer_keeps_the_general_message():
    import ssl

    from stealth.mail import smtp_imap

    error = smtp_imap._network_error(
        "imap.gmail.com", ssl.SSLCertVerificationError("x"), 993, issuer=lambda h, p: None
    )
    assert error.message.startswith("Stealth couldn't confirm it was really talking to")
    assert tls.antivirus_named("Avast Web/Mail Shield Root") == "Avast"
    assert tls.antivirus_named("Google Trust Services") is None


# Naming the antivirus when it blocks a website, an update check or an update -----------------

UNTRUSTED = ssl.SSLCertVerificationError("terminated in a root certificate which is not trusted")


def _norton(host, port, **_):
    return "Norton Web/Mail Shield"


def test_a_refused_certificate_is_told_from_no_connection():
    import urllib.error

    assert tls.refused(UNTRUSTED)
    assert tls.refused(urllib.error.URLError(UNTRUSTED))  # how urllib hands it over
    wrapped = OSError("save failed")
    wrapped.__cause__ = urllib.error.URLError(UNTRUSTED)
    assert tls.refused(wrapped)
    assert not tls.refused(urllib.error.URLError(OSError("no route to host")))
    assert not tls.refused(TimeoutError())
    assert not tls.refused(ssl.SSLError("handshake failure"))


def test_a_refusal_names_the_antivirus_and_says_nothing_was_sent():
    message, hint = tls.blocked("GitHub", "api.github.com", issuer=_norton)
    assert message == (
        "Your antivirus (Norton, or BT Cyber Threat Protect) is blocking Stealth's connection "
        "to GitHub."
    )
    assert "othing was sent" in hint and "https://api.github.com" in hint
    message, hint = tls.blocked("acme.test", "acme.test", issuer=lambda *a, **k: "Avast Web Shield")
    assert message == "Your antivirus (Avast) is blocking Stealth's connection to acme.test."


def test_a_refusal_nobody_can_be_named_for_still_says_what_happened():
    message, hint = tls.blocked("acme.test", "acme.test", issuer=lambda *a, **k: None)
    assert message == "Stealth couldn't confirm it was really talking to acme.test, so it stopped."
    assert "ntivirus" in hint and "othing was sent" in hint
    assert "internet connection" not in hint  # the connection is fine: that advice misleads


def _refusing(monkeypatch):
    import urllib.error

    def refuse(*_, **__):
        raise urllib.error.URLError(UNTRUSTED)

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(tls, "presented_issuer", _norton)


def test_an_update_check_the_antivirus_blocks_says_so(monkeypatch, tmp_path):
    import pytest

    from stealth.core.errors import StealthError
    from stealth_app import updates

    _refusing(monkeypatch)
    with pytest.raises(StealthError) as err:
        updater.fetch_bytes(updater.LIST_URL)
    assert "Norton, or BT Cyber Threat Protect" in err.value.message
    assert "GitHub" in err.value.message and "internet connection" not in (err.value.hint or "")
    # What Settings then shows under "Last checked".
    result = updates.check(home=tmp_path)
    assert not result.ok
    assert result.state.result == (
        "Couldn't check: Your antivirus (Norton, or BT Cyber Threat Protect) is blocking "
        "Stealth's connection to GitHub."
    )


def test_an_update_check_with_no_connection_still_says_that(monkeypatch):
    import urllib.error

    import pytest

    from stealth.core.errors import StealthError

    def unreachable(*_, **__):
        raise urllib.error.URLError(OSError("no route to host"))

    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    monkeypatch.setattr(tls, "presented_issuer", _norton)  # never asked: nothing was refused
    with pytest.raises(StealthError, match="Couldn't reach GitHub") as err:
        updater.fetch_bytes(updater.LIST_URL)
    assert "internet connection" in err.value.hint


def test_a_website_the_antivirus_blocks_says_so_and_looks_only_where_it_was_allowed(monkeypatch):
    import pytest

    from stealth.core.errors import StealthError

    public = "93.184.216.34"
    monkeypatch.setattr(policy_fetch, "_addresses", lambda host, port=443: [public])
    looked = []

    def send(host, port, addresses, target):
        raise UNTRUSTED

    def issuer(host, port, **where):
        looked.append((host, port, where))
        return "Norton Web/Mail Shield"

    monkeypatch.setattr(policy_fetch, "_send", send)
    monkeypatch.setattr(tls, "presented_issuer", issuer)
    with pytest.raises(StealthError) as err:
        policy_fetch.http_get("https://company.test/privacy")
    assert err.value.message == (
        "Your antivirus (Norton, or BT Cyber Threat Protect) is blocking Stealth's connection "
        "to company.test."
    )
    assert "internet connection" not in err.value.hint
    # The look at who signed it goes to the address that was checked as public, never to
    # wherever the name points by then.
    assert looked == [("company.test", 443, {"address": public})]


def test_the_look_at_who_signed_it_goes_to_the_address_it_is_given(monkeypatch):
    import socket

    went = []

    def connect(where, timeout=None):
        went.append(where)
        raise OSError("stop here")

    monkeypatch.setattr(socket, "create_connection", connect)
    assert tls.presented_issuer("company.test", 443, address="93.184.216.34") is None
    assert tls.presented_issuer("company.test", 443) is None
    assert went == [("93.184.216.34", 443), ("company.test", 443)]
