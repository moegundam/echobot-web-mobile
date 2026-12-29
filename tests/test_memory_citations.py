import asyncio

from echobot.memory import MemoryScopeContext, ScopedMemoryService, ScopedMemorySupport, bind_memory_scope


def test_citations_are_bounded_scoped_and_cleared_on_privacy(tmp_path):
    service = ScopedMemoryService(tmp_path / "catalog.sqlite3", owner_user_id="one")
    support = ScopedMemorySupport(service, working_dir=tmp_path / "v2")
    records = [
        service.create(
            content="project " + word * 2400, scope_kind="session", scope_key="demo",
            source_kind="manual", source_ref=word, actor_user_id="one", review_status="accepted",
        )
        for word in ("甲", "乙")
    ]

    async def scenario():
        with bind_memory_scope(MemoryScopeContext(owner_user_id="one", session_name="demo")):
            result = await support.search("project")
            assert result["context_budget_characters"] == 4000
            assert result["context_characters"] == sum(len(x["content"]) for x in result["results"]) <= 4000
            assert len(result["results"]) == 1 and result["omitted_count"] == 1
            ids = tuple(x["memory_id"] for x in result["results"])
            assert support.recent_retrieval_ids("demo") == ids
            assert not support.recent_retrieval_ids("other")
            assert result["results"][0]["source_ref"] in ("甲", "乙")
            assert all(service.get(entry.memory_id).content == entry.content for entry in records)
            await support.set_session_privacy_mode("demo", enabled=True)
            assert not support.recent_retrieval_ids("demo")
            assert (await support.search("project"))["results"]
            assert not support.recent_retrieval_ids("demo")
            await support.set_session_privacy_mode("demo", enabled=False)
        with bind_memory_scope(MemoryScopeContext(owner_user_id="one", session_name="demo", privacy_mode=True)):
            assert (await support.search("project"))["results"]
            assert not support.recent_retrieval_ids("demo")
        await support.close()

    asyncio.run(scenario())
