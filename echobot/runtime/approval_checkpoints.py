"""Validate durable tool dispatches and reconstruct previously completed turns."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from ..agent import AgentRunResult
from ..models import LLMMessage, LLMResponse, ToolCall, message_content_to_text
from ..tools import ApprovalRequest
from ..tools.approvals import tool_arguments_sha256
from .session_results import ApprovedToolDispatch, SessionRunResult
from .sessions import ChatSession


_APPROVAL_CONTINUATIONS_METADATA_KEY = "approval_continuations"
_APPROVED_TOOL_DISPATCHES_METADATA_KEY = "approved_tool_dispatches"
_MANUAL_RECONCILIATIONS_METADATA_KEY = "manual_approved_tool_reconciliations"
_MAX_APPROVAL_CONTINUATION_MARKERS = 100
_MAX_APPROVED_TOOL_DISPATCH_MARKERS = 100
_MAX_MANUAL_RECONCILIATION_MARKERS = 100
_MAX_RECONCILED_RESULT_BYTES = 16 * 1024


def _message_to_trace_dict(message: LLMMessage) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "content_text": message_content_to_text(message.content),
        "name": message.name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": [
            {
                "id": tool_call.id,
                "name": tool_call.name,
                "arguments": tool_call.arguments,
            }
            for tool_call in message.tool_calls
        ],
    }


def _find_pending_approval_tool_call(
    history: Sequence[LLMMessage],
    approval: ApprovalRequest,
):
    approval_message_index = -1
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        if message.role != "tool" or message.tool_call_id != approval.tool_call_id:
            continue
        try:
            payload = json.loads(message.content_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        approval_payload = payload.get("result", payload)
        if not isinstance(approval_payload, dict):
            continue
        if approval_payload.get("status") != "approval_required":
            continue
        if (
            str(approval_payload.get("approval_id", ""))
            != approval.approval_id
        ):
            continue
        approval_message_index = index
        break
    if approval_message_index < 0:
        raise RuntimeError("Pending approval tool result was not found in session history")

    for index in range(approval_message_index - 1, -1, -1):
        message = history[index]
        if message.role != "assistant":
            continue
        for tool_call in message.tool_calls:
            if tool_call.id != approval.tool_call_id:
                continue
            if tool_call.name != approval.tool_name:
                raise RuntimeError("Pending approval tool name does not match history")
            try:
                arguments = json.loads(tool_call.arguments or "{}")
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "Pending approval tool arguments are invalid"
                ) from exc
            if not isinstance(arguments, dict):
                raise RuntimeError("Pending approval tool arguments must be an object")
            if tool_arguments_sha256(arguments) != approval.arguments_sha256:
                raise RuntimeError("Pending approval arguments digest does not match")
            return approval_message_index, tool_call, list(
                message.tool_calls[message.tool_calls.index(tool_call) + 1 :]
            )
    raise RuntimeError("Pending approval tool call was not found in session history")


def _approval_step_number(approval: ApprovalRequest) -> int:
    try:
        return max(int(approval.step_id), 1)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Pending approval step is invalid") from exc


def _message_sha256(message: LLMMessage) -> str:
    payload = json.dumps(
        _message_to_trace_dict(message),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _history_sha256(history: Sequence[LLMMessage]) -> str:
    return _json_sha256([_message_to_trace_dict(message) for message in history])


def _remember_approved_tool_dispatch(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    dispatch: ApprovedToolDispatch,
) -> None:
    receipt: dict[str, Any] = {
        "version": 1,
        "durable_run_id": f"approval-{approval.approval_id}",
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "history_length": len(session.history),
        "history_sha256": _history_sha256(session.history),
        "tool_call_id": dispatch.tool_call_id,
        "result_sha256": dispatch.result_sha256,
        "status": dispatch.status,
        "pending_user_input": dict(dispatch.pending_user_input),
        "outbound_content_blocks": [
            dict(block)
            for block in dispatch.outbound_content_blocks
            if isinstance(block, dict)
        ],
    }
    receipt["receipt_sha256"] = _json_sha256(receipt)
    metadata = dict(session.metadata)
    existing = metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = receipt
    while len(markers) > _MAX_APPROVED_TOOL_DISPATCH_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_APPROVED_TOOL_DISPATCHES_METADATA_KEY] = markers
    session.metadata = metadata


def _approved_tool_dispatch_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any] | None:
    markers = session.metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        return None
    expected_fields = {
        "version",
        "durable_run_id",
        "scope_sha256",
        "history_length",
        "history_sha256",
        "tool_call_id",
        "result_sha256",
        "status",
        "pending_user_input",
        "outbound_content_blocks",
        "receipt_sha256",
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Approved tool checkpoint schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Approved tool checkpoint version is invalid")
    if marker.get("durable_run_id") != f"approval-{approval.approval_id}":
        raise RuntimeError("Approved tool checkpoint run is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Approved tool checkpoint scope is invalid")
    receipt_payload = dict(marker)
    receipt_sha256 = str(receipt_payload.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != _json_sha256(receipt_payload):
        raise RuntimeError("Approved tool checkpoint receipt is invalid")
    try:
        history_length = int(marker.get("history_length", -1))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Approved tool checkpoint history is invalid") from exc
    if history_length < 1 or len(session.history) < history_length:
        raise RuntimeError("Approved tool checkpoint history is invalid")
    history_sha256 = str(marker.get("history_sha256", "")).strip().lower()
    result_sha256 = str(marker.get("result_sha256", "")).strip().lower()
    for label, digest in (
        ("history", history_sha256),
        ("result", result_sha256),
    ):
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise RuntimeError(f"Approved tool checkpoint {label} digest is invalid")
    if _history_sha256(session.history[:history_length]) != history_sha256:
        raise RuntimeError("Approved tool checkpoint history digest does not match")
    tool_call_id = str(marker.get("tool_call_id", "")).strip()
    if not tool_call_id or tool_call_id != approval.tool_call_id:
        raise RuntimeError("Approved tool checkpoint call is invalid")
    status = str(marker.get("status", "")).strip()
    if status not in {"completed", "waiting_for_input", "waiting_for_approval"}:
        raise RuntimeError("Approved tool checkpoint status is invalid")
    pending_user_input = marker.get("pending_user_input")
    if not isinstance(pending_user_input, dict):
        raise RuntimeError("Approved tool checkpoint input is invalid")
    outbound_content_blocks = marker.get("outbound_content_blocks")
    if not isinstance(outbound_content_blocks, list) or any(
        not isinstance(block, dict) for block in outbound_content_blocks
    ):
        raise RuntimeError("Approved tool checkpoint output is invalid")
    return {
        "tool_call_id": tool_call_id,
        "result_sha256": result_sha256,
        "status": status,
        "pending_user_input": dict(pending_user_input),
        "outbound_content_blocks": [
            dict(block) for block in outbound_content_blocks
        ],
    }


def _approved_tool_dispatch_receipt(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any]:
    markers = session.metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    if not isinstance(markers, dict):
        raise RuntimeError("Approved tool checkpoint receipt is missing")
    receipt = markers.get(approval.approval_id)
    if not isinstance(receipt, dict):
        raise RuntimeError("Approved tool checkpoint receipt is missing")
    return receipt


def _remember_manual_reconciliation(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    approved_tool_receipt_sha256: str,
    result_content_sha256: str,
) -> None:
    marker: dict[str, Any] = {
        "version": 1,
        "reconciliation_run_id": (
            f"manual-reconciliation-{approval.approval_id}"
        ),
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "approved_tool_receipt_sha256": approved_tool_receipt_sha256,
        "result_content_sha256": result_content_sha256,
    }
    marker["marker_sha256"] = _json_sha256(marker)
    metadata = dict(session.metadata)
    existing = metadata.get(_MANUAL_RECONCILIATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = marker
    while len(markers) > _MAX_MANUAL_RECONCILIATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_MANUAL_RECONCILIATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def _manual_reconciliation_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, str] | None:
    markers = session.metadata.get(_MANUAL_RECONCILIATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        raise RuntimeError("Manual reconciliation marker is invalid")
    expected_fields = {
        "version",
        "reconciliation_run_id",
        "scope_sha256",
        "approved_tool_receipt_sha256",
        "result_content_sha256",
        "marker_sha256",
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Manual reconciliation marker schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Manual reconciliation marker version is invalid")
    if marker.get("reconciliation_run_id") != (
        f"manual-reconciliation-{approval.approval_id}"
    ):
        raise RuntimeError("Manual reconciliation marker run is invalid")
    marker_payload = dict(marker)
    marker_sha256 = str(marker_payload.pop("marker_sha256", "")).strip()
    if marker_sha256 != _json_sha256(marker_payload):
        raise RuntimeError("Manual reconciliation marker is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Manual reconciliation marker scope is invalid")
    for field_name in (
        "approved_tool_receipt_sha256",
        "result_content_sha256",
    ):
        digest = str(marker.get(field_name, "")).strip().lower()
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise RuntimeError(
                f"Manual reconciliation marker {field_name} is invalid"
            )
    return {
        "approved_tool_receipt_sha256": str(
            marker["approved_tool_receipt_sha256"]
        ),
        "result_content_sha256": str(marker["result_content_sha256"]),
    }


def _validate_reconciled_result_content(result_content: str) -> None:
    if not isinstance(result_content, str) or not result_content.strip():
        raise ValueError("Reconciled tool result content must be non-empty")
    if len(result_content.encode("utf-8")) > _MAX_RECONCILED_RESULT_BYTES:
        raise ValueError("Reconciled tool result content exceeds 16 KiB")


def _content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _manual_reconciliation_sibling_error(tool_call: ToolCall) -> str:
    return json.dumps(
        {
            "error": {
                "code": "manual_reconciliation_sibling_result_unavailable",
                "message": (
                    "The sibling tool outcome is unknown because no durable "
                    "receipt exists. It was not replayed during manual "
                    "reconciliation."
                ),
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
            },
            "ok": False,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _manual_reconciled_result_content(
    session: ChatSession,
    approval: ApprovalRequest,
) -> str:
    for assistant_index in range(len(session.history) - 1, -1, -1):
        message = session.history[assistant_index]
        if message.role != "assistant":
            continue
        if not any(
            tool_call.id == approval.tool_call_id
            and tool_call.name == approval.tool_name
            for tool_call in message.tool_calls
        ):
            continue
        for result in session.history[assistant_index + 1 :]:
            if (
                result.role == "tool"
                and result.tool_call_id == approval.tool_call_id
            ):
                return result.content_text
    raise RuntimeError("Manual reconciliation result content is missing")


def _remember_approval_continuation(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    result: AgentRunResult,
) -> None:
    response_sha256 = continuation_response_sha256(result.response.message)
    response_index = next(
        (
            index
            for index in range(len(session.history) - 1, -1, -1)
            if session.history[index].role == "assistant"
            and _message_sha256(session.history[index]) == response_sha256
        ),
        -1,
    )
    if response_index < 0:
        raise RuntimeError(
            "Approval continuation response is missing from session history"
        )
    receipt: dict[str, Any] = {
        "version": 1,
        "continuation_run_id": (
            f"approval-continuation-{approval.approval_id}"
        ),
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "response_index": response_index,
        "response_sha256": response_sha256,
        "history_length": len(session.history),
        "status": str(result.status or "completed"),
        "steps": max(int(result.steps), 1),
        "pending_user_input": (
            dict(result.pending_user_input)
            if isinstance(result.pending_user_input, dict)
            else None
        ),
        "outbound_content_blocks": [
            dict(block)
            for block in result.outbound_content_blocks or []
            if isinstance(block, dict)
        ],
    }
    receipt["receipt_sha256"] = _json_sha256(receipt)
    metadata = dict(session.metadata)
    existing = metadata.get(_APPROVAL_CONTINUATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = receipt
    while len(markers) > _MAX_APPROVAL_CONTINUATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_APPROVAL_CONTINUATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def _approval_continuation_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any] | None:
    markers = session.metadata.get(_APPROVAL_CONTINUATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        return None
    expected_fields = {
        "version",
        "continuation_run_id",
        "scope_sha256",
        "response_index",
        "response_sha256",
        "history_length",
        "status",
        "steps",
        "pending_user_input",
        "outbound_content_blocks",
        "receipt_sha256",
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Approval continuation checkpoint schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Approval continuation checkpoint version is invalid")
    if marker.get("continuation_run_id") != (
        f"approval-continuation-{approval.approval_id}"
    ):
        raise RuntimeError("Approval continuation checkpoint run is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Approval continuation checkpoint scope is invalid")
    receipt_payload = dict(marker)
    receipt_sha256 = str(receipt_payload.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != _json_sha256(receipt_payload):
        raise RuntimeError("Approval continuation checkpoint receipt is invalid")
    response_sha256 = str(marker.get("response_sha256", "")).strip().lower()
    if len(response_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in response_sha256
    ):
        raise RuntimeError("Approval continuation checkpoint digest is invalid")
    status = str(marker.get("status", "")).strip()
    if status not in {"completed", "waiting_for_input", "waiting_for_approval"}:
        raise RuntimeError("Approval continuation checkpoint status is invalid")
    try:
        steps = max(int(marker.get("steps", 1)), 1)
        response_index = int(marker.get("response_index", -1))
        history_length = int(marker.get("history_length", -1))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "Approval continuation checkpoint numeric fields are invalid"
        ) from exc
    if response_index < 0 or history_length <= response_index:
        raise RuntimeError("Approval continuation checkpoint history is invalid")
    pending_user_input = marker.get("pending_user_input")
    if pending_user_input is not None and not isinstance(pending_user_input, dict):
        raise RuntimeError("Approval continuation checkpoint input is invalid")
    outbound_content_blocks = marker.get("outbound_content_blocks")
    if not isinstance(outbound_content_blocks, list) or any(
        not isinstance(block, dict) for block in outbound_content_blocks
    ):
        raise RuntimeError("Approval continuation checkpoint output is invalid")
    return {
        "response_sha256": response_sha256,
        "status": status,
        "steps": steps,
        "response_index": response_index,
        "history_length": history_length,
        "pending_user_input": (
            dict(pending_user_input)
            if isinstance(pending_user_input, dict)
            else None
        ),
        "outbound_content_blocks": [
            dict(block) for block in outbound_content_blocks
        ],
    }


def _recover_continuation_from_session(
    session: ChatSession,
    *,
    response_sha256: str,
    status: str,
    steps: int,
    trace_run_id: str | None,
    response_index: int | None = None,
    history_length: int | None = None,
    pending_user_input: dict[str, Any] | None = None,
    outbound_content_blocks: list[dict[str, Any]] | None = None,
) -> SessionRunResult:
    if history_length is not None and len(session.history) != history_length:
        raise RuntimeError(
            "Completed approval continuation history length does not match"
        )
    if response_index is None:
        response_message = next(
            (
                message
                for message in reversed(session.history)
                if message.role == "assistant"
            ),
            None,
        )
    elif 0 <= response_index < len(session.history):
        response_message = session.history[response_index]
    else:
        response_message = None
    if response_message is None:
        raise RuntimeError(
            "Completed approval continuation has no assistant response"
        )
    if _message_sha256(response_message) != response_sha256:
        raise RuntimeError(
            "Completed approval continuation response digest does not match"
        )
    if status == "waiting_for_input" and pending_user_input is None:
        pending_user_input = _recover_pending_user_input(
            session.history,
            status=status,
        )
    response = LLMResponse(
        message=response_message,
        model="recovered",
        finish_reason="stop",
    )
    return SessionRunResult(
        session=session,
        agent_result=AgentRunResult(
            response=response,
            new_messages=[response_message],
            history=list(session.history),
            steps=max(int(steps), 1),
            compressed_summary=session.compressed_summary,
            outbound_content_blocks=list(outbound_content_blocks or []),
            status=status,
            pending_user_input=pending_user_input,
        ),
        trace_run_id=trace_run_id,
    )


def _approval_continuation_scope_sha256(
    approval: ApprovalRequest,
) -> str:
    return _json_sha256(
        {
            "user_id": approval.user_id,
            "session_name": approval.session_name,
            "job_id": approval.run_id,
            "approval_id": approval.approval_id,
            "step_id": approval.step_id,
            "tool_call_id": approval.tool_call_id,
            "tool_name": approval.tool_name,
            "arguments_sha256": approval.arguments_sha256,
        }
    )


def _json_sha256(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _recover_pending_user_input(
    history: Sequence[LLMMessage],
    *,
    status: str,
) -> dict[str, Any] | None:
    if status != "waiting_for_input":
        return None
    for message in reversed(history):
        if message.role != "tool":
            continue
        try:
            payload = json.loads(message.content_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("kind") != "user_input_request":
            continue
        request = result.get("request")
        if isinstance(request, dict):
            return dict(request)
    raise RuntimeError("Waiting user-input continuation metadata is unavailable")


def continuation_response_sha256(message: LLMMessage) -> str:
    return _message_sha256(message)
