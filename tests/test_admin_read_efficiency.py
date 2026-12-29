"""Regression coverage for the administrator's independent catalog reads."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from echobot.app.services.model_profile_compat import model_profiles_payload


class _ConcurrentCatalog:
    def __init__(self, payload: dict[str, object], barrier: threading.Barrier) -> None:
        self._payload = payload
        self._barrier = barrier

    def legacy_payload(self) -> dict[str, object]:
        try:
            self._barrier.wait(timeout=1)
        except threading.BrokenBarrierError as exc:
            raise AssertionError("catalog reads must start concurrently") from exc
        return self._payload


def test_admin_catalog_projection_reads_independent_domains_concurrently() -> None:
    barrier = threading.Barrier(3)
    runtime = SimpleNamespace(
        llm_model_service=_ConcurrentCatalog(
            {
                "active_profile_id": "local",
                "profiles": [{"profile_id": "local", "label": "Local", "chat": {"model": "qwen"}}],
            },
            barrier,
        ),
        voice_model_service=_ConcurrentCatalog(
            {"profiles": [{"profile_id": "local", "tts": {"voice": "Hiyori"}}]},
            barrier,
        ),
        live2d_model_service=_ConcurrentCatalog(
            {"profiles": [{"profile_id": "local", "live2d": {"selection_key": "hiyori"}}]},
            barrier,
        ),
        character_profile_settings_service=None,
        model_profile_service=None,
    )

    assert asyncio.run(model_profiles_payload(runtime)) == {
        "active_profile_id": "local",
        "role_bindings": {},
        "profiles": [{
            "profile_id": "local",
            "label": "Local",
            "chat": {"model": "qwen"},
            "tts": {"voice": "Hiyori"},
            "asr": {},
            "live2d": {"selection_key": "hiyori"},
            "updated_at": "",
        }],
    }


def test_admin_search_stops_after_first_overflow_match_per_type():
    from echobot.app.services.admin_search import admin_search

    def matching_rows():
        yield SimpleNamespace(name="other")
        for i in range(9):
            yield SimpleNamespace(name=f"Room {i}")
        raise AssertionError("scan continued beyond the partial result boundary")

    async def sessions():
        return matching_rows()

    runtime = SimpleNamespace(
        session_service=SimpleNamespace(list_sessions=sessions),
        context=SimpleNamespace(role_registry=SimpleNamespace(cards=matching_rows)),
    )
    result = asyncio.run(admin_search(runtime, "ROOM"))
    assert result["partial"]
    assert result["items"] == [
        {"type": kind, "id": f"Room {i}", "name": f"Room {i}"}
        for kind in ("session", "character") for i in range(8)
    ]
