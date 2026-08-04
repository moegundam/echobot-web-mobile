from __future__ import annotations

import json
import logging
import os
import re
import threading
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...atomic_files import atomic_write_text, durable_unlink
from ...orchestration import normalize_role_name


DEFAULT_PROFILE_IDS = ("a", "b", "c", "d", "e")
DEFAULT_ACTIVE_PROFILE_ID = "a"
MAX_PROFILE_COUNT = 100
MAX_PROFILE_ID_LENGTH = 64
MAX_LABEL_LENGTH = 80
MAX_VALUE_LENGTH = 2048
MAX_SECRET_LENGTH = 4096
PROFILE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SECRET_SECTIONS = ("chat", "tts", "asr")
SECRET_ENV_NAMES = {
    "chat": "LLM_API_KEY",
    "tts": "ECHOBOT_TTS_OPENAI_API_KEY",
    "asr": "ECHOBOT_ASR_OPENAI_API_KEY",
}
_MODEL_PROFILE_TRANSACTION_VERSION = 2
_MAX_MODEL_PROFILE_TRANSACTION_BYTES = 8 * 1024 * 1024
_MODEL_PROFILE_TRANSACTION_PHASES = frozenset({"pending", "committed"})

logger = logging.getLogger(__name__)


class ModelProfileTransactionRollbackError(RuntimeError):
    """Preserve the failed profile write and every failed compensation."""

    def __init__(
        self,
        original_error: BaseException,
        rollback_errors: list[BaseException],
    ) -> None:
        self.original_error = original_error
        self.rollback_errors = tuple(rollback_errors)
        super().__init__(
            "Model profile update failed and rollback was incomplete",
        )


