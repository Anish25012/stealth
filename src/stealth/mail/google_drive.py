"""Stealth's own hidden folder in the person's Google Drive, for encrypted backups.

Only the `appDataFolder` space, under the `drive.appdata` permission: Stealth can't see or change
any of the person's own files, and they can't see these (Google Drive's Settings, Manage apps,
shows the space used, and can delete it). Every file is already encrypted before it gets here.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from stealth.core.errors import MailAuthError, MailConnectionError
from stealth.mail import google_oauth
from stealth.mail.gmail_api import GmailSession

FILES = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "appDataFolder"

HttpFull = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


@dataclass(frozen=True)
class StoredFile:
    id: str
    name: str
    created: datetime
    size: int


def not_allowed() -> MailAuthError:
    return MailAuthError(
        "Stealth isn't allowed to keep backups in your Google Drive.",
        hint="Sign in with Google again (Settings, then Email) and leave the Google Drive box "
        "ticked. Stealth can only see its own backup folder, not your files.",
    )


class Drive:
    def __init__(
        self, session: GmailSession, http: HttpFull = google_oauth.https_request_with_headers
    ) -> None:
        self.session = session
        self.http = http

    def _send(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], bytes]:
        for attempt in (1, 2):
            sent = {"Authorization": f"Bearer {self.session.access_token()}", **(headers or {})}
            status, found, raw = self.http(method, url, sent, body)
            if status == 401 and attempt == 1:
                self.session.expired()
                continue
            if 200 <= status < 300:
                return found, raw
            if status in (401, 403):
                raise not_allowed()
            raise MailConnectionError(
                "Google Drive had a problem.", hint=f"Stealth will try again later ({status})."
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def _json(self, raw: bytes) -> dict[str, Any]:
        try:
            parsed = json.loads(raw or b"{}")
        except ValueError:
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    def upload(self, name: str, data: bytes) -> str:
        """Save a file in the app folder. A resumable upload, so a large one isn't refused."""
        metadata = json.dumps({"name": name, "parents": [FOLDER]}).encode()
        found, _ = self._send(
            "POST",
            f"{UPLOAD}?uploadType=resumable",
            metadata,
            {
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "application/octet-stream",
                "X-Upload-Content-Length": str(len(data)),
            },
        )
        location = found.get("location", "")
        if not location.startswith(UPLOAD):
            raise MailConnectionError("Google Drive didn't accept the backup.", hint="Try later.")
        _, raw = self._send("PUT", location, data, {"Content-Type": "application/octet-stream"})
        return str(self._json(raw).get("id", ""))

    def files(self, prefix: str = "") -> list[StoredFile]:
        """Files in the app folder whose names start with `prefix`, newest first."""
        files: list[StoredFile] = []
        page = ""
        while True:
            params = {
                "spaces": FOLDER,
                "fields": "nextPageToken,files(id,name,createdTime,size)",
                "orderBy": "createdTime desc",
                "pageSize": "100",
            }
            if page:
                params["pageToken"] = page
            _, raw = self._send("GET", f"{FILES}?{urllib.parse.urlencode(params)}")
            listing = self._json(raw)
            for item in listing.get("files", []):
                name = str(item.get("name", ""))
                if not name.startswith(prefix):
                    continue
                created = str(item.get("createdTime", "1970-01-01T00:00:00Z"))
                files.append(
                    StoredFile(
                        id=str(item["id"]),
                        name=name,
                        created=datetime.fromisoformat(created.replace("Z", "+00:00")),
                        size=int(item.get("size", 0)),
                    )
                )
            page = str(listing.get("nextPageToken", ""))
            if not page:
                break
        return sorted(files, key=lambda f: f.created, reverse=True)

    def download(self, file_id: str) -> bytes:
        _, raw = self._send("GET", f"{FILES}/{urllib.parse.quote(file_id)}?alt=media")
        return raw

    def delete(self, file_id: str) -> None:
        self._send("DELETE", f"{FILES}/{urllib.parse.quote(file_id)}")
