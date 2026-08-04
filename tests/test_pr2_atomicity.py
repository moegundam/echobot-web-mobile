from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from echobot.atomic_files import (
    AtomicWriteCommitUncertainError,
    atomic_write_text,
)
from echobot.orchestration.jobs import ConversationJobStore
from echobot.runtime.sessions import SessionStore


class ConversationJobStoreAtomicityTests(unittest.IsolatedAsyncioTestCase):
    async def test_nested_job_payloads_are_copied_before_get_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            file_attachments = [
                {
                    "name": "report.txt",
                    "metadata": {"labels": ["original"], "size": {"bytes": 10}},
                }
            ]
            created = await store.create(
                session_name="alpha",
                prompt="first",
                immediate_response="",
                role_name="default",
                file_attachments=file_attachments,
            )

            file_attachments[0]["metadata"]["labels"].append("caller-mutated")
            file_attachments[0]["metadata"]["size"]["bytes"] = 99
            created.file_attachments[0]["metadata"]["labels"].append("returned-mutated")

            pending_user_input = {
                "prompt": "Choose one",
                "choices": [
                    {"label": "first", "metadata": {"selected": False}},
                ],
            }
            response_content = [
                {
                    "type": "custom",
                    "payload": {"items": ["original"], "details": {"value": 1}},
                }
            ]
            await store.set_waiting_for_input(
                created.job_id,
                final_response="Choose one",
                final_response_content=response_content,
                pending_user_input=pending_user_input,
            )

            pending_user_input["choices"][0]["metadata"]["selected"] = True
            response_content[0]["payload"]["items"].append("caller-mutated")
            response_content[0]["payload"]["details"]["value"] = 99

            expected_attachments = [
                {
                    "name": "report.txt",
                    "metadata": {"labels": ["original"], "size": {"bytes": 10}},
                }
            ]
            expected_pending_user_input = {
                "prompt": "Choose one",
                "choices": [
                    {"label": "first", "metadata": {"selected": False}},
                ],
            }
            expected_response_content = [
                {
                    "type": "custom",
                    "payload": {"items": ["original"], "details": {"value": 1}},
                }
            ]

            current = await store.get(created.job_id)
            persisted = await ConversationJobStore(store_path).get(created.job_id)
            self.assertIsNotNone(current)
            self.assertIsNotNone(persisted)
            assert current is not None and persisted is not None
            for job in (current, persisted):
                self.assertEqual(expected_attachments, job.file_attachments)
                self.assertEqual(expected_pending_user_input, job.pending_user_input)
                self.assertEqual(expected_response_content, job.final_response_content)

            disk_job = json.loads(store_path.read_text(encoding="utf-8"))["jobs"][0]
            self.assertEqual(expected_attachments, disk_job["file_attachments"])
            self.assertEqual(expected_pending_user_input, disk_job["pending_user_input"])
            self.assertEqual(expected_response_content, disk_job["final_response_content"])

            pending_approval = {
                "approval_id": "approval-1",
                "tool_name": "write_file",
            }
            await store.set_waiting_for_approval(
                created.job_id,
                final_response="Approval required",
                pending_approval=pending_approval,
            )
            pending_approval["approval_id"] = "caller-mutated"
            pending_approval["tool_name"] = "caller-mutated"

            current = await store.get(created.job_id)
            persisted = await ConversationJobStore(store_path).get(created.job_id)
            self.assertIsNotNone(current)
            self.assertIsNotNone(persisted)
            assert current is not None and persisted is not None
            expected_pending_approval = {
                "approval_id": "approval-1",
                "tool_name": "write_file",
            }
            self.assertEqual(expected_pending_approval, current.pending_approval)
            self.assertEqual(expected_pending_approval, persisted.pending_approval)

    async def test_failed_create_does_not_leak_into_later_successful_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            first = await store.create(
                session_name="alpha",
                prompt="first",
                immediate_response="",
                role_name="default",
            )

            with patch(
                "echobot.atomic_files.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(OSError, "replace failure"):
                    await store.create(
                        session_name="failed-create",
                        prompt="must not survive",
                        immediate_response="",
                        role_name="default",
                    )

            same_store_jobs = await store.list_jobs(limit=10)
            self.assertEqual([first.job_id], [job.job_id for job in same_store_jobs])

            later = await store.create(
                session_name="later-success",
                prompt="persist normally",
                immediate_response="",
                role_name="default",
            )
            same_store_jobs = await store.list_jobs(limit=10)
            self.assertEqual(
                {first.job_id, later.job_id},
                {job.job_id for job in same_store_jobs},
            )
            self.assertNotIn(
                "failed-create",
                {job.session_name for job in same_store_jobs},
            )

            persisted_jobs = json.loads(store_path.read_text(encoding="utf-8"))["jobs"]
            self.assertEqual(
                {"alpha", "later-success"},
                {job["session_name"] for job in persisted_jobs},
            )

    async def test_failed_status_update_rolls_back_in_memory_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="alpha",
                prompt="first",
                immediate_response="working",
                role_name="default",
            )

            with patch(
                "echobot.atomic_files.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(OSError, "replace failure"):
                    await store.set_completed(
                        created.job_id,
                        final_response="must not survive",
                        steps=99,
                    )

            unchanged = await store.get(created.job_id)
            self.assertIsNotNone(unchanged)
            assert unchanged is not None
            self.assertEqual("running", unchanged.status)
            self.assertEqual("", unchanged.final_response)
            self.assertEqual(0, unchanged.steps)
            self.assertEqual("", unchanged.finished_at)

            await store.create(
                session_name="later-success",
                prompt="persist normally",
                immediate_response="",
                role_name="default",
            )
            persisted_jobs = json.loads(store_path.read_text(encoding="utf-8"))["jobs"]
            persisted = next(
                job for job in persisted_jobs if job["job_id"] == created.job_id
            )
            self.assertEqual("running", persisted["status"])
            self.assertEqual("", persisted["final_response"])
            self.assertEqual(0, persisted["steps"])
            self.assertEqual("", persisted["finished_at"])

    async def test_post_replace_fsync_failure_keeps_memory_aligned_with_disk(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="alpha",
                prompt="first",
                immediate_response="working",
                role_name="default",
            )

            with patch(
                "echobot.atomic_files._fsync_directory",
                side_effect=OSError("simulated directory fsync failure"),
            ):
                with self.assertRaises(AtomicWriteCommitUncertainError):
                    await store.set_completed(
                        created.job_id,
                        final_response="committed-result",
                        steps=2,
                    )

            in_memory = await store.get(created.job_id)
            persisted = await ConversationJobStore(store_path).get(created.job_id)
            self.assertIsNotNone(in_memory)
            self.assertIsNotNone(persisted)
            assert in_memory is not None and persisted is not None
            self.assertEqual("completed", in_memory.status)
            self.assertEqual("completed", persisted.status)
            self.assertEqual("committed-result", in_memory.final_response)
            self.assertEqual("committed-result", persisted.final_response)


class SessionStorePointerAtomicityTests(unittest.TestCase):
    def test_pointer_replace_failure_preserves_value_revision_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            sessions_dir = Path(temp_dir) / "sessions"
            store = SessionStore(sessions_dir)
            store.create_session("alpha")
            store.create_session("beta")
            store.set_current_session("alpha")
            old_pointer = store.get_current_session_pointer()
            old_content = store.index_file.read_text(encoding="utf-8")

            with patch(
                "echobot.atomic_files.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(OSError, "replace failure"):
                    store.set_current_session("beta")

            self.assertEqual(old_pointer, store.get_current_session_pointer())
            self.assertEqual(old_content, store.index_file.read_text(encoding="utf-8"))
            self.assertEqual([], list(sessions_dir.glob(".*.tmp")))
            self.assertEqual(0o600, store.index_file.stat().st_mode & 0o777)


class AtomicWriteCommitSemanticsTests(unittest.TestCase):
    def test_directory_fsync_failure_reports_commit_uncertain_after_replace(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            atomic_write_text(path, "before\n")

            with patch(
                "echobot.atomic_files._fsync_directory",
                side_effect=OSError("simulated directory fsync failure"),
            ):
                with self.assertRaises(AtomicWriteCommitUncertainError):
                    atomic_write_text(path, "after\n")

            self.assertEqual("after\n", path.read_text(encoding="utf-8"))
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual([], list(path.parent.glob(".*.tmp")))
