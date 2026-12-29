"""Approval result types and the exact warnings shown to the operator."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..runtime.session_runner import SessionRunResult
from ..tools import ApprovalRequest
from .durable_runs import DurableAgentRun


@dataclass(slots=True)
class ApprovalResumeOutcome:
    approval: ApprovalRequest
    durable_run: DurableAgentRun
    status: str
    execution: SessionRunResult | None = None
    pending_user_input: dict[str, Any] | None = None


APPROVAL_CONTINUATION_RETRY_WARNING = (
    "The model provider may already have produced or billed the missing "
    "response. This authorization permits one new continuation attempt; it "
    "does not re-run the approved tool."
)

APPROVED_TOOL_RESULT_RECONCILIATION_WARNING = (
    "The approved tool may already have changed local or external state. "
    "This operation records only an operator-verified result; it does not "
    "execute the approved tool or replay any sibling tool calls. The original "
    "outcomes of sibling calls remain unknown. The supplied result will be "
    "sent to the model when the job is resumed."
)


@dataclass(slots=True)
class ContinuationRetryAuthorization:
    approval_id: str
    job_id: str
    session_name: str
    durable_run: DurableAgentRun
    status: str = "ready_for_retry"
    warning: str = APPROVAL_CONTINUATION_RETRY_WARNING


@dataclass(slots=True)
class ToolResultReconciliationAuthorization:
    approval_id: str
    job_id: str
    session_name: str
    durable_run: DurableAgentRun
    status: str = "result_confirmed"
    warning: str = APPROVED_TOOL_RESULT_RECONCILIATION_WARNING
