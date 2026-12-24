"""The one place Stealth makes a TLS context.

Antivirus such as Norton's Web/Mail Shield, Avast and many work networks inspect HTTPS and email
by re-signing every certificate with their own root, which they add to the operating system's
trust store. A bundled list of public roots (certifi) doesn't include it, so connections fail.

`truststore` asks the operating system to verify each certificate the way browsers do (Windows
CryptoAPI, macOS Security framework, the system store on Linux), so anything the person's own
browser trusts, Stealth trusts too, and nothing else. Hostnames are still checked.
"""

from __future__ import annotations

import ssl
from typing import Any


def context() -> ssl.SSLContext:
    """A client context that verifies certificates against the operating system's trust store."""
    try:
        import truststore
    except ImportError:  # pragma: no cover - a dependency; the stdlib default is the fallback
        return ssl.create_default_context()
    ctx: ssl.SSLContext = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def presented_issuer(
    host: str, port: int, timeout: float = 10, address: str | None = None
) -> str | None:
    """Who signed the certificate this server presents, without trusting it. Diagnosis only.

    Used after verification has already failed, to tell the person *why*: if their antivirus
    signed it, the fix is in the antivirus. Nothing is sent over this connection.

    `address` is where to connect, for a caller that has already decided which address it may
    talk to: the name is then only what the server is asked for, and isn't looked up again.
    """
    import socket

    from cryptography import x509
    from cryptography.x509.oid import NameOID

    probe = ssl.create_default_context()
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE
    try:
        with (
            socket.create_connection((address or host, port), timeout=timeout) as raw,
            probe.wrap_socket(raw, server_hostname=host) as sock,
        ):
            der = sock.getpeercert(binary_form=True)
        if not der:
            return None
        names = x509.load_der_x509_certificate(der).issuer
        parts = names.get_attributes_for_oid(
            NameOID.ORGANIZATION_NAME
        ) or names.get_attributes_for_oid(NameOID.COMMON_NAME)
        return str(parts[0].value) if parts else None
    except Exception:  # any server can be asked this, and may answer with anything at all
        return None


# Names that appear in the issuer when antivirus re-signs a connection, and what to call it.
ANTIVIRUS = {
    "norton": "Norton",
    "avast": "Avast",
    "avg": "AVG",
    "kaspersky": "Kaspersky",
    "eset": "ESET",
    "bitdefender": "Bitdefender",
    "mcafee": "McAfee",
}


def antivirus_named(issuer: str | None) -> str | None:
    lowered = (issuer or "").lower()
    return next((name for key, name in ANTIVIRUS.items() if key in lowered), None)


# Products sold under another name that put their maker's name on the certificate. The person
# knows the name on the box, and may never have heard that they have the other.
ALSO_SOLD_AS = {"Norton": "Norton, or BT Cyber Threat Protect"}


def known_as(product: str) -> str:
    return ALSO_SOLD_AS.get(product, product)


def _verification_failure(exc: BaseException | None) -> ssl.SSLCertVerificationError | None:
    """The certificate failure inside `exc`, if there is one. urllib hands it over wrapped."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return exc
        seen.add(id(exc))
        reason = getattr(exc, "reason", None)
        exc = reason if isinstance(reason, BaseException) else exc.__cause__ or exc.__context__
    return None


def refused(exc: BaseException | None) -> bool:
    """Whether a connection failed because the certificate it was shown couldn't be trusted.

    That is a different thing from no connection, and "check your internet connection" is the
    wrong advice for it.
    """
    return _verification_failure(exc) is not None


# Why a certificate failed, where the checker says. Windows gives CERT_E_UNTRUSTEDROOT,
# CERT_E_CHAINING or CERT_E_UNTRUSTEDCA; OpenSSL gives 18 to 21 (self-signed, or no issuer found).
_WINDOWS_UNKNOWN_SIGNER = {0x800B0109, 0x800B010A, 0x800B0112}
_OPENSSL_UNKNOWN_SIGNER = {18, 19, 20, 21}


def unknown_signer(exc: BaseException | None) -> bool | None:
    """Whether the certificate failed because nobody this computer trusts signed it.

    False for a certificate that is out of date or made out to another name: that is the
    site's own fault, whoever passed it on. None where the checker doesn't say.
    """
    failure = _verification_failure(exc)
    code = getattr(failure, "verify_code", None)
    if not isinstance(code, int) or code == 0:
        return None
    code &= 0xFFFFFFFF
    if code < 100:
        return code in _OPENSSL_UNKNOWN_SIGNER
    if code & 0xFFFF0000 == 0x800B0000:
        return code in _WINDOWS_UNKNOWN_SIGNER
    return None


PROBE_TIMEOUT = 3.0  # this only chooses the words of a message, so it mustn't hold things up


def blocked(
    where: str,
    host: str,
    port: int = 443,
    *,
    exc: BaseException | None = None,
    address: str | None = None,
    browse: str | None = None,
    direct: bool = True,
    issuer: Any = None,
) -> tuple[str, str]:
    """What to tell the person when `host` showed a certificate that couldn't be trusted.

    Gives the message and its hint. `where` is what to call the place: "GitHub", or the site's
    name. `browse` is an address the person can open in a browser to see whose fault it is.
    `direct` is False where Stealth's own connection went through a proxy, so there is no
    looking at who signed the certificate. Stealth has already stopped, and stays stopped:
    this only explains, and never raises.
    """
    product = None
    if direct and unknown_signer(exc) is not False:
        try:
            look = issuer or presented_issuer
            product = antivirus_named(look(host, port, timeout=PROBE_TIMEOUT, address=address))
        except Exception:
            product = None
    checking = (
        f" Open {browse} in your web browser: if the browser warns you too, the trouble is "
        "with the site or your network, not Stealth."
        if browse
        else ""
    )
    if product:
        return (
            f"Your antivirus ({known_as(product)}) is blocking Stealth's connection to {where}.",
            "It gave Stealth a certificate that this computer doesn't trust, which it does when "
            "it can't vouch for a connection. Stealth stopped, and nothing was sent over that "
            f"connection.{checking}",
        )
    return (
        f"Stealth couldn't confirm it was really talking to {where}, so it stopped.",
        "The certificate it was shown didn't pass this computer's checks: it may be out of "
        "date, made out to another name, or signed by someone this computer doesn't trust. "
        "The site itself, antivirus web scanning or the network you're on can each cause that. "
        f"Nothing was sent over that connection.{checking}",
    )
