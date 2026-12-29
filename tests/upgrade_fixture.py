"""Executed with python -c from the pinned or candidate root, never the live workspace."""
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys

from echobot.memory import ScopedMemoryService
from echobot.models import LLMMessage
from echobot.orchestration.durable_runs import DurableRunEngine, DurableRunStore, RunStepDefinition
from echobot.runtime.sessions import SessionStore
from echobot.runtime.sqlite_sessions import SQLiteSessionStore
from echobot.tools.approvals import ApprovalRequestStore, ApprovalValidationError
from echobot.tools.policy import ToolExecutionContext


OWNER = "owner@example.test"
NAME = "保留紀錄"
METADATA = {
    "route_mode": "chat_only", "role_name": "reader",
    "channel_type": "telegram", "channel_integration_id": "測試",
    "unrecognized": {"entries": [1, "保留"]},
}
PHASE = sys.argv[2]
ROOT = Path(sys.argv[1])
IDS = ROOT / "fixture-ids.json"
SEED = PHASE == "seed"
APPEND = PHASE == "upgrade"
UPDATED = PHASE in ("upgrade", "rollback", "restored")


def sessions():
    total = 126 if UPDATED else 125
    with SQLiteSessionStore(ROOT / "sessions.sqlite3") as database:
        for store in (SessionStore(ROOT / "sessions"), database):
            if SEED:
                row = store.create_session(NAME)
                row.history = [
                    LLMMessage(role="assistant" if i % 2 else "user", content=f"範例訊息{i}")
                    for i in range(125)
                ]
                row.compressed_summary = "摘要樣本"
                row.metadata = METADATA.copy()
                store.save_session(row)
                store.set_current_session(NAME)
            if APPEND:
                row = store.load_session(NAME)
                row.history.append(LLMMessage(role="assistant", content="候選版新訊息"))
                store.save_session(row)
            current = store.load_session(NAME)
            assert store.get_current_session_name() == current.name == NAME
            assert current.compressed_summary == "摘要樣本" and current.metadata == METADATA
            assert [m.content for m in current.history[:125]] == [f"範例訊息{i}" for i in range(125)]
            if UPDATED:
                assert current.history[-1].content == "候選版新訊息"
            rows = store.list_sessions()
            assert len(rows) == 1 and rows[0].message_count == len(current.history) == total
            if PHASE in ("fallback", "upgrade", "restored"):
                page, count, number = store.session_page(
                    query="測試", mode="chat_only", page=1, page_size=50, excluded=set(),
                )
                assert page == rows and count == number == 1
        assert database.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert database.connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        return [list(r) for r in database.connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name")]


def memories(ids):
    with closing(ScopedMemoryService(ROOT / "memory.sqlite3", owner_user_id=OWNER)) as memory:
        for state in ("accepted", "pending"):
            if SEED:
                record = memory.create(
                    content="記憶 " + state, scope_kind="session", scope_key=NAME,
                    source_kind="manual", source_ref="source-" + state,
                    source_session_name=NAME, source_character_name="reader",
                    actor_user_id=OWNER, review_status=state,
                )
                ids[state] = record.memory_id
            record = memory.get(ids[state])
            assert record.content == "記憶 " + state
            assert record.review_status == state and record.source_ref == "source-" + state
            assert record.owner_user_id == OWNER and record.source_session_name == NAME


async def approvals(ids):
    store = ApprovalRequestStore(ROOT / "approvals.sqlite3")
    context = ToolExecutionContext(user_id=OWNER, access_role="operator", session_name=NAME, run_id="test")
    try:
        for state in ("consumed", "pending", "rejected"):
            args = dict(context=context, tool_call_id="case-" + state, tool_name="fixture",
                        arguments_sha256=hashlib.sha256(state.encode()).hexdigest())
            key = "approval-" + state
            if SEED:
                ids[key] = (await store.create(**args)).approval_id
                if state == "consumed":
                    await store.approve(ids[key], actor_user_id=OWNER, actor_role="operator")
                    await store.consume(ids[key], **args)
                if state == "rejected":
                    await store.reject(ids[key], actor_user_id=OWNER, actor_role="operator")
            record = await store.get(ids[key], user_id=OWNER)
            assert record.status == state
            if state == "consumed":
                try:
                    await store.consume(ids[key], **args)
                except ApprovalValidationError:
                    pass
                else:
                    raise AssertionError("Consumed approval unexpectedly reused")
    finally:
        await store.close()


async def jobs(ids):
    store = DurableRunStore(ROOT / "runs.sqlite3")
    executed = []

    async def execute(_run, step):
        executed.append(step.step_id)
        if SEED and step.step_id == "answer":
            raise RuntimeError("simulated interruption")
        return {"step": step.step_id}

    engine = DurableRunEngine(store, execute_step=execute)
    if SEED:
        run = await engine.create_run(
            owner_user_id=OWNER, session_name=NAME, steps=[
                RunStepDefinition(step_id="write", kind="external", idempotency_key="fixture:one"),
                RunStepDefinition(step_id="answer", kind="model"),
            ],
        )
        ids["run"] = run.run_id
        await engine.execute(run.run_id, owner_user_id=OWNER)
        assert executed == ["write", "answer"]
    elif APPEND:
        await engine.resume(ids["run"], owner_user_id=OWNER)
        assert executed == ["answer"]
    current = await store.get(ids["run"], owner_user_id=OWNER)
    assert current.status == ("completed" if UPDATED else "failed")
    assert current.steps[0].status == "completed"


def versions():
    # main predates character snapshots and must leave these files intact.
    if PHASE not in ("upgrade", "restored"):
        return
    from echobot.app.services.character_versions import CharacterVersionStore

    store = CharacterVersionStore(ROOT)
    if APPEND:
        store.snapshot("reader", {"name": "reader", "prompt": "合成角色", "emotion_maps": []})
    version, = store.list("reader")
    assert store.get("reader", version["id"])["character"]["prompt"] == "合成角色"


if __name__ == "__main__":
    ids = {} if SEED else json.loads(IDS.read_text())
    schema = sessions()
    memories(ids)
    asyncio.run(approvals(ids))
    asyncio.run(jobs(ids))
    versions()
    if SEED:
        IDS.write_text(json.dumps(ids, ensure_ascii=False))
    print(json.dumps(schema, ensure_ascii=False))
