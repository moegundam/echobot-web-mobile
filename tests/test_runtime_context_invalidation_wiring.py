from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from echobot.app.services.character_profile_application import (
    CharacterMutationRollbackError,
    CharacterProfileApplicationService,
)
from echobot.app.services.runtime_catalog_application import (
    RuntimeCatalogApplicationService,
)
from echobot.app.services.session_runtime_context import SessionRuntimeContextError
from echobot.app.services.runtime_context_cache import get_runtime_context_cache
from echobot.app.services.runtime_context_events import (
    notify_roles_runtime_context_changed,
    notify_runtime_tree_contexts_changed,
    notify_session_runtime_context_changed,
)
from echobot.app.services.session_application import SessionApplicationService
from echobot.app.services.stage_events import StageEventBroker
from echobot.app.auth import user_storage_key


class _SessionService:
    def __init__(self, sessions):
        self.sessions = sessions

    async def list_sessions(self):
        return self.sessions


class _FailingBroker:
    async def publish(self, **_kwargs):
        raise RuntimeError("broker unavailable")


class _OverrideService:
    def __init__(self):
        self.values = {}

    def get_override(self, session_name):
        return dict(self.values.get(session_name, {}))

    def set_override(self, session_name, payload):
        self.values[session_name] = dict(payload)

    def clear_profile_references(self, _profile_id, _field_names):
        return None


def _character_settings_service():
    return SimpleNamespace(
        emotion_maps_for_role=Mock(return_value=[{"emotion": "happy"}]),
        runtime_bindings_for_role=Mock(
            return_value={"model_profile_id": "profile-a"},
        ),
        model_profile_id_for_role=Mock(return_value="profile-a"),
        clear_model_profile_binding=Mock(),
        clear_role=Mock(),
        set_emotion_maps=Mock(),
        set_runtime_bindings=Mock(),
    )


def _character_model_profile_service():
    return SimpleNamespace(
        clear_role_binding=Mock(return_value={"profiles": []}),
        set_role_binding=Mock(),
    )


class _AsyncLock:
    def __init__(self):
        self._lock = asyncio.Lock()

    async def __aenter__(self):
        await self._lock.acquire()
        return self

    async def __aexit__(self, *_args):
        self._lock.release()

    @property
    def locked(self):
        return self._lock.locked()


class RuntimeContextInvalidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_contract_is_scoped_and_publish_failure_is_best_effort(self):
        runtime = SimpleNamespace(
            stage_event_broker=StageEventBroker(),
            session_service=_SessionService(
                [
                    SimpleNamespace(name="alpha", metadata={"role_name": "host"}),
                    SimpleNamespace(name="beta", metadata={"role_name": "other"}),
                ],
            ),
            user_id="operator-a",
        )

        revision = await notify_session_runtime_context_changed(
            runtime,
            "alpha",
            reason="session_route_mode_updated",
        )
        scope_key = user_storage_key("operator-a")
        event = runtime.stage_event_broker.history(scope_key, "alpha")[0]

        self.assertEqual("", event.text)
        self.assertEqual(revision, event.metadata["revision"])
        self.assertEqual("session_route_mode_updated", event.metadata["reason"])
        self.assertEqual(1, event.metadata["schema_version"])
        self.assertEqual([], runtime.stage_event_broker.history(scope_key, "beta"))

        runtime.stage_event_broker = _FailingBroker()
        next_revision = await notify_session_runtime_context_changed(
            runtime,
            "alpha",
            reason="session_channel_binding_updated",
        )
        self.assertNotEqual(revision, next_revision)
        self.assertEqual(
            next_revision,
            await get_runtime_context_cache(runtime).current_revision("alpha"),
        )

    async def test_role_invalidation_only_notifies_effective_role_sessions(self):
        override_service = _OverrideService()
        override_service.values["beta"] = {"role_name": "host"}
        runtime = SimpleNamespace(
            stage_event_broker=StageEventBroker(),
            session_service=_SessionService(
                [
                    SimpleNamespace(name="alpha", metadata={"role_name": "host"}),
                    SimpleNamespace(name="beta", metadata={"role_name": "other"}),
                    SimpleNamespace(name="gamma", metadata={"role_name": "other"}),
                ],
            ),
            session_runtime_override_service=override_service,
            user_id="operator-a",
        )

        revisions = await notify_roles_runtime_context_changed(
            runtime,
            {"host"},
            reason="character_prompt_updated",
        )

        self.assertEqual({"alpha", "beta"}, set(revisions))
        scope_key = user_storage_key("operator-a")
        self.assertEqual(1, len(runtime.stage_event_broker.history(scope_key, "alpha")))
        self.assertEqual(1, len(runtime.stage_event_broker.history(scope_key, "beta")))
        self.assertEqual([], runtime.stage_event_broker.history(scope_key, "gamma"))

    async def test_owner_global_change_notifies_parent_and_cached_user_runtimes(self):
        broker = StageEventBroker()
        parent = SimpleNamespace(
            stage_event_broker=broker,
            session_service=_SessionService([SimpleNamespace(name="root")]),
            user_id="",
        )
        alpha = SimpleNamespace(
            parent=parent,
            stage_event_broker=broker,
            session_service=_SessionService([SimpleNamespace(name="alpha")]),
            user_id="alpha@example.test",
        )
        beta = SimpleNamespace(
            parent=parent,
            stage_event_broker=broker,
            session_service=_SessionService([SimpleNamespace(name="beta")]),
            user_id="beta@example.test",
        )
        parent.user_runtime_factory = SimpleNamespace(
            cached_runtimes=lambda: (alpha, beta),
        )

        await notify_runtime_tree_contexts_changed(
            alpha,
            reason="channel_config_updated",
        )

        self.assertEqual(1, len(broker.history("default", "root")))
        self.assertEqual(
            1,
            len(broker.history(user_storage_key(alpha.user_id), "alpha")),
        )
        self.assertEqual(
            1,
            len(broker.history(user_storage_key(beta.user_id), "beta")),
        )

    async def test_session_mutations_notify_only_after_success(self):
        runtime = SimpleNamespace(
            session_binding_lock=_AsyncLock(),
            session_service=SimpleNamespace(),
            chat_service=SimpleNamespace(
                set_route_mode=AsyncMock(
                    return_value=SimpleNamespace(name="demo"),
                ),
            ),
        )
        service = SessionApplicationService(runtime)

        with patch(
            "echobot.app.services.session_application.notify_session_runtime_context_changed",
            new=AsyncMock(),
        ) as notify:
            result = await service.set_route_mode("demo", "chat_only")

        self.assertEqual("demo", result.name)
        notify.assert_awaited_once_with(
            runtime,
            "demo",
            reason="session_route_mode_updated",
        )

        runtime.chat_service.set_route_mode.side_effect = ValueError("invalid mode")
        with patch(
            "echobot.app.services.session_application.notify_session_runtime_context_changed",
            new=AsyncMock(),
        ) as failed_notify:
            with self.assertRaises(ValueError):
                await service.set_route_mode("demo", "invalid")
        failed_notify.assert_not_awaited()

    async def test_session_configuration_publishes_after_releasing_mutation_lock(self):
        mutation_lock = _AsyncLock()

        def require_role(_name):
            self.assertTrue(mutation_lock.locked)
            return SimpleNamespace(name="default")

        runtime = SimpleNamespace(
            session_binding_lock=mutation_lock,
            context=SimpleNamespace(
                role_registry=SimpleNamespace(
                    require=require_role,
                ),
            ),
            session_service=SimpleNamespace(
                load_session=AsyncMock(return_value=SimpleNamespace(name="demo")),
                update_session_metadata=AsyncMock(
                    return_value=SimpleNamespace(name="demo"),
                ),
            ),
        )

        async def assert_lock_released(*_args, **_kwargs):
            self.assertFalse(mutation_lock.locked)

        with patch(
            "echobot.app.services.session_application.notify_session_runtime_context_changed",
            new=AsyncMock(side_effect=assert_lock_released),
        ) as notify:
            result = await SessionApplicationService(runtime).update_configuration(
                "demo",
                role_name="default",
                route_mode="chat_only",
                channel_type="",
                channel_integration_id="",
            )

        self.assertEqual("demo", result.name)
        notify.assert_awaited_once()

    async def test_session_role_validation_runs_inside_binding_lock(self):
        mutation_lock = _AsyncLock()

        def require_role(_name):
            self.assertTrue(mutation_lock.locked)
            return SimpleNamespace(name="host")

        runtime = SimpleNamespace(
            session_binding_lock=mutation_lock,
            context=SimpleNamespace(
                role_registry=SimpleNamespace(require=require_role),
            ),
            session_service=SimpleNamespace(
                session_lock=AsyncMock(return_value=_AsyncLock()),
            ),
        )
        service = SessionApplicationService(runtime)
        service._set_role_transaction = AsyncMock(  # type: ignore[method-assign]
            return_value=SimpleNamespace(name="demo"),
        )

        with patch(
            "echobot.app.services.session_application.notify_session_runtime_context_changed",
            new=AsyncMock(),
        ):
            result = await service.set_role("demo", "host")

        self.assertEqual("demo", result.name)
        service._set_role_transaction.assert_awaited_once_with("demo", "host")

    async def test_override_and_catalog_mutations_use_targeted_and_global_notifiers(self):
        override_service = _OverrideService()
        runtime = SimpleNamespace(
            session_service=SimpleNamespace(
                load_session=AsyncMock(return_value=SimpleNamespace(name="demo")),
            ),
            session_runtime_override_service=override_service,
            model_profile_service=object(),
            context=SimpleNamespace(role_registry=SimpleNamespace(require=lambda _name: None)),
            character_profile_settings_service=None,
            llm_model_service=SimpleNamespace(
                delete_model=lambda _model_id: {"models": []},
            ),
            stage_event_broker=StageEventBroker(),
            user_id="operator-a",
        )

        with (
            patch(
                "echobot.app.services.runtime_catalog_application.ensure_runtime_services_ready",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.runtime_profile_payload",
                new=AsyncMock(return_value={"profiles": []}),
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.validate_runtime_profile_ids",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.apply_runtime_override_if_current_session",
                new=AsyncMock(),
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.notify_session_runtime_context_changed",
                new=AsyncMock(),
            ) as session_notify,
            patch(
                "echobot.app.services.runtime_catalog_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ) as global_notify,
        ):
            resolved = await RuntimeCatalogApplicationService(runtime).update_session_runtime_overrides(
                "demo",
                {"route_mode": "chat_only"},
            )
            deleted = await RuntimeCatalogApplicationService(runtime).delete_llm_model("llm-a")

        self.assertEqual("demo", resolved)
        self.assertEqual({"models": []}, deleted)
        session_notify.assert_awaited_once_with(
            runtime,
            "demo",
            reason="session_runtime_override_updated",
        )
        global_notify.assert_awaited_once_with(
            runtime,
            reason="llm_catalog_updated",
        )

    async def test_privacy_override_aborts_optional_memory_before_runtime_apply(self):
        events: list[str] = []

        class OrderedOverrideService(_OverrideService):
            def set_override(self, session_name, payload):
                events.append("persist-policy")
                super().set_override(session_name, payload)

        async def set_privacy_mode(_session_name: str, *, enabled: bool) -> None:
            self.assertTrue(enabled)
            events.append("abort-optional-memory")

        async def apply_override(_runtime, _session_name: str) -> None:
            events.append("apply-runtime")

        override_service = OrderedOverrideService()
        runtime = SimpleNamespace(
            session_service=SimpleNamespace(
                load_session=AsyncMock(return_value=SimpleNamespace(name="private")),
            ),
            session_runtime_override_service=override_service,
            model_profile_service=object(),
            context=SimpleNamespace(
                role_registry=SimpleNamespace(require=lambda _name: None),
                memory_support=SimpleNamespace(
                    set_session_privacy_mode=set_privacy_mode,
                ),
            ),
            stage_event_broker=StageEventBroker(),
            user_id="operator-a",
        )

        with (
            patch(
                "echobot.app.services.runtime_catalog_application.ensure_runtime_services_ready",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.runtime_profile_payload",
                new=AsyncMock(return_value={"profiles": []}),
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.validate_runtime_profile_ids",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.apply_runtime_override_if_current_session",
                new=apply_override,
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.notify_session_runtime_context_changed",
                new=AsyncMock(),
            ),
        ):
            await RuntimeCatalogApplicationService(
                runtime,
            ).update_session_runtime_overrides(
                "private",
                {"privacy_mode": True},
            )

        self.assertEqual(
            ["persist-policy", "abort-optional-memory", "apply-runtime"],
            events,
        )

    async def test_privacy_abort_failure_keeps_durable_policy_and_blocks_apply(self):
        override_service = _OverrideService()
        memory_support = SimpleNamespace(
            set_session_privacy_mode=AsyncMock(
                side_effect=RuntimeError("provider detail must stay hidden"),
            ),
        )
        runtime = SimpleNamespace(
            session_service=SimpleNamespace(
                load_session=AsyncMock(return_value=SimpleNamespace(name="private")),
            ),
            session_runtime_override_service=override_service,
            model_profile_service=object(),
            context=SimpleNamespace(
                role_registry=SimpleNamespace(require=lambda _name: None),
                memory_support=memory_support,
            ),
        )
        apply_override = AsyncMock()

        with (
            patch(
                "echobot.app.services.runtime_catalog_application.ensure_runtime_services_ready",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.runtime_profile_payload",
                new=AsyncMock(return_value={"profiles": []}),
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.validate_runtime_profile_ids",
            ),
            patch(
                "echobot.app.services.runtime_catalog_application.apply_runtime_override_if_current_session",
                new=apply_override,
            ),
        ):
            with self.assertRaises(SessionRuntimeContextError) as raised:
                await RuntimeCatalogApplicationService(
                    runtime,
                ).update_session_runtime_overrides(
                    "private",
                    {"privacy_mode": True},
                )

        self.assertEqual(503, raised.exception.status_code)
        self.assertEqual(
            "Unable to enforce Session privacy mode",
            str(raised.exception),
        )
        self.assertEqual(
            {"privacy_mode": True},
            override_service.get_override("private"),
        )
        apply_override.assert_not_awaited()

    async def test_character_mutation_notifies_after_state_is_built(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        runtime = SimpleNamespace(
            role_service=SimpleNamespace(
                get_role=AsyncMock(side_effect=ValueError("Role not found: host")),
                create_role=AsyncMock(return_value=card),
            ),
            character_profile_settings_service=SimpleNamespace(
                set_emotion_maps=lambda *_args: None,
            ),
            session_service=None,
            context=None,
        )
        service = CharacterProfileApplicationService(runtime)
        service._set_runtime_bindings_from_payload = AsyncMock()
        service._set_or_clear_binding = AsyncMock(return_value={"profiles": []})
        service._state = AsyncMock(return_value="state")

        with patch(
            "echobot.app.services.character_profile_application.notify_roles_runtime_context_changed",
            new=AsyncMock(),
        ) as notify:
            result = await service.create({"name": "Host", "prompt": "prompt"})

        self.assertEqual("state", result)
        notify.assert_awaited_once_with(
            runtime,
            {"host"},
            reason="character_runtime_binding_created",
        )

    async def test_character_rename_rolls_back_when_memory_move_fails(self):
        old_card = SimpleNamespace(name="old-host", prompt="original prompt")
        renamed_card = SimpleNamespace(name="new-host", prompt="original prompt")

        async def get_role(role_name):
            if role_name == "old-host":
                return old_card
            raise ValueError(f"Role not found: {role_name}")

        role_service = SimpleNamespace(
            get_role=AsyncMock(side_effect=get_role),
            update_role=AsyncMock(return_value=old_card),
            rename_role=AsyncMock(side_effect=[renamed_card, old_card]),
        )
        memory_support = SimpleNamespace(
            rename_character=AsyncMock(side_effect=RuntimeError("memory move failed")),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            character_profile_settings_service=SimpleNamespace(
                emotion_maps_for_role=lambda _name: [],
                runtime_bindings_for_role=lambda _name: {},
                model_profile_id_for_role=lambda _name: "",
                clear_role=Mock(),
                set_emotion_maps=Mock(),
                set_runtime_bindings=Mock(),
            ),
            model_profile_service=SimpleNamespace(
                clear_role_binding=Mock(),
                set_role_binding=Mock(),
            ),
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
        )

        with self.assertRaisesRegex(RuntimeError, "memory move failed"):
            await CharacterProfileApplicationService(runtime).update(
                "old-host",
                {"name": "new-host"},
            )

        self.assertEqual(2, role_service.rename_role.await_count)
        first_rename, rollback_rename = role_service.rename_role.await_args_list
        self.assertEqual(("old-host", "new-host"), first_rename.args)
        self.assertEqual(("new-host", "old-host"), rollback_rename.args)
        self.assertEqual("original prompt", rollback_rename.kwargs["prompt"])
        memory_support.rename_character.assert_awaited_once()

    async def test_character_rename_restores_all_scopes_when_settings_move_fails(self):
        old_card = SimpleNamespace(name="old-host", prompt="original prompt")
        renamed_card = SimpleNamespace(name="new-host", prompt="original prompt")

        async def get_role(role_name):
            if role_name == "old-host":
                return old_card
            raise ValueError(f"Role not found: {role_name}")

        role_service = SimpleNamespace(
            get_role=AsyncMock(side_effect=get_role),
            update_role=AsyncMock(return_value=old_card),
            rename_role=AsyncMock(side_effect=[renamed_card, old_card]),
        )
        memory_support = SimpleNamespace(rename_character=AsyncMock(return_value=1))
        settings = SimpleNamespace(
            emotion_maps_for_role=lambda _name: [{"emotion": "joy"}],
            runtime_bindings_for_role=lambda _name: {"model_profile_id": "profile-a"},
            model_profile_id_for_role=lambda _name: "profile-a",
            clear_role=Mock(),
            set_emotion_maps=Mock(),
            set_runtime_bindings=Mock(),
            set_model_profile_binding=Mock(),
        )
        profiles = SimpleNamespace(
            clear_role_binding=Mock(),
            set_role_binding=Mock(),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            character_profile_settings_service=settings,
            model_profile_service=profiles,
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
        )
        service = CharacterProfileApplicationService(runtime)
        service._migrate_character_settings = AsyncMock(
            side_effect=RuntimeError("settings move failed"),
        )

        with self.assertRaisesRegex(RuntimeError, "settings move failed"):
            await service.update("old-host", {"name": "new-host"})

        self.assertEqual(2, role_service.rename_role.await_count)
        self.assertEqual(2, memory_support.rename_character.await_count)
        rollback_memory = memory_support.rename_character.await_args_list[1]
        self.assertEqual(("new-host", "old-host"), rollback_memory.args)
        settings.clear_role.assert_any_call("new-host")
        settings.clear_role.assert_any_call("old-host")
        settings.set_emotion_maps.assert_called_once_with(
            "old-host",
            [{"emotion": "joy"}],
        )
        settings.set_runtime_bindings.assert_called_once_with(
            "old-host",
            {"model_profile_id": "profile-a"},
        )
        profiles.set_role_binding.assert_called_once_with("old-host", "profile-a")

    async def test_character_delete_cleans_memory_before_deleting_role(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        receipt = object()
        memory_support = SimpleNamespace(
            delete_character_with_receipt=AsyncMock(return_value=receipt),
            restore_character_delete=AsyncMock(),
        )
        role_service = SimpleNamespace(
            get_role=AsyncMock(return_value=card),
            delete_role=AsyncMock(return_value="host"),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
            character_profile_settings_service=_character_settings_service(),
            model_profile_service=_character_model_profile_service(),
        )
        service = CharacterProfileApplicationService(runtime)
        service._clear_model_profile_binding = AsyncMock(return_value={"profiles": []})

        with patch(
            "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
            new=AsyncMock(),
        ):
            deleted = await service.delete("host")

        self.assertEqual("host", deleted)
        memory_support.delete_character_with_receipt.assert_awaited_once_with(
            "host",
            actor_user_id="owner-a",
            reason="character deleted",
        )
        memory_support.restore_character_delete.assert_not_awaited()
        role_service.delete_role.assert_awaited_once_with("host")

    async def test_character_delete_cleanup_failure_preserves_role(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        memory_support = SimpleNamespace(
            delete_character_with_receipt=AsyncMock(
                side_effect=RuntimeError("memory cleanup failed")
            ),
            restore_character_delete=AsyncMock(),
        )
        role_service = SimpleNamespace(
            get_role=AsyncMock(return_value=card),
            delete_role=AsyncMock(return_value="host"),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
            character_profile_settings_service=_character_settings_service(),
            model_profile_service=_character_model_profile_service(),
        )

        with self.assertRaisesRegex(RuntimeError, "memory cleanup failed"):
            await CharacterProfileApplicationService(runtime).delete("host")

        role_service.delete_role.assert_not_awaited()
        memory_support.restore_character_delete.assert_not_awaited()

    async def test_character_delete_role_failure_restores_character_memory(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        receipt = object()
        memory_support = SimpleNamespace(
            delete_character_with_receipt=AsyncMock(return_value=receipt),
            restore_character_delete=AsyncMock(return_value=1),
        )
        role_service = SimpleNamespace(
            get_role=AsyncMock(return_value=card),
            delete_role=AsyncMock(side_effect=RuntimeError("session reset failed")),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
            character_profile_settings_service=_character_settings_service(),
            model_profile_service=_character_model_profile_service(),
        )

        with self.assertRaisesRegex(RuntimeError, "session reset failed"):
            await CharacterProfileApplicationService(runtime).delete("host")

        memory_support.restore_character_delete.assert_awaited_once_with(
            receipt,
            actor_user_id="owner-a",
            reason="character deletion rolled back",
        )

    async def test_character_delete_reports_incomplete_memory_rollback(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        original_error = RuntimeError("session reset failed")
        memory_support = SimpleNamespace(
            delete_character_with_receipt=AsyncMock(return_value=object()),
            restore_character_delete=AsyncMock(
                side_effect=OSError("memory restore failed")
            ),
        )
        runtime = SimpleNamespace(
            role_service=SimpleNamespace(
                get_role=AsyncMock(return_value=card),
                delete_role=AsyncMock(side_effect=original_error),
            ),
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
            character_profile_settings_service=_character_settings_service(),
            model_profile_service=_character_model_profile_service(),
        )

        with self.assertRaises(CharacterMutationRollbackError) as captured:
            await CharacterProfileApplicationService(runtime).delete("host")

        self.assertIs(original_error, captured.exception.original_error)
        self.assertIsInstance(captured.exception.rollback_error, ExceptionGroup)
        self.assertIn(
            memory_support.restore_character_delete.side_effect,
            captured.exception.rollback_error.exceptions,
        )

    async def test_character_delete_finishes_transaction_before_reporting_cancellation(self):
        card = SimpleNamespace(name="host", prompt="prompt")
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def delete_memory(*_args, **_kwargs):
            cleanup_started.set()
            await release_cleanup.wait()
            return object()

        memory_support = SimpleNamespace(
            delete_character_with_receipt=AsyncMock(side_effect=delete_memory),
            restore_character_delete=AsyncMock(),
        )
        role_service = SimpleNamespace(
            get_role=AsyncMock(return_value=card),
            delete_role=AsyncMock(return_value="host"),
        )
        runtime = SimpleNamespace(
            role_service=role_service,
            context=SimpleNamespace(
                owner_user_id="owner-a",
                memory_support=memory_support,
            ),
            character_profile_settings_service=_character_settings_service(),
            model_profile_service=_character_model_profile_service(),
        )

        with patch(
            "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
            new=AsyncMock(),
        ):
            delete_task = asyncio.create_task(
                CharacterProfileApplicationService(runtime).delete("host"),
            )
            await cleanup_started.wait()
            delete_task.cancel()
            release_cleanup.set()
            with self.assertRaises(asyncio.CancelledError):
                await delete_task

        role_service.delete_role.assert_awaited_once_with("host")
        memory_support.restore_character_delete.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
