from __future__ import annotations

import json
import os
import stat
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..atomic_files import atomic_write_text
from .models import (
    MCP_PROFILE_VERSION,
    MAX_MCP_PROFILES,
    MCPProfileValidationError,
    MCPServerProfile,
    normalize_discovered_tools,
    normalize_mcp_profile_name,
    utc_now_iso,
)


MAX_PROFILE_FILE_BYTES = 1 * 1024 * 1024
_UPDATE_FIELDS = frozenset(
    {
        "name",
        "enabled",
        "transport",
        "url",
        "command",
        "args",
        "cwd",
        "secret_ref",
        "clear_secret_ref",
        "secret_env_name",
        "timeout_seconds",
        "max_output_bytes",
        "allowed_tools",
    }
)
_CREATE_FIELDS = frozenset(
    {
        "name",
        "enabled",
        "transport",
        "url",
        "command",
        "args",
        "cwd",
        "secret_ref",
        "secret_env_name",
        "timeout_seconds",
        "max_output_bytes",
    }
)
_ENDPOINT_IDENTITY_FIELDS = frozenset(
    {
        "transport",
        "url",
        "command",
        "args",
        "cwd",
        "secret_ref",
        "secret_env_name",
    }
)


class MCPProfileConflictError(RuntimeError):
    """Raised when an optimistic profile revision no longer matches."""


