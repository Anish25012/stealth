"""Sign a release's SHA256SUMS. Runs in CI with the broker list's key in BROKER_LIST_KEY.

    python tools/sign_checksums.py ARTIFACTS_DIR

Writes ARTIFACTS_DIR/SHA256SUMS.sig, then checks it the way the app will before installing an
update, so a wrong key or a missing Windows installer fails the release instead of publishing one
that no copy of Stealth would accept.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from stealth import __version__
from stealth.core.errors import StealthError
from stealth.registry import signing
from stealth_app import app_update


def main() -> int:
    key = os.environ.get("BROKER_LIST_KEY", "")
    if not key:
        print("BROKER_LIST_KEY isn't set.", file=sys.stderr)
        return 2
    folder = Path(sys.argv[1])
    sums = (folder / app_update.SUMS).read_bytes()
    signature = signing.sign(sums, key)
    try:
        app_update.expected_checksum(__version__, sums, signature.encode("ascii"))
    except StealthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    (folder / app_update.SIGNATURE).write_text(signature + "\n", "ascii")
    print(f"Signed the checksums for Stealth {__version__}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
