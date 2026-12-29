"""Durable storage engine for runtime-model domain repositories."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

from .runtime_model_store_fields import (
    DEFAULT_ACTIVE_PROFILE_ID,
    DEFAULT_PROFILE_IDS,
    MAX_PROFILE_COUNT,
    _apply_secret_updates,
    _clean_label,
    _coerce_active_id,
    _fsync_directory,
    _inject_effective_secrets,
    _merge_item,
    _next_id,
    _normalize_id,
    _normalize_item_updates,
    _now_iso,
    _snapshot_file,
    _strip_secret_section,
)


class _DomainStore:
    def __init__(
        self,
        *,
        path: Path,
        secret_path: Path | None,
        active_key: str,
        collection_key: str,
        default_item,
        project_legacy,
        seed_state,
        seed_secrets,
        secret_sections: tuple[str, ...],
        secret_env_names: dict[str, str],
    ) -> None:
        self._path = path
        self._secret_path = secret_path
        self._transaction_path = path.with_name(f".{path.name}.transaction")
        self._active_key = active_key
        self._collection_key = collection_key
        self._default_item = default_item
        self._project_legacy = project_legacy
        self._seed_state = seed_state
        self._seed_secrets = seed_secrets
        self._secret_sections = secret_sections
        self._secret_env_names = secret_env_names
        self._lock = threading.Lock()

    def list_legacy_payload(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked()
            return self._legacy_payload_from_state(state, secrets)

    def legacy_profile(self, item_id: str, *, include_secrets: bool = False) -> dict[str, Any]:
        normalized_id = _normalize_id(item_id)
        with self._lock:
            state = self._load_state_unlocked()
            item = self._require_item(state, normalized_id)
            secrets = self._load_secrets_unlocked()
            return self._legacy_profile_from_item(
                item,
                secrets,
                include_secrets=include_secrets,
            )

    def active_legacy_profile(self, *, include_secrets: bool = False) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked()
            item = self._require_item(state, state[self._active_key])
            return self._legacy_profile_from_item(
                item,
                secrets,
                include_secrets=include_secrets,
            )

    def create(self, *, name: str, source_id: str | None = None) -> dict[str, Any]:
        normalized_name = _clean_label(name)
        with self._lock:
            state = self._load_state_unlocked()
            if len(state[self._collection_key]) >= MAX_PROFILE_COUNT:
                raise ValueError(f"Model profile limit reached: {MAX_PROFILE_COUNT}")
            if source_id:
                source_item = deepcopy(self._require_item(state, _normalize_id(source_id)))
                item = source_item
            else:
                item = self._default_item("")
            item_id = _next_id(normalized_name, state[self._collection_key])
            item["id"] = item_id
            item["name"] = normalized_name
            item["updated_at"] = _now_iso()
            state[self._collection_key][item_id] = item
            self._save_state_unlocked(state)
            return self._public_item(item, self._load_secrets_unlocked())

    def update(self, item_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        normalized_id = _normalize_id(item_id)
        with self._lock:
            state = self._load_state_unlocked()
            item = self._require_item(state, normalized_id)
            secrets = self._load_secrets_unlocked()
            normalized_updates = _normalize_item_updates(updates, self._secret_sections)
            if "name" in normalized_updates:
                item["name"] = normalized_updates["name"]
            for key, value in normalized_updates.items():
                if key in {"name", "secrets"}:
                    continue
                if isinstance(value, dict) and isinstance(item.get(key), dict):
                    item[key].update(value)
                else:
                    item[key] = value
            _apply_secret_updates(secrets, normalized_id, normalized_updates.get("secrets", {}))
            item["updated_at"] = _now_iso()
            self._save_state_and_secrets_unlocked(state, secrets)
            return self._public_item(item, secrets)

    def activate(self, item_id: str) -> dict[str, Any]:
        normalized_id = _normalize_id(item_id)
        with self._lock:
            state = self._load_state_unlocked()
            item = self._require_item(state, normalized_id)
            state[self._active_key] = normalized_id
            item["updated_at"] = _now_iso()
            self._save_state_unlocked(state)
            return self._public_item(item, self._load_secrets_unlocked())

    def delete(self, item_id: str) -> None:
        normalized_id = _normalize_id(item_id)
        with self._lock:
            state = self._load_state_unlocked()
            self._require_item(state, normalized_id)
            if normalized_id == state[self._active_key]:
                raise ValueError("Active model profile cannot be deleted")
            if len(state[self._collection_key]) <= 1:
                raise ValueError("Last model profile cannot be deleted")
            state[self._collection_key].pop(normalized_id, None)
            secrets = self._load_secrets_unlocked()
            secrets.setdefault("profiles", {}).pop(normalized_id, None)
            self._save_state_and_secrets_unlocked(state, secrets)

    def _load_state_unlocked(self) -> dict[str, Any]:
        self._recover_transaction_unlocked()
        if not self._path.exists():
            state = self._default_state()
            self._save_state_unlocked(state)
            return state
        payload = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Runtime model store must contain a JSON object")
        state = self._empty_state()
        raw_items = payload.get(self._collection_key, {})
        if isinstance(raw_items, dict):
            for raw_id, raw_item in raw_items.items():
                if not isinstance(raw_item, dict):
                    continue
                try:
                    item_id = _normalize_id(raw_id)
                except ValueError:
                    continue
                state[self._collection_key][item_id] = _merge_item(
                    self._default_item(item_id),
                    raw_item,
                )
        if not state[self._collection_key]:
            state = self._default_state()
        state[self._active_key] = _coerce_active_id(
            payload.get(self._active_key),
            state[self._collection_key],
        )
        return state

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        self._atomic_write_json_unlocked(self._path, state)

    def _load_secrets_unlocked(self) -> dict[str, Any]:
        self._recover_transaction_unlocked()
        if self._secret_path is None or not self._secret_path.exists():
            secrets = self._seed_secrets()
            return secrets if isinstance(secrets, dict) else {"profiles": {}}
        payload = json.loads(self._secret_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Runtime model secret store must contain a JSON object")
        profiles = payload.get("profiles", {})
        return {"profiles": profiles if isinstance(profiles, dict) else {}}

    def _save_secrets_unlocked(self, secrets: dict[str, Any]) -> None:
        if self._secret_path is None:
            return
        self._atomic_write_json_unlocked(self._secret_path, secrets)

    def _save_state_and_secrets_unlocked(
        self,
        state: dict[str, Any],
        secrets: dict[str, Any],
    ) -> None:
        if self._secret_path is None:
            self._save_state_unlocked(state)
            return

        state_snapshot = _snapshot_file(self._path)
        secret_snapshot = _snapshot_file(self._secret_path)
        self._atomic_write_json_unlocked(
            self._transaction_path,
            {
                "version": 1,
                "state": state,
                "secrets": secrets,
            },
        )
        try:
            self._save_secrets_unlocked(secrets)
            self._save_state_unlocked(state)
        except Exception:
            rollback_errors: list[Exception] = []
            for path, snapshot in (
                (self._secret_path, secret_snapshot),
                (self._path, state_snapshot),
            ):
                try:
                    self._restore_snapshot_unlocked(path, snapshot)
                except Exception as rollback_error:
                    rollback_errors.append(rollback_error)
            if not rollback_errors:
                try:
                    self._clear_transaction_unlocked()
                except OSError as rollback_error:
                    rollback_errors.append(rollback_error)
            if rollback_errors:
                raise RuntimeError(
                    "Runtime model store update failed and rollback was incomplete"
                ) from rollback_errors[0]
            raise
        self._clear_transaction_unlocked()

    def _recover_transaction_unlocked(self) -> None:
        if self._secret_path is None or not self._transaction_path.exists():
            return
        try:
            transaction = json.loads(
                self._transaction_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("Runtime model transaction journal is invalid") from exc
        state = transaction.get("state") if isinstance(transaction, dict) else None
        secrets = transaction.get("secrets") if isinstance(transaction, dict) else None
        if (
            not isinstance(transaction, dict)
            or transaction.get("version") != 1
            or not isinstance(state, dict)
            or not isinstance(secrets, dict)
        ):
            raise ValueError("Runtime model transaction journal is invalid")
        self._save_secrets_unlocked(secrets)
        self._save_state_unlocked(state)
        self._clear_transaction_unlocked()

    def _clear_transaction_unlocked(self) -> None:
        self._transaction_path.unlink(missing_ok=True)
        _fsync_directory(self._transaction_path.parent)

    def _restore_snapshot_unlocked(
        self,
        path: Path,
        snapshot: tuple[bytes, int] | None,
    ) -> None:
        if snapshot is None:
            path.unlink(missing_ok=True)
            _fsync_directory(path.parent)
            return
        content, mode = snapshot
        if path == self._secret_path:
            mode = 0o600
        self._atomic_write_bytes_unlocked(path, content, mode=mode)

    def _atomic_write_json_unlocked(self, path: Path, payload: dict[str, Any]) -> None:
        content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        self._atomic_write_bytes_unlocked(path, content, mode=0o600)

    def _atomic_write_bytes_unlocked(
        self,
        path: Path,
        content: bytes,
        *,
        mode: int,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, mode)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, path)
            _fsync_directory(path.parent)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary_path.unlink(missing_ok=True)

    def _default_state(self) -> dict[str, Any]:
        seeded_state = self._seed_state()
        if isinstance(seeded_state, dict) and isinstance(
            seeded_state.get(self._collection_key),
            dict,
        ) and seeded_state[self._collection_key]:
            return {
                self._active_key: _coerce_active_id(
                    seeded_state.get(self._active_key),
                    seeded_state[self._collection_key],
                ),
                self._collection_key: seeded_state[self._collection_key],
            }
        seeded_items = {
            item_id: self._default_item(item_id)
            for item_id in DEFAULT_PROFILE_IDS
        }
        return {
            self._active_key: DEFAULT_ACTIVE_PROFILE_ID,
            self._collection_key: seeded_items,
        }

    def _empty_state(self) -> dict[str, Any]:
        return {
            self._active_key: DEFAULT_ACTIVE_PROFILE_ID,
            self._collection_key: {},
        }

    def _require_item(self, state: dict[str, Any], item_id: str) -> dict[str, Any]:
        item = state[self._collection_key].get(item_id)
        if not isinstance(item, dict):
            raise ValueError(f"Unknown model profile: {item_id}")
        return item

    def _legacy_payload_from_state(
        self,
        state: dict[str, Any],
        secrets: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "active_profile_id": state[self._active_key],
            "role_bindings": {},
            "profiles": [
                self._legacy_profile_from_item(item, secrets, include_secrets=False)
                for item in state[self._collection_key].values()
            ],
        }

    def _legacy_profile_from_item(
        self,
        item: dict[str, Any],
        secrets: dict[str, Any],
        *,
        include_secrets: bool,
    ) -> dict[str, Any]:
        public_item = (
            deepcopy(item)
            if include_secrets
            else self._public_item(item, secrets)
        )
        if include_secrets:
            _inject_effective_secrets(
                public_item,
                secrets,
                item["id"],
                self._secret_sections,
                self._secret_env_names,
            )
        return self._project_legacy(public_item)

    def _public_item(self, item: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        public = deepcopy(item)
        for section in self._secret_sections:
            _strip_secret_section(
                public,
                secrets,
                item["id"],
                section,
                self._secret_env_names.get(section, ""),
            )
        return public
