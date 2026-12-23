"""Sign the broker list for publishing. Runs in CI with the key in BROKER_LIST_SIGNING_KEY.

    python tools/sign_broker_list.py OUT_DIR

Writes the list (the exact bytes from the package) and its signature to OUT_DIR, under the names
the app downloads them by, then checks the signature against the public key built into the app,
so a mismatched secret fails the job instead of publishing a list every copy of Stealth would
refuse.

This runs next to the key, so CI installs only `tools/sign-list-requirements.txt`, not the app.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from stealth.registry import signing, updater
from stealth.registry.loader import validate

SOURCE = Path(__file__).resolve().parents[1] / "src/stealth/registry/data/brokers.json"


def main() -> int:
    key = os.environ.get("BROKER_LIST_SIGNING_KEY", "")
    if not key:
        print("BROKER_LIST_SIGNING_KEY isn't set.", file=sys.stderr)
        return 2
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    data = SOURCE.read_bytes()
    document = json.loads(data)  # the very bytes that get signed, not another copy of the list
    validate(document, "the repository")
    signature = signing.sign(data, key)
    if not signing.verify(data, signature, signing.BROKER_LIST_PUBLIC_KEY):
        print("The key doesn't match the broker-list public key in signing.py.", file=sys.stderr)
        return 1
    name = updater.LIST_URL.rsplit("/", 1)[-1]
    (out / name).write_bytes(data)
    (out / f"{name}.sig").write_text(signature + "\n", "ascii")
    print(f"Signed broker list version {document['version']} as {name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