class ModelProfileService:
    def __init__(self, storage_root: Path) -> None:
        self._path = storage_root / "model_profiles.json"
        self._secret_path = storage_root / "model_profile_secrets.json"
        self._transaction_path = storage_root / ".model_profiles.json.transaction"
        self._lock = threading.Lock()

    @property
    def storage_root(self) -> Path:
        return self._path.parent

    def list_profiles(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked(state)
            return self._response_from_state(state, secrets)

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        normalized_id = _normalize_profile_id(profile_id)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_id)
            secrets = self._load_secrets_unlocked(state)
            return self._profile_response(
                state["profiles"][normalized_id],
                secrets,
                normalized_id,
            )

    def create_profile(
        self,
        *,
        label: str,
        source_profile_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_label = _clean_label(label)
        with self._lock:
            state = self._load_state_unlocked()
            # Scrub orphaned legacy credentials against the pre-create state so
            # a newly reused profile id can never inherit an old API key.
            secrets = self._load_secrets_unlocked(state)
            if len(state["profiles"]) >= MAX_PROFILE_COUNT:
                raise ValueError(f"Model profile limit reached: {MAX_PROFILE_COUNT}")

            if source_profile_id:
                source_id = _normalize_profile_id(source_profile_id)
                _require_existing_profile(state, source_id)
                profile = deepcopy(state["profiles"][source_id])
            else:
                profile = _default_profile("")

            profile_id = _next_profile_id(normalized_label, state["profiles"])
            profile["profile_id"] = profile_id
            profile["label"] = normalized_label
            profile["updated_at"] = _now_iso()
            state["profiles"][profile_id] = profile
            self._save_state_and_secrets_unlocked(state, secrets)
            return self._profile_response(profile, secrets, profile_id)

    def update_profile(self, profile_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        normalized_id = _normalize_profile_id(profile_id)
        normalized_updates = _normalize_profile_updates(updates)
        secret_updates = _normalize_secret_updates(updates)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_id)
            secrets = self._load_secrets_unlocked(state)
            profile = state["profiles"][normalized_id]
            if "label" in normalized_updates:
                profile["label"] = normalized_updates["label"]
            for section in ("chat", "tts", "asr", "live2d"):
                if section in normalized_updates:
                    profile[section].update(normalized_updates[section])
            _apply_secret_updates(secrets, normalized_id, secret_updates)
            profile["updated_at"] = _now_iso()
            self._save_state_and_secrets_unlocked(state, secrets)
            return self._profile_response(profile, secrets, normalized_id)

    def activate_profile(self, profile_id: str) -> dict[str, Any]:
        normalized_id = _normalize_profile_id(profile_id)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_id)
            secrets = self._load_secrets_unlocked(state)
            state["active_profile_id"] = normalized_id
            state["profiles"][normalized_id]["updated_at"] = _now_iso()
            self._save_state_unlocked(state)
            return self._response_from_state(state, secrets)

    def delete_profile(self, profile_id: str) -> dict[str, Any]:
        normalized_id = _normalize_profile_id(profile_id)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_id)
            if normalized_id == state["active_profile_id"]:
                raise ValueError("Active model profile cannot be deleted")
            if len(state["profiles"]) <= 1:
                raise ValueError("Last model profile cannot be deleted")

            secrets = self._load_secrets_unlocked(state)
            state["profiles"].pop(normalized_id, None)
            state["role_bindings"] = {
                role_name: bound_profile_id
                for role_name, bound_profile_id in state["role_bindings"].items()
                if bound_profile_id != normalized_id
            }
            secrets.setdefault("profiles", {}).pop(normalized_id, None)
            self._save_state_and_secrets_unlocked(state, secrets)
            return self._response_from_state(state, secrets)

    def set_role_binding(self, role_name: str, profile_id: str) -> dict[str, Any]:
        normalized_role_name = _normalize_role_binding_name(role_name)
        normalized_profile_id = _normalize_profile_id(profile_id)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_profile_id)
            secrets = self._load_secrets_unlocked(state)
            state["role_bindings"][normalized_role_name] = normalized_profile_id
            self._save_state_unlocked(state)
            return self._response_from_state(state, secrets)

    def clear_role_binding(self, role_name: str) -> dict[str, Any]:
        normalized_role_name = _normalize_role_binding_name(role_name)
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked(state)
            state["role_bindings"].pop(normalized_role_name, None)
            self._save_state_unlocked(state)
            return self._response_from_state(state, secrets)

    def profile_id_for_role(self, role_name: str) -> str:
        normalized_role_name = _normalize_role_binding_name(role_name)
        with self._lock:
            state = self._load_state_unlocked()
            return str(state["role_bindings"].get(normalized_role_name, ""))

    def active_profile(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked(state)
            active_profile_id = state["active_profile_id"]
            return self._profile_response(
                state["profiles"][active_profile_id],
                secrets,
                active_profile_id,
            )

    def active_profile_for_runtime(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            secrets = self._load_secrets_unlocked(state)
            active_profile_id = state["active_profile_id"]
            return _profile_for_runtime(
                state["profiles"][active_profile_id],
                secrets,
                active_profile_id,
            )

    def get_profile_for_runtime(self, profile_id: str) -> dict[str, Any]:
        normalized_id = _normalize_profile_id(profile_id)
        with self._lock:
            state = self._load_state_unlocked()
            _require_existing_profile(state, normalized_id)
            secrets = self._load_secrets_unlocked(state)
            return _profile_for_runtime(
                state["profiles"][normalized_id],
                secrets,
                normalized_id,
            )

    def seed_from(self, source: "ModelProfileService") -> bool:
        """Initialize this profile store from another store if it is still empty."""
        if source is self:
            return False

        with source._lock:
            source_state = deepcopy(source._load_state_unlocked())
            source_secrets = deepcopy(source._load_secrets_unlocked(source_state))

        with self._lock:
            if self._path.exists():
                return False
            self._save_state_and_secrets_unlocked(source_state, source_secrets)
            return True

    def _load_state_unlocked(self) -> dict[str, Any]:
        self._recover_transaction_unlocked()
        if not self._path.exists():
            return _default_state()

        payload = json.loads(self._path.read_text(encoding="utf-8"))
        return _canonicalize_persisted_state(payload)

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        atomic_write_text(
            self._path,
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def _load_secrets_unlocked(
        self,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._recover_transaction_unlocked()
        canonical_state = state if state is not None else self._load_state_unlocked()
        if not self._secret_path.exists():
            return {"profiles": {}}
        payload = json.loads(self._secret_path.read_text(encoding="utf-8"))
        return _canonicalize_persisted_secrets(payload, canonical_state)

    def _save_secrets_unlocked(self, secrets: dict[str, Any]) -> None:
        atomic_write_text(
            self._secret_path,
            json.dumps(secrets, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        try:
            self._secret_path.chmod(0o600)
        except OSError:
            pass

    def _save_state_and_secrets_unlocked(
        self,
        state: dict[str, Any],
        secrets: dict[str, Any],
    ) -> None:
        next_state = _normalize_transaction_state(state)
        next_secrets = _normalize_transaction_secrets(secrets, next_state)
        before = _snapshot_model_profile_store(self._path, self._secret_path)
        transaction = {
            "version": _MODEL_PROFILE_TRANSACTION_VERSION,
            "phase": "pending",
            "before": before,
            "after": {
                "state": next_state,
                "secrets": next_secrets,
            },
        }
        self._write_transaction_unlocked(transaction)
        try:
            self._save_secrets_unlocked(next_secrets)
            self._save_state_unlocked(next_state)
        except BaseException as original_error:
            self._rollback_transaction_unlocked(transaction, original_error)
            raise

        committed_transaction = dict(transaction)
        committed_transaction["phase"] = "committed"
        try:
            self._write_transaction_unlocked(committed_transaction)
        except BaseException as commit_error:
            disk_committed = False
            try:
                disk_transaction = self._read_transaction_unlocked()
                disk_committed = (
                    disk_transaction["phase"] == "committed"
                    and disk_transaction["after"] == transaction["after"]
                    and disk_transaction["before"] == transaction["before"]
                )
            except BaseException:
                pass
            if not disk_committed:
                self._rollback_transaction_unlocked(transaction, commit_error)
                raise
            logger.error(
                "Model profile commit marker durability could not be confirmed",
                exc_info=True,
            )
            # Never acknowledge success when the committed directory entry may
            # disappear after power loss. The committed journal is left in
            # place so a normal restart can deterministically retain the pair.
            raise

        try:
            durable_unlink(self._transaction_path)
        except OSError:
            # A committed journal only reapplies the same fully validated pair.
            logger.warning(
                "Committed model profile transaction journal could not be removed",
                exc_info=True,
            )

    def _recover_transaction_unlocked(self) -> None:
        if not self._transaction_path.exists():
            return
        transaction = self._read_transaction_unlocked()
        if transaction["phase"] == "pending":
            self._restore_transaction_before_unlocked(transaction["before"])
        else:
            self._save_secrets_unlocked(transaction["after"]["secrets"])
            self._save_state_unlocked(transaction["after"]["state"])
        durable_unlink(self._transaction_path)

    def _write_transaction_unlocked(self, transaction: dict[str, Any]) -> None:
        atomic_write_text(
            self._transaction_path,
            json.dumps(transaction, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def _read_transaction_unlocked(self) -> dict[str, Any]:
        return _load_model_profile_transaction(self._transaction_path)

    def _restore_transaction_before_unlocked(
        self,
        before: dict[str, Any],
    ) -> None:
        if before["secrets_exists"]:
            self._save_secrets_unlocked(before["secrets"])
        else:
            durable_unlink(self._secret_path)
        if before["state_exists"]:
            self._save_state_unlocked(before["state"])
        else:
            durable_unlink(self._path)

    def _rollback_transaction_unlocked(
        self,
        transaction: dict[str, Any],
        original_error: BaseException,
    ) -> None:
        rollback_errors: list[BaseException] = []
        try:
            self._restore_transaction_before_unlocked(transaction["before"])
        except BaseException as rollback_error:
            rollback_errors.append(rollback_error)
        if not rollback_errors:
            try:
                durable_unlink(self._transaction_path)
            except BaseException as rollback_error:
                rollback_errors.append(rollback_error)
        if rollback_errors:
            rollback_group = BaseExceptionGroup(
                "Model profile rollback failures",
                rollback_errors,
            )
            raise ModelProfileTransactionRollbackError(
                original_error,
                rollback_errors,
            ) from rollback_group

    def _response_from_state(
        self,
        state: dict[str, Any],
        secrets: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "active_profile_id": state["active_profile_id"],
            "role_bindings": dict(state["role_bindings"]),
            "profiles": [
                self._profile_response(
                    state["profiles"][profile_id],
                    secrets,
                    profile_id,
                )
                for profile_id in state["profiles"]
            ],
        }

    @staticmethod
    def _profile_response(
        profile: dict[str, Any],
        secrets: dict[str, Any],
        profile_id: str,
    ) -> dict[str, Any]:
        response = deepcopy(profile)
        for section in SECRET_SECTIONS:
            response.setdefault(section, {}).pop("api_key", None)
            configured, source = _secret_status(secrets, profile_id, section)
            response[section]["api_key_configured"] = configured
            response[section]["api_key_source"] = source
        return response


def _default_state() -> dict[str, Any]:
    profiles = {
        profile_id: _default_profile(profile_id)
        for profile_id in DEFAULT_PROFILE_IDS
    }
    return {
        "active_profile_id": DEFAULT_ACTIVE_PROFILE_ID,
        "role_bindings": {},
        "profiles": profiles,
    }


def _snapshot_model_profile_store(
    state_path: Path,
    secret_path: Path,
) -> dict[str, Any]:
    for path in (state_path, secret_path):
        if path.is_symlink():
            raise ValueError(f"Model profile store cannot be a symlink: {path.name}")

    state_exists = state_path.exists()
    secrets_exists = secret_path.exists()
    state = None
    secrets = None
    if state_exists:
        try:
            state = _normalize_transaction_state(
                _canonicalize_persisted_state(
                    json.loads(state_path.read_text(encoding="utf-8")),
                ),
            )
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("Model profile store is invalid") from exc
    if secrets_exists:
        if state is None:
            raise ValueError("Model profile secret store has no matching state")
        try:
            secrets = _normalize_transaction_secrets(
                _canonicalize_persisted_secrets(
                    json.loads(secret_path.read_text(encoding="utf-8")),
                    state,
                ),
                state,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("Model profile secret store is invalid") from exc
    return {
        "state_exists": state_exists,
        "state": state,
        "secrets_exists": secrets_exists,
        "secrets": secrets,
    }


def _load_model_profile_transaction(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("Model profile transaction journal is invalid")
    try:
        if path.stat().st_size > _MAX_MODEL_PROFILE_TRANSACTION_BYTES:
            raise ValueError("Model profile transaction journal is invalid")
        transaction = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        if str(exc) == "Model profile transaction journal is invalid":
            raise
        raise ValueError("Model profile transaction journal is invalid") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Model profile transaction journal is invalid") from exc

    if (
        not isinstance(transaction, dict)
        or set(transaction) != {"version", "phase", "before", "after"}
        or transaction.get("version") != _MODEL_PROFILE_TRANSACTION_VERSION
        or transaction.get("phase") not in _MODEL_PROFILE_TRANSACTION_PHASES
    ):
        raise ValueError("Model profile transaction journal is invalid")

    before = transaction.get("before")
    after = transaction.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise ValueError("Model profile transaction journal is invalid")
    if set(before) != {"state_exists", "state", "secrets_exists", "secrets"}:
        raise ValueError("Model profile transaction journal is invalid")
    if set(after) != {"state", "secrets"}:
        raise ValueError("Model profile transaction journal is invalid")
    if not isinstance(before.get("state_exists"), bool) or not isinstance(
        before.get("secrets_exists"),
        bool,
    ):
        raise ValueError("Model profile transaction journal is invalid")

    before_state = None
    if before["state_exists"]:
        before_state = _normalize_transaction_state(before.get("state"))
    elif before.get("state") is not None:
        raise ValueError("Model profile transaction journal is invalid")
    before_secrets = None
    if before["secrets_exists"]:
        if before_state is None:
            raise ValueError("Model profile transaction journal is invalid")
        before_secrets = _normalize_transaction_secrets(
            before.get("secrets"),
            before_state,
        )
    elif before.get("secrets") is not None:
        raise ValueError("Model profile transaction journal is invalid")

    after_state = _normalize_transaction_state(after.get("state"))
    after_secrets = _normalize_transaction_secrets(
        after.get("secrets"),
        after_state,
    )
    return {
        "version": _MODEL_PROFILE_TRANSACTION_VERSION,
        "phase": transaction["phase"],
        "before": {
            "state_exists": before["state_exists"],
            "state": before_state,
            "secrets_exists": before["secrets_exists"],
            "secrets": before_secrets,
        },
        "after": {
            "state": after_state,
            "secrets": after_secrets,
        },
    }


def _normalize_transaction_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or any(
        key not in {"active_profile_id", "role_bindings", "profiles"}
        for key in value
    ):
        raise ValueError("Model profile transaction state is invalid")
    raw_profiles = value.get("profiles")
    if (
        not isinstance(raw_profiles, dict)
        or not raw_profiles
        or len(raw_profiles) > MAX_PROFILE_COUNT
    ):
        raise ValueError("Model profile transaction state is invalid")

    profiles: dict[str, dict[str, Any]] = {}
    allowed_profile_keys = {
        "profile_id",
        "label",
        "chat",
        "tts",
        "asr",
        "live2d",
        "updated_at",
    }
    allowed_section_keys = {
        "chat": {"provider", "model", "base_url", "temperature", "max_tokens"},
        "tts": {"provider", "model", "base_url", "voice"},
        "asr": {"provider", "model", "base_url", "language"},
        "live2d": {"selection_key"},
    }
    for raw_profile_id, raw_profile in raw_profiles.items():
        profile_id = _normalize_profile_id(raw_profile_id)
        if profile_id != raw_profile_id or not isinstance(raw_profile, dict):
            raise ValueError("Model profile transaction state is invalid")
        if any(key not in allowed_profile_keys for key in raw_profile):
            raise ValueError("Model profile transaction state is invalid")
        raw_declared_id = raw_profile.get("profile_id")
        if raw_declared_id is not None and raw_declared_id != profile_id:
            raise ValueError("Model profile transaction state is invalid")
        for section, allowed_keys in allowed_section_keys.items():
            raw_section = raw_profile.get(section)
            if raw_section is not None and (
                not isinstance(raw_section, dict)
                or any(key not in allowed_keys for key in raw_section)
            ):
                raise ValueError("Model profile transaction state is invalid")
        profiles[profile_id] = _merge_profile(
            _default_profile(profile_id),
            raw_profile,
        )

    active_profile_id = _normalize_profile_id(value.get("active_profile_id"))
    if active_profile_id not in profiles:
        raise ValueError("Model profile transaction state is invalid")
    raw_bindings = value.get("role_bindings", {})
    if not isinstance(raw_bindings, dict):
        raise ValueError("Model profile transaction state is invalid")
    role_bindings: dict[str, str] = {}
    for raw_role_name, raw_profile_id in raw_bindings.items():
        role_name = _normalize_role_binding_name(raw_role_name)
        profile_id = _normalize_profile_id(raw_profile_id)
        if role_name != raw_role_name or profile_id not in profiles:
            raise ValueError("Model profile transaction state is invalid")
        role_bindings[role_name] = profile_id
    return {
        "active_profile_id": active_profile_id,
        "role_bindings": role_bindings,
        "profiles": profiles,
    }


def _normalize_transaction_secrets(
    value: Any,
    state: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"profiles"}:
        raise ValueError("Model profile transaction secrets are invalid")
    raw_profiles = value.get("profiles")
    if not isinstance(raw_profiles, dict) or len(raw_profiles) > MAX_PROFILE_COUNT:
        raise ValueError("Model profile transaction secrets are invalid")
    profiles: dict[str, dict[str, dict[str, str]]] = {}
    for raw_profile_id, raw_profile in raw_profiles.items():
        profile_id = _normalize_profile_id(raw_profile_id)
        if (
            profile_id != raw_profile_id
            or profile_id not in state["profiles"]
            or not isinstance(raw_profile, dict)
            or not raw_profile
            or any(section not in SECRET_SECTIONS for section in raw_profile)
        ):
            raise ValueError("Model profile transaction secrets are invalid")
        profile_secrets: dict[str, dict[str, str]] = {}
        for section, raw_section in raw_profile.items():
            if not isinstance(raw_section, dict) or set(raw_section) != {"api_key"}:
                raise ValueError("Model profile transaction secrets are invalid")
            api_key = _clean_secret(raw_section.get("api_key"))
            if not api_key or api_key != raw_section.get("api_key"):
                raise ValueError("Model profile transaction secrets are invalid")
            profile_secrets[str(section)] = {"api_key": api_key}
        profiles[profile_id] = profile_secrets
    return {"profiles": profiles}


def _empty_state() -> dict[str, Any]:
    return {
        "active_profile_id": DEFAULT_ACTIVE_PROFILE_ID,
        "role_bindings": {},
        "profiles": {},
    }


def _canonicalize_persisted_state(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Model profile store must contain a JSON object")
    state = _empty_state()
    raw_profiles = payload.get("profiles", {})
    if isinstance(raw_profiles, dict):
        for raw_profile_id, raw_profile in raw_profiles.items():
            if not isinstance(raw_profile, dict):
                continue
            try:
                profile_id = _normalize_profile_id(raw_profile_id)
            except ValueError:
                continue
            state["profiles"][profile_id] = _merge_profile(
                _default_profile(profile_id),
                raw_profile,
            )
    if not state["profiles"]:
        state = _default_state()
    state["active_profile_id"] = _coerce_active_profile_id(
        payload.get("active_profile_id"),
        state["profiles"],
    )
    state["role_bindings"] = _coerce_role_bindings(
        payload.get("role_bindings"),
        state["profiles"],
    )
    return state


def _canonicalize_persisted_secrets(
    payload: Any,
    state: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Model profile secret store must contain a JSON object")
    raw_profiles = payload.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        return {"profiles": {}}
    secrets: dict[str, Any] = {"profiles": {}}
    for raw_profile_id, raw_profile in raw_profiles.items():
        if not isinstance(raw_profile, dict):
            continue
        try:
            profile_id = _normalize_profile_id(raw_profile_id)
        except ValueError:
            continue
        if profile_id not in state["profiles"]:
            continue
        profile_secrets: dict[str, Any] = {}
        for section in SECRET_SECTIONS:
            raw_section = raw_profile.get(section)
            if not isinstance(raw_section, dict):
                continue
            api_key = _clean_secret(raw_section.get("api_key", ""))
            if api_key:
                profile_secrets[section] = {"api_key": api_key}
        if profile_secrets:
            secrets["profiles"][profile_id] = profile_secrets
    return secrets


def _default_profile(profile_id: str, *, label: str | None = None) -> dict[str, Any]:
    profile_label = label or (
        f"Profile {profile_id.upper()}" if profile_id else "New Profile"
    )
    return {
        "profile_id": profile_id,
        "label": profile_label,
        "chat": {
            "provider": "openai-compatible",
            "model": _env_text("LLM_MODEL"),
            "base_url": _env_text("LLM_BASE_URL"),
            "temperature": None,
            "max_tokens": None,
        },
        "tts": {
            "provider": _env_text("ECHOBOT_TTS_PROVIDER"),
            "model": _env_text("ECHOBOT_TTS_OPENAI_MODEL"),
            "base_url": _env_text("ECHOBOT_TTS_OPENAI_BASE_URL"),
            "voice": _env_text("ECHOBOT_TTS_OPENAI_DEFAULT_VOICE"),
        },
        "asr": {
            "provider": _env_text("ECHOBOT_ASR_PROVIDER"),
            "model": _env_text("ECHOBOT_ASR_OPENAI_MODEL"),
            "base_url": _env_text("ECHOBOT_ASR_OPENAI_BASE_URL"),
            "language": _env_text("ECHOBOT_ASR_OPENAI_LANGUAGE"),
        },
        "live2d": {
            "selection_key": _env_text("ECHOBOT_WEB_LIVE2D_MODEL"),
        },
        "updated_at": "",
    }


def _merge_profile(default_profile: dict[str, Any], raw_profile: dict[str, Any]) -> dict[str, Any]:
    profile = deepcopy(default_profile)
    updates = _normalize_profile_updates(raw_profile)
    if "label" in updates:
        profile["label"] = updates["label"]
    for section in ("chat", "tts", "asr", "live2d"):
        if section in updates:
            profile[section].update(updates[section])
    profile["profile_id"] = default_profile["profile_id"]
    profile["updated_at"] = _clean_text(raw_profile.get("updated_at", ""), MAX_VALUE_LENGTH)
    return profile


def _normalize_profile_updates(updates: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    if "label" in updates and updates["label"] is not None:
        normalized["label"] = _clean_label(updates["label"])

    for section, allowed_keys in {
        "chat": ("provider", "model", "base_url", "temperature", "max_tokens"),
        "tts": ("provider", "model", "base_url", "voice"),
        "asr": ("provider", "model", "base_url", "language"),
        "live2d": ("selection_key",),
    }.items():
        raw_section = updates.get(section)
        if raw_section is None:
            continue
        if not isinstance(raw_section, dict):
            raise ValueError(f"Model profile {section} settings must be an object")
        normalized[section] = {}
        for key in allowed_keys:
            if key not in raw_section:
                continue
            value = raw_section[key]
            if key == "temperature":
                normalized[section][key] = None if value is None else float(value)
            elif key == "max_tokens":
                normalized[section][key] = None if value is None else int(value)
            else:
                normalized[section][key] = _clean_text(value, MAX_VALUE_LENGTH)
    return normalized


def _normalize_secret_updates(updates: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for section in SECRET_SECTIONS:
        raw_section = updates.get(section)
        if raw_section is None:
            continue
        if not isinstance(raw_section, dict):
            raise ValueError(f"Model profile {section} settings must be an object")
        section_updates: dict[str, Any] = {}
        if bool(raw_section.get("clear_api_key", False)):
            section_updates["clear_api_key"] = True
        if "api_key" in raw_section:
            api_key = _clean_secret(raw_section.get("api_key", ""))
            if api_key:
                section_updates["api_key"] = api_key
        if section_updates:
            normalized[section] = section_updates
    return normalized


def _apply_secret_updates(
    secrets: dict[str, Any],
    profile_id: str,
    updates: dict[str, Any],
) -> None:
    profiles = secrets.setdefault("profiles", {})
    profile_secrets = profiles.setdefault(profile_id, {})
    for section, section_updates in updates.items():
        if section_updates.get("clear_api_key"):
            raw_section = profile_secrets.get(section)
            if isinstance(raw_section, dict):
                raw_section.pop("api_key", None)
            if not raw_section:
                profile_secrets.pop(section, None)
        api_key = section_updates.get("api_key")
        if api_key:
            profile_secrets.setdefault(section, {})["api_key"] = api_key
    if not profile_secrets:
        profiles.pop(profile_id, None)


def _profile_for_runtime(
    profile: dict[str, Any],
    secrets: dict[str, Any],
    profile_id: str,
) -> dict[str, Any]:
    runtime_profile = deepcopy(profile)
    for section in SECRET_SECTIONS:
        api_key = _effective_secret(secrets, profile_id, section)
        if api_key:
            runtime_profile.setdefault(section, {})["api_key"] = api_key
    return runtime_profile


def _effective_secret(
    secrets: dict[str, Any],
    profile_id: str,
    section: str,
) -> str:
    profile_secret = _profile_secret(secrets, profile_id, section)
    if profile_secret:
        return profile_secret
    return os.environ.get(SECRET_ENV_NAMES.get(section, ""), "").strip()


def _secret_status(
    secrets: dict[str, Any],
    profile_id: str,
    section: str,
) -> tuple[bool, str]:
    if _profile_secret(secrets, profile_id, section):
        return True, "profile"
    env_secret = os.environ.get(SECRET_ENV_NAMES.get(section, ""), "").strip()
    if _is_configured_secret(env_secret):
        return True, "environment"
    return False, ""


def _profile_secret(
    secrets: dict[str, Any],
    profile_id: str,
    section: str,
) -> str:
    raw_profile = secrets.get("profiles", {}).get(profile_id, {})
    if not isinstance(raw_profile, dict):
        return ""
    raw_section = raw_profile.get(section, {})
    if not isinstance(raw_section, dict):
        return ""
    return _clean_secret(raw_section.get("api_key", ""))


def _normalize_profile_id(profile_id: str) -> str:
    normalized_id = str(profile_id or "").strip().lower()
    if not PROFILE_ID_PATTERN.fullmatch(normalized_id):
        raise ValueError(f"Invalid model profile id: {profile_id}")
    return normalized_id


def _coerce_active_profile_id(value: Any, profiles: dict[str, Any]) -> str:
    try:
        normalized_id = _normalize_profile_id(str(value))
    except ValueError:
        normalized_id = DEFAULT_ACTIVE_PROFILE_ID
    if normalized_id in profiles:
        return normalized_id
    if DEFAULT_ACTIVE_PROFILE_ID in profiles:
        return DEFAULT_ACTIVE_PROFILE_ID
    return next(iter(profiles), DEFAULT_ACTIVE_PROFILE_ID)


def _coerce_role_bindings(value: Any, profiles: dict[str, Any]) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    bindings: dict[str, str] = {}
    for raw_role_name, raw_profile_id in value.items():
        try:
            role_name = _normalize_role_binding_name(raw_role_name)
            profile_id = _normalize_profile_id(raw_profile_id)
        except ValueError:
            continue
        if profile_id in profiles:
            bindings[role_name] = profile_id
    return bindings


def _normalize_role_binding_name(role_name: Any) -> str:
    raw_name = str(role_name or "").strip()
    if not raw_name:
        raise ValueError("Role name cannot be empty")
    normalized_name = normalize_role_name(raw_name)
    if not normalized_name:
        raise ValueError("Role name cannot be empty")
    return normalized_name


def _require_existing_profile(state: dict[str, Any], profile_id: str) -> None:
    if profile_id not in state["profiles"]:
        raise ValueError(f"Unknown model profile: {profile_id}")


def _clean_label(value: Any) -> str:
    label = _clean_text(value, MAX_LABEL_LENGTH)
    if not label:
        raise ValueError("Model profile label cannot be empty")
    return label


def _next_profile_id(label: str, profiles: dict[str, Any]) -> str:
    base = _slug_from_label(label) or "profile"
    candidate = base
    suffix = 2
    while candidate in profiles:
        suffix_text = f"-{suffix}"
        candidate = f"{base[:MAX_PROFILE_ID_LENGTH - len(suffix_text)]}{suffix_text}"
        suffix += 1
    return candidate


def _slug_from_label(label: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", label.strip().lower())
    normalized = normalized.strip("-")
    if not normalized:
        return "profile"
    return normalized[:MAX_PROFILE_ID_LENGTH].rstrip("-") or "profile"


def _clean_text(value: Any, max_length: int) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > max_length:
        raise ValueError("Model profile value is too long")
    return cleaned


def _clean_secret(value: Any) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > MAX_SECRET_LENGTH:
        raise ValueError("Model profile secret is too long")
    return cleaned


def _is_configured_secret(value: str) -> bool:
    cleaned = value.strip()
    return bool(cleaned and cleaned.upper() != "EMPTY")


def _env_text(name: str) -> str:
    return os.environ.get(name, "").strip()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