class MCPProfileRepository:
    """A small owner-scoped JSON repository for MCP server profiles.

    The repository is synchronous because its callers may use it from worker
    threads. Every public operation holds the same process-local lock while it
    reads, validates, and atomically writes the complete state file.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()

    def list_profiles(self) -> list[MCPServerProfile]:
        with self._lock:
            return [self._copy_profile(profile) for profile in self._load()]

    def get(self, profile_id: str) -> MCPServerProfile:
        with self._lock:
            profile = self._find(self._load(), profile_id)
            return self._copy_profile(profile)

    def create(self, payload: object) -> MCPServerProfile:
        with self._lock:
            profiles = self._load()
            if len(profiles) >= MAX_MCP_PROFILES:
                raise MCPProfileValidationError("MCP profile limit has been reached")
            data = self._require_object(payload)
            unknown = set(data) - _CREATE_FIELDS
            if unknown:
                raise MCPProfileValidationError(
                    f"Unsupported MCP profile fields: {', '.join(sorted(unknown))}"
                )
            name = normalize_mcp_profile_name(data.get("name"))
            self._validate_enabled(data.get("enabled", False))
            self._ensure_name_available(profiles, name)

            now = utc_now_iso()
            profile_data = dict(data)
            profile_data.update(
                {
                    "profile_id": self._new_profile_id(profiles),
                    "name": name,
                    "enabled": bool(data.get("enabled", False)),
                    "revision": 1,
                    "created_at": now,
                    "updated_at": now,
                    "last_discovered_at": "",
                    "discovered_tools": [],
                    "allowed_tools": [],
                }
            )
            self._remove_irrelevant_endpoint_fields(profile_data)
            profile = self._validate_profile(profile_data)
            self._write(profiles + [profile])
            return self._copy_profile(profile)

    def update(
        self,
        profile_id: str,
        payload: object,
        expected_revision: int | None = None,
    ) -> MCPServerProfile:
        with self._lock:
            profiles = self._load()
            current = self._find(profiles, profile_id)
            self._check_revision(current, expected_revision)
            data = self._require_object(payload)
            unknown = set(data) - _UPDATE_FIELDS
            if unknown:
                raise MCPProfileValidationError(
                    f"Unsupported MCP profile fields: {', '.join(sorted(unknown))}"
                )
            if "clear_secret_ref" in data and not isinstance(
                data["clear_secret_ref"], bool
            ):
                raise MCPProfileValidationError("clear_secret_ref must be a boolean")
            if data.get("clear_secret_ref") and data.get("secret_ref"):
                raise MCPProfileValidationError(
                    "secret_ref cannot be set and cleared in the same update"
                )
            if "enabled" in data:
                self._validate_enabled(data["enabled"])

            current_data = current.to_storage_dict()
            updated_data = dict(current_data)
            for field in _UPDATE_FIELDS - {"clear_secret_ref"}:
                if field in data:
                    updated_data[field] = data[field]
            if data.get("clear_secret_ref", False):
                updated_data["secret_ref"] = ""
                updated_data["secret_env_name"] = ""
            self._remove_irrelevant_endpoint_fields(updated_data)

            if "name" in data:
                updated_name = normalize_mcp_profile_name(data["name"])
                self._ensure_name_available(profiles, updated_name, profile_id)
                updated_data["name"] = updated_name

            endpoint_changed = any(
                updated_data[field] != current_data[field]
                for field in _ENDPOINT_IDENTITY_FIELDS
            )
            if endpoint_changed:
                updated_data["discovered_tools"] = []
                updated_data["allowed_tools"] = []
                updated_data["last_discovered_at"] = ""

            updated_data["profile_id"] = current.profile_id
            updated_data["revision"] = current.revision + 1
            updated_data["created_at"] = current.created_at
            updated_data["updated_at"] = utc_now_iso()
            updated = self._validate_profile(updated_data)
            self._write([updated if item.profile_id == profile_id else item for item in profiles])
            return self._copy_profile(updated)

    def delete(
        self,
        profile_id: str,
        expected_revision: int | None = None,
    ) -> None:
        with self._lock:
            profiles = self._load()
            current = self._find(profiles, profile_id)
            self._check_revision(current, expected_revision)
            self._write([item for item in profiles if item.profile_id != profile_id])

    def replace_discovered_tools(
        self,
        profile_id: str,
        tools: object,
        expected_revision: int | None = None,
    ) -> MCPServerProfile:
        with self._lock:
            profiles = self._load()
            current = self._find(profiles, profile_id)
            self._check_revision(current, expected_revision)
            discovered_tools = normalize_discovered_tools(tools)
            discovered_names = {tool.name for tool in discovered_tools}
            allowed_tools = tuple(
                tool for tool in current.allowed_tools if tool.name in discovered_names
            )
            data = current.to_storage_dict()
            data["discovered_tools"] = [tool.to_dict() for tool in discovered_tools]
            data["allowed_tools"] = [tool.to_dict() for tool in allowed_tools]
            data["last_discovered_at"] = utc_now_iso()
            data["revision"] = current.revision + 1
            data["updated_at"] = utc_now_iso()
            updated = self._validate_profile(data)
            self._write([updated if item.profile_id == profile_id else item for item in profiles])
            return self._copy_profile(updated)

    def _load(self) -> list[MCPServerProfile]:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self._path, flags)
        except FileNotFoundError:
            return []
        except OSError as exc:
            if self._path.is_symlink():
                raise MCPProfileValidationError(
                    "MCP profile state must not be a symlink"
                ) from None
            raise MCPProfileValidationError("MCP profile state cannot be read") from exc
        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode):
                raise MCPProfileValidationError(
                    "MCP profile state must be a regular file"
                )
            if stat.S_IMODE(file_stat.st_mode) & 0o077:
                raise MCPProfileValidationError(
                    "MCP profile state permissions must be 0600"
                )
            content = self._read_bounded(descriptor)
            after = os.fstat(descriptor)
            if self._file_identity(file_stat) != self._file_identity(after):
                raise MCPProfileValidationError(
                    "MCP profile state changed while it was being read"
                )
        except OSError as exc:
            raise MCPProfileValidationError("MCP profile state cannot be read") from exc
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if len(content) > MAX_PROFILE_FILE_BYTES:
            raise MCPProfileValidationError("MCP profile state is too large")
        try:
            state = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MCPProfileValidationError("MCP profile state is not valid JSON") from exc
        if not isinstance(state, dict) or state.get("version") != MCP_PROFILE_VERSION:
            raise MCPProfileValidationError("MCP profile state version is unsupported")
        raw_profiles = state.get("profiles")
        if not isinstance(raw_profiles, list) or len(raw_profiles) > MAX_MCP_PROFILES:
            raise MCPProfileValidationError("MCP profile state has too many profiles")
        profiles = [self._validate_profile(item) for item in raw_profiles]
        self._reject_duplicates(profiles)
        return profiles

    def _write(self, profiles: list[MCPServerProfile]) -> None:
        state = {
            "version": MCP_PROFILE_VERSION,
            "profiles": [profile.to_storage_dict() for profile in profiles],
        }
        try:
            content = json.dumps(
                state,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ) + "\n"
        except (TypeError, ValueError) as exc:
            raise MCPProfileValidationError("MCP profile state cannot be encoded") from exc
        if len(content.encode("utf-8")) > MAX_PROFILE_FILE_BYTES:
            raise MCPProfileValidationError("MCP profile state is too large")
        atomic_write_text(self._path, content, mode=0o600)

    @staticmethod
    def _read_bounded(descriptor: int) -> bytes:
        chunks: list[bytes] = []
        remaining = MAX_PROFILE_FILE_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    @staticmethod
    def _file_identity(file_stat: os.stat_result) -> tuple[int, int, int, int]:
        return (
            file_stat.st_dev,
            file_stat.st_ino,
            file_stat.st_mtime_ns,
            file_stat.st_size,
        )

    @staticmethod
    def _require_object(payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise MCPProfileValidationError("MCP profile payload must be an object")
        return dict(payload)

    @staticmethod
    def _validate_profile(payload: object) -> MCPServerProfile:
        if isinstance(payload, dict) and not isinstance(payload.get("enabled", False), bool):
            raise MCPProfileValidationError("MCP profile enabled must be a boolean")
        try:
            return MCPServerProfile.from_dict(payload)
        except MCPProfileValidationError:
            raise
        except (TypeError, ValueError, OverflowError) as exc:
            raise MCPProfileValidationError("MCP profile is invalid") from exc

    @staticmethod
    def _find(profiles: list[MCPServerProfile], profile_id: str) -> MCPServerProfile:
        for profile in profiles:
            if profile.profile_id == profile_id:
                return profile
        raise KeyError(profile_id)

    @staticmethod
    def _check_revision(
        profile: MCPServerProfile,
        expected_revision: int | None,
    ) -> None:
        if expected_revision is not None and expected_revision != profile.revision:
            raise MCPProfileConflictError(
                f"MCP profile {profile.profile_id} revision is {profile.revision}"
            )

    @staticmethod
    def _ensure_name_available(
        profiles: list[MCPServerProfile],
        name: str,
        excluding_id: str | None = None,
    ) -> None:
        if any(profile.name == name and profile.profile_id != excluding_id for profile in profiles):
            raise MCPProfileValidationError("MCP profile name must be unique")

    @staticmethod
    def _validate_enabled(value: object) -> None:
        if not isinstance(value, bool):
            raise MCPProfileValidationError("MCP profile enabled must be a boolean")

    @staticmethod
    def _remove_irrelevant_endpoint_fields(payload: dict[str, Any]) -> None:
        transport = str(payload.get("transport") or "").strip().lower()
        if transport == "streamable_http":
            payload["command"] = ""
            payload["args"] = []
            payload["cwd"] = ""
            payload["secret_env_name"] = ""
        elif transport == "stdio":
            payload["url"] = ""

    @staticmethod
    def _new_profile_id(profiles: list[MCPServerProfile]) -> str:
        existing = {profile.profile_id for profile in profiles}
        while True:
            profile_id = f"mcp_{os.urandom(6).hex()}"
            if profile_id not in existing:
                return profile_id

    @staticmethod
    def _reject_duplicates(profiles: list[MCPServerProfile]) -> None:
        ids = [profile.profile_id for profile in profiles]
        names = [profile.name for profile in profiles]
        if len(ids) != len(set(ids)):
            raise MCPProfileValidationError("MCP profile ids must be unique")
        if len(names) != len(set(names)):
            raise MCPProfileValidationError("MCP profile names must be unique")

    @staticmethod
    def _copy_profile(profile: MCPServerProfile) -> MCPServerProfile:
        return deepcopy(profile)


__all__ = [
    "MCPProfileConflictError",
    "MCPProfileRepository",
    "MCPProfileValidationError",
]
