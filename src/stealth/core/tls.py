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
    except (OSError, ssl.SSLError):
        return None
    if not der:
        return None
    names = x509.load_der_x509_certificate(der).issuer
    parts = names.get_attributes_for_oid(NameOID.ORGANIZATION_NAME) or names.get_attributes_for_oid(
        NameOID.COMMON_NAME
    )
    return str(parts[0].value) if parts else None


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


def refused(exc: BaseException | None) -> bool:
    """Whether a connection failed because the certificate it was shown couldn't be trusted.

    That is a different thing from no connection, and "check your internet connection" is the
    wrong advice for it. urllib hands the failure over wrapped, so the wrappers are looked through.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        seen.add(id(exc))
        reason = getattr(exc, "reason", None)
        exc = reason if isinstance(reason, BaseException) else exc.__cause__ or exc.__context__
    return False


def blocked(
    where: str, host: str, port: int = 443, address: str | None = None, issuer: Any = None
) -> tuple[str, str]:
    """What to tell the person when `host` showed a certificate that couldn't be trusted.

    Gives the message and its hint. `where` is what to call the place: "GitHub", or the site's
    name. Stealth has already stopped, and stays stopped: this only explains.
    """
    look = issuer or presented_issuer
    product = antivirus_named(look(host, port, address=address))
    checking = (
        f"Open https://{host} in your web browser: if the browser warns you too, the trouble "
        "is with the site or your network, not Stealth."
    )
    if product:
        return (
            f"Your antivirus ({known_as(product)}) is blocking Stealth's connection to {where}.",
            "It gave Stealth a certificate that Windows doesn't trust, which it does when it "
            f"can't vouch for a connection. Stealth stopped. Nothing was sent. {checking}",
        )
    return (
        f"Stealth couldn't confirm it was really talking to {where}, so it stopped.",
        "The certificate it was shown isn't one this computer trusts. Antivirus web scanning, "
        f"or a network that inspects connections, is the usual cause. Nothing was sent. {checking}",
    )
