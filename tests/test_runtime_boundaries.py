"""Public compatibility and behavior at the runtime module boundaries."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echobot.app.services.character_profile_application import CharacterProfileApplicationService
from echobot.models import LLMMessage
from echobot.runtime import session_runner
from echobot.runtime.sessions import ChatSession


def test_recovery_checks_the_exact_reply_and_original_history():
    from echobot.runtime import approval_checkpoints, session_results

    message = LLMMessage(role="assistant", content="已處理")
    session = ChatSession("example", [message], "now")
    digest = session_runner.continuation_response_sha256(message)
    recover = approval_checkpoints._recover_continuation_from_session
    fields = dict(response_sha256=digest, status="completed", steps=0,
                  trace_run_id="example", history_length=1, response_index=0)
    result = recover(session, **fields)
    assert isinstance(result, session_runner.SessionRunResult)
    assert session_results.ApprovedToolDispatch is session_runner.ApprovedToolDispatch
    assert result.agent_result.response.message == message
    assert result.agent_result.steps == 1
    session.history[0] = LLMMessage(role="assistant", content="修改")
    with pytest.raises(RuntimeError, match="digest"):
        recover(session, **fields)
    session.history.append(message)
    with pytest.raises(RuntimeError, match="length"):
        recover(session, **fields)


def test_split_profile_validation_cannot_commit_a_missing_binding():
    from echobot.app.services.character_bindings import CharacterBindings

    runtime = SimpleNamespace(
        voice_model_service=Mock(),
        character_profile_settings_service=Mock(),
    )
    service = CharacterProfileApplicationService(runtime)
    assert isinstance(service, CharacterBindings)
    getter = runtime.voice_model_service.get_runtime_profile
    getter.side_effect = ValueError("missing")
    with pytest.raises(ValueError, match="missing"):
        asyncio.run(service._set_runtime_bindings_from_payload(
            "original", {"voice_profile_id": " missing ", "other": "skip"}
        ))
    getter.assert_called_once_with("missing")
    runtime.character_profile_settings_service.set_runtime_bindings.assert_not_called()
