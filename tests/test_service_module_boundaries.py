"""Characterize public imports while service internals are split by responsibility."""
from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_model_profile_public_service_and_constants_keep_existing_imports() -> None:
    from echobot.app.services import model_profile_fields, model_profiles

    assert model_profiles.ModelProfileService.__module__ == model_profiles.__name__
    for name in ("DEFAULT_PROFILE_IDS", "SECRET_ENV_NAMES", "SECRET_SECTIONS", "PROFILE_ID_PATTERN"):
        assert getattr(model_profiles, name) is getattr(model_profile_fields, name)


def test_runtime_repositories_remain_at_the_existing_public_import_path() -> None:
    from echobot.app.services.runtime_model_repositories import LLMModelRepository as public_llm

    assert public_llm.__module__ == "echobot.app.services.runtime_model_repositories"


def test_public_service_modules_stay_small_and_delegate_to_focused_modules() -> None:
    services = ROOT / "echobot" / "app" / "services"
    assert len((services / "model_profile_fields.py").read_text().splitlines()) < 320
    assert len((services / "model_profiles.py").read_text().splitlines()) < 750
    assert len((services / "runtime_model_repositories.py").read_text().splitlines()) < 250
    assert len((services / "runtime_model_store.py").read_text().splitlines()) < 450
    assert len((services / "runtime_model_store_fields.py").read_text().splitlines()) < 500
