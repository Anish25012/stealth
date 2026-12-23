"""Sign a release's SHA256SUMS. Runs in CI with the update key in UPDATE_SIGNING_KEY.

    python tools/sign_checksums.py ARTIFACTS_DIR

Checks that SHA256SUMS lists exactly the files in ARTIFACTS_DIR, as they are now, before signing it.
Writes ARTIFACTS_DIR/SHA256SUMS.sig, then checks it the way the app will before installing an
update, so a wrong key or a missing Windows installer fails the release instead of publishing one
that no copy of Stealth would accept.

This runs next to the key, so CI installs only `tools/sign-requirements.txt`, not the whole app.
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
    key = os.environ.get("UPDATE_SIGNING_KEY", "")
    if not key:
        print("UPDATE_SIGNING_KEY isn't set.", file=sys.stderr)
        return 2
    folder = Path(sys.argv[1])
    sums = (folder / app_update.SUMS).read_bytes()
    try:
        listed = app_update.parse_sums(sums)
        if set(listed) != {p.name for p in folder.iterdir()} - {app_update.SUMS}:
            raise app_update.UpdateError("SHA256SUMS doesn't list exactly the files to release.")
        for name, checksum in listed.items():
            app_update._check_file(folder / name, checksum)
        signature = signing.sign(sums, key)
        app_update.expected_checksum(__version__, sums, signature.encode("ascii"))
    except StealthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    (folder / app_update.SIGNATURE).write_text(signature + "\n", "ascii")
    print(f"Signed the checksums for Stealth {__version__}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
