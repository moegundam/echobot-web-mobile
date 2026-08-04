from __future__ import annotations

import json
from pathlib import Path

import pytest

from echobot.app.services.model_profiles import ModelProfileService


def test_profile_update_restores_state_when_secret_write_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = ModelProfileService(tmp_path)
    before = service.get_profile("a")
    original_save_secrets = service._save_secrets_unlocked
    calls = 0

    def fail_once(secrets: dict[str, object]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected secret write failure")
        original_save_secrets(secrets)

    monkeypatch.setattr(service, "_save_secrets_unlocked", fail_once)

    with pytest.raises(OSError, match="secret write failure"):
        service.update_profile(
            "a",
            {
                "label": "Partially written",
                "chat": {"model": "wrong-model", "api_key": "wrong-secret"},
            },
        )

    after = service.get_profile("a")
    assert after["label"] == before["label"]
    assert after["chat"]["model"] == before["chat"]["model"]
    assert after["chat"]["api_key_configured"] is False
    assert not (tmp_path / ".model_profiles.json.transaction").exists()


def test_profile_transaction_recovers_both_files_after_interruption(
    tmp_path: Path,
) -> None:
    service = ModelProfileService(tmp_path)
    state = service._load_state_unlocked()
    secrets = service._load_secrets_unlocked()
    state["profiles"]["a"]["label"] = "Recovered profile"
    secrets["profiles"] = {"a": {"chat": {"api_key": "recovered-secret"}}}
    transaction_path = tmp_path / ".model_profiles.json.transaction"
    transaction_path.write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "committed",
                "before": {
                    "state_exists": False,
                    "state": None,
                    "secrets_exists": False,
                    "secrets": None,
                },
                "after": {"state": state, "secrets": secrets},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    recovered = ModelProfileService(tmp_path).get_profile("a")

    assert recovered["label"] == "Recovered profile"
    assert recovered["chat"]["api_key_configured"] is True
    assert not transaction_path.exists()


def test_pending_transaction_restores_before_state_instead_of_committing_failure(
    tmp_path: Path,
) -> None:
    service = ModelProfileService(tmp_path)
    service.update_profile(
        "a",
        {
            "label": "Original profile",
            "chat": {"model": "original-model", "api_key": "original-secret"},
        },
    )
    before_state = json.loads((tmp_path / "model_profiles.json").read_text())
    before_secrets = json.loads(
        (tmp_path / "model_profile_secrets.json").read_text(),
    )
    after_state = json.loads(json.dumps(before_state))
    after_secrets = json.loads(json.dumps(before_secrets))
    after_state["profiles"]["a"]["label"] = "Failed profile"
    after_secrets["profiles"]["a"]["chat"]["api_key"] = "failed-secret"
    transaction_path = tmp_path / ".model_profiles.json.transaction"
    transaction_path.write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "pending",
                "before": {
                    "state_exists": True,
                    "state": before_state,
                    "secrets_exists": True,
                    "secrets": before_secrets,
                },
                "after": {"state": after_state, "secrets": after_secrets},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    recovered = ModelProfileService(tmp_path).get_profile_for_runtime("a")

    assert recovered["label"] == "Original profile"
    assert recovered["chat"]["model"] == "original-model"
    assert recovered["chat"]["api_key"] == "original-secret"
    assert not transaction_path.exists()


def test_invalid_transaction_fails_closed_before_overwriting_store(
    tmp_path: Path,
) -> None:
    service = ModelProfileService(tmp_path)
    service.update_profile("a", {"label": "Preserved profile"})
    state_path = tmp_path / "model_profiles.json"
    state_before = state_path.read_text(encoding="utf-8")
    transaction_path = tmp_path / ".model_profiles.json.transaction"
    transaction_path.write_text(
        json.dumps(
            {
                "version": 2,
                "phase": "committed",
                "before": {
                    "state_exists": True,
                    "state": {},
                    "secrets_exists": False,
                    "secrets": None,
                },
                "after": {"state": {}, "secrets": {}},
            },
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="transaction"):
        ModelProfileService(tmp_path).get_profile("a")

    assert state_path.read_text(encoding="utf-8") == state_before
    assert transaction_path.exists()


def test_uncertain_commit_marker_is_not_reported_as_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service = ModelProfileService(tmp_path)
    original_write_transaction = service._write_transaction_unlocked

    def write_then_report_uncertain(transaction: dict[str, object]) -> None:
        original_write_transaction(transaction)
        if transaction["phase"] == "committed":
            raise OSError("injected commit durability uncertainty")

    monkeypatch.setattr(
        service,
        "_write_transaction_unlocked",
        write_then_report_uncertain,
    )

    with pytest.raises(OSError, match="durability uncertainty"):
        service.update_profile("a", {"label": "Uncertain commit"})

    transaction_path = tmp_path / ".model_profiles.json.transaction"
    assert json.loads(transaction_path.read_text())["phase"] == "committed"
    recovered = ModelProfileService(tmp_path).get_profile("a")
    assert recovered["label"] == "Uncertain commit"
    assert not transaction_path.exists()


def test_legacy_readable_store_is_canonicalized_before_update(tmp_path: Path) -> None:
    state_path = tmp_path / "model_profiles.json"
    state_path.write_text(
        json.dumps({"profiles": {"a": {"label": "Legacy valid"}}}),
        encoding="utf-8",
    )
    service = ModelProfileService(tmp_path)

    before = service.get_profile("a")
    updated = service.update_profile(
        "a",
        {"label": "Canonicalized", "chat": {"model": "legacy-model"}},
    )

    assert before["label"] == "Legacy valid"
    assert updated["label"] == "Canonicalized"
    assert updated["chat"]["model"] == "legacy-model"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["active_profile_id"] == "a"
    assert persisted["role_bindings"] == {}


def test_new_profile_cannot_inherit_orphaned_legacy_secret(tmp_path: Path) -> None:
    state_path = tmp_path / "model_profiles.json"
    state_path.write_text(
        json.dumps({"profiles": {"a": {"label": "Existing"}}}),
        encoding="utf-8",
    )
    secret_path = tmp_path / "model_profile_secrets.json"
    secret_path.write_text(
        json.dumps(
            {
                "profiles": {
                    "orphan": {"chat": {"api_key": "must-not-rebind"}},
                },
            },
        ),
        encoding="utf-8",
    )
    service = ModelProfileService(tmp_path)

    created = service.create_profile(label="Orphan")
    reloaded = ModelProfileService(tmp_path).get_profile(created["profile_id"])

    assert created["profile_id"] == "orphan"
    assert created["chat"]["api_key_configured"] is False
    assert reloaded["chat"]["api_key_configured"] is False
    persisted_secrets = json.loads(secret_path.read_text(encoding="utf-8"))
    assert "orphan" not in persisted_secrets["profiles"]
