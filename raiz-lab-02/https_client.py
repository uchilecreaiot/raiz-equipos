"""Minimal HTTPS client shared by the Rouze and BioGrow uploads (standard library only).

Errors are mapped to three exceptions, so callers decide what to do with the queued item:

- AuthError (401, 403): the key or token was refused; stop and keep everything queued.
- RejectedError (400, 413, 415, 422): the server will never accept this payload; set it aside.
- TransientError (network, timeout, TLS, 429, 5xx): keep it queued and retry on the next run.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from common import FIRMWARE

TIMEOUT_SECONDS = 60
REJECTED_STATUSES = {400, 413, 415, 422}
AUTH_STATUSES = {401, 403}


class RejectedError(Exception):
    """The server refused the payload; sending it again will not help."""


class AuthError(Exception):
    """The credentials were refused."""


class TransientError(Exception):
    """Network failure, timeout, 429 or 5xx: try again later."""


def require_https(url: str, source: Path) -> str:
    """Return the URL without a trailing slash, or stop if it is not https://."""
    if not url.startswith("https://"):
        raise SystemExit(f"{url!r} in {source} must start with https://")
    return url.rstrip("/")


def post(url: str, token: str, body: bytes, content_type: str, client: str) -> dict[str, Any]:
    """POST `body` with a bearer token and return the JSON response (empty dict if none)."""
    # Every URL comes from a settings file checked by require_https.
    request = urllib.request.Request(  # noqa: S310
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
            "User-Agent": f"{FIRMWARE} (+{client})",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            text = response.read().decode()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        if error.code in AUTH_STATUSES:
            raise AuthError(f"{client}: HTTP {error.code}, check the key") from None
        if error.code in REJECTED_STATUSES:
            raise RejectedError(f"{client}: HTTP {error.code}: {detail}") from None
        raise TransientError(f"{client}: HTTP {error.code}") from None
    except OSError as error:  # URLError, timeouts and TLS errors are all OSError
        raise TransientError(f"{client}: {error}") from error
    return json.loads(text) if text.strip().startswith("{") else {}


def multipart(fields: dict[str, str], photo: Path) -> tuple[bytes, str]:
    """Encode `fields` plus the JPEG `photo` (as `file`). Returns the body and its content type."""
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{photo.name}"\r\n'
        "Content-Type: image/jpeg\r\n\r\n".encode()
    )
    parts.append(photo.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"
