"""Photo upload to BioGrow IoT: photos only, no sensor readings.

`POST <BIOGROW_URL>/api/scans` (multipart: `file`, `captured_at`, `trigger`) with
`Authorization: Bearer <BIOGROW_TOKEN>`. Settings live in /etc/raiz/biogrow.env (see
biogrow.env.example); without that file BioGrow is disabled.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import https_client
from common import read_env_file

CONFIG_PATH = Path(os.environ.get("BIOGROW_ENV", "/etc/raiz/biogrow.env"))


@dataclass(frozen=True)
class Settings:
    url: str
    token: str

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> Settings | None:
        """The BioGrow settings, or None when BioGrow is not configured on this device."""
        if not path.exists():
            return None
        values = read_env_file(path)
        missing = [key for key in ("BIOGROW_URL", "BIOGROW_TOKEN") if key not in values]
        if missing:
            raise SystemExit(f"Missing {', '.join(missing)} in {path}")
        return cls(url=https_client.require_https(values["BIOGROW_URL"], path), token=values["BIOGROW_TOKEN"])


def upload_scan(settings: Settings, photo: Path, captured_at: str | None) -> dict[str, Any]:
    fields = {"trigger": "schedule"}
    if captured_at:
        fields["captured_at"] = captured_at
    body, content_type = https_client.multipart(fields, photo)
    return https_client.post(f"{settings.url}/api/scans", settings.token, body, content_type, "biogrow")
