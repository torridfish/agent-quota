"""Shared fixtures for issue #67 round 9 regression tests."""

import base64
import json
import shutil
import time
from pathlib import Path


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, fetch):
        self.fetch = fetch

    def get(self, url, headers=None, timeout=None):
        return self.fetch(url, headers)


def remove_tree_or_link(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def write_claude(home: Path, *, access="access", refresh="refresh", expires_at=None):
    oauth = {
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": int(time.time() * 1000) + 3_600_000 if expires_at is None else expires_at,
        "scopes": ["user:inference", "user:profile"],
        "subscriptionType": "max",
    }
    (home / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": oauth}), encoding="utf-8"
    )


def jwt(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def write_codex(home: Path, *, access="access", refresh="refresh", id_token="id"):
    (home / "auth.json").write_text(
        json.dumps({"tokens": {
            "access_token": access,
            "refresh_token": refresh,
            "id_token": id_token,
            "account_id": "acc-r9",
        }}),
        encoding="utf-8",
    )
