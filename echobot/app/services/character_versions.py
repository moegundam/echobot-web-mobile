"""One private immutable file per explicit snapshot, isolated by runtime and role."""
from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...atomic_files import atomic_write_text
from ...naming import normalize_name_token
from ..schemas import CharacterPackageCharacterModel


_VERSION = re.compile(r"[0-9]{20}-[a-f0-9]{32}")


def _metadata(version_id: str) -> dict[str, str]:
    created = datetime.strptime(version_id[:20], "%Y%m%d%H%M%S%f").replace(tzinfo=UTC)
    return {"id": version_id, "created_at": created.isoformat(timespec="microseconds")}


class CharacterVersionStore:
    def __init__(self, storage_root: Path) -> None:
        self.root = Path(storage_root) / "character_versions"

    def _directory(self, role: str) -> Path:
        if not role or normalize_name_token(role) != role or len(role) > 80:
            raise ValueError("Invalid role name")
        directory = self.root / role
        if self.root.is_symlink() or directory.is_symlink():
            raise ValueError("Invalid version directory")
        return directory

    def snapshot(self, role_name: str, character: dict[str, Any]) -> dict[str, str]:
        directory = self._directory(role_name)
        # The package character schema excludes runtime credentials, even from nested maps.
        draft = CharacterPackageCharacterModel.model_validate({**character, "name": role_name})
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        version_id = f"{stamp}-{uuid.uuid4().hex}"
        atomic_write_text(directory / f"{version_id}.json", draft.model_dump_json(), mode=0o600)
        return _metadata(version_id)

    def list(self, role_name: str) -> list[dict[str, str]]:
        directory = self._directory(role_name)
        ids = sorted(
            path.stem for path in directory.glob("*.json")
            if _VERSION.fullmatch(path.stem) and not path.is_symlink() and path.is_file()
        )
        return [_metadata(version_id) for version_id in reversed(ids)]

    def get(self, role_name: str, version_id: str) -> dict[str, Any] | None:
        if not _VERSION.fullmatch(version_id):
            return None
        path = self._directory(role_name) / f"{version_id}.json"
        if path.is_symlink() or not path.is_file():
            return None
        draft = CharacterPackageCharacterModel.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if draft.name != role_name:
            raise ValueError("Invalid version owner")
        return {**_metadata(version_id), "character": draft.model_dump(mode="json")}
