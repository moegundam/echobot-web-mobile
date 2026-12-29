from __future__ import annotations

from pathlib import Path

from echobot.app.services.character_versions import CharacterVersionStore


def test_versions_are_append_only_durable_and_private(tmp_path: Path) -> None:
    store = CharacterVersionStore(tmp_path)
    first = store.snapshot("mika", {"name": "mika", "prompt": "one", "emotion_maps": []})
    second = store.snapshot("mika", {"name": "mika", "prompt": "two", "emotion_maps": []})

    restarted = CharacterVersionStore(tmp_path)
    assert [item["id"] for item in restarted.list("mika")] == [second["id"], first["id"]]
    assert restarted.get("mika", first["id"])["character"]["prompt"] == "one"
    assert (tmp_path / "character_versions" / "mika" / (first["id"] + ".json")).stat().st_mode & 0o077 == 0


def test_versions_reject_traversal_and_keep_roles_isolated(tmp_path: Path) -> None:
    store = CharacterVersionStore(tmp_path)
    store.snapshot("mika", {"name": "mika", "prompt": "safe", "emotion_maps": []})
    assert store.list("other") == []
    try:
        store.list("../mika")
    except ValueError:
        pass
    else:
        raise AssertionError("traversal must be rejected")


def test_versions_are_isolated_between_owner_runtime_roots(tmp_path: Path) -> None:
    owner_one = CharacterVersionStore(tmp_path / "owner-one")
    owner_two = CharacterVersionStore(tmp_path / "owner-two")
    owner_one.snapshot("mika", {"name": "mika", "prompt": "owner one", "emotion_maps": []})

    assert owner_two.list("mika") == []


def test_concurrent_owners_and_chinese_names_survive_independent_writers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def save(idx):
        return CharacterVersionStore(tmp_path).snapshot("筆記助理", {
            "name": "筆記助理", "prompt": f"write {idx}",
            "api_key": "excluded", "emotion_maps": [{"emotion": "calm", "other": "excluded"}],
        })

    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = list(pool.map(save, range(16)))
    store = CharacterVersionStore(tmp_path)
    assert {row["id"] for row in versions} == {row["id"] for row in store.list("筆記助理")}
    assert "excluded" not in str(store.get("筆記助理", versions[0]["id"]))
    assert store.get("other", versions[0]["id"]) is None


def test_admin_can_reopen_exact_saved_draft_without_mutating_current_profile(tmp_path):
    from fastapi.testclient import TestClient
    from test_session_efficiency import make_app

    with TestClient(make_app(tmp_path)) as client:
        base = "/api/character-profiles"
        result = client.post(base, json={"name": "筆記助理", "prompt": "初版"})
        assert result.status_code == 200
        role = base + "/筆記助理"
        target = role + "/versions"
        assert client.get(target).json() == {"versions": []}
        response = client.post(target, json={})
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        version = response.json()
        assert "prompt" not in version
        assert client.patch(role, json={"prompt": "後續修改"}).is_success
        assert client.get(target).json()["versions"][0] == version
        saved = client.get(target + "/" + version["id"]).json()
        assert saved["character"]["prompt"] == "初版"
        assert client.get(role).json()["prompt"] == "後續修改"
