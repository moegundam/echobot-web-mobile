from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .policy import ToolExecutionContext


class ApprovalValidationError(ValueError):
    pass


@dataclass(slots=True)
class ApprovalRequest:
    approval_id: str
    user_id: str
    session_name: str
    run_id: str
    step_id: str
    tool_call_id: str
    tool_name: str
    arguments_sha256: str
    status: str
    created_at: str
    updated_at: str
    approved_by: str = ""
    required_actor_role: str = "operator"
    expires_at: str = ""


class ApprovalRequestStore:
    """Durable store for one-shot approvals without raw tool arguments."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        ttl_seconds: int = 900,
        now_factory: Callable[[], datetime] | None = None,
    ) -> None:
        if int(ttl_seconds) <= 0:
            raise ValueError("Approval TTL must be positive")
        self._path = Path(path) if path is not None else None
        self._ttl_seconds = int(ttl_seconds)
        self._now_factory = now_factory or (lambda: datetime.now(UTC))
        self._requests = self._load()
        self._lock = asyncio.Lock()

    async def create(
        self,
        *,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
        required_actor_role: str = "operator",
    ) -> ApprovalRequest:
        async with self._lock:
            now_value = self._now()
            now = _datetime_text(now_value)
            normalized_actor_role = str(required_actor_role or "").strip().lower()
            if normalized_actor_role not in {"operator", "admin"}:
                raise ValueError("required_actor_role must be operator or admin")
            request = ApprovalRequest(
                approval_id=uuid.uuid4().hex,
                user_id=context.user_id,
                session_name=context.session_name,
                run_id=context.run_id,
                step_id=context.step_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments_sha256=arguments_sha256,
                status="pending",
                created_at=now,
                updated_at=now,
                required_actor_role=normalized_actor_role,
                expires_at=_datetime_text(
                    now_value + timedelta(seconds=self._ttl_seconds)
                ),
            )
            self._requests[request.approval_id] = request
            await self._persist_locked()
            return replace(request)

    async def get(self, approval_id: str) -> ApprovalRequest | None:
        async with self._lock:
            request = self._requests.get(str(approval_id or "").strip())
            return replace(request) if request is not None else None

    async def list_requests(
        self,
        *,
        user_id: str | None = None,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        normalized_limit = max(int(limit), 1)
        async with self._lock:
            requests = [
                replace(request)
                for request in self._requests.values()
                if (user_id is None or request.user_id == user_id)
                and (session_name is None or request.session_name == session_name)
                and (status is None or request.status == status)
            ]
        requests.sort(
            key=lambda item: (item.updated_at, item.created_at, item.approval_id),
            reverse=True,
        )
        return requests[:normalized_limit]

    async def approve(
        self,
        approval_id: str,
        *,
        actor_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        role = _require_approval_role(actor_role)
        async with self._lock:
            request = self._require_request(approval_id)
            self._require_actor_scope(request, actor_user_id)
            if await self._expire_locked(request):
                raise ApprovalValidationError("Approval has expired.")
            if request.required_actor_role == "admin" and role != "admin":
                raise ApprovalValidationError("Approval requires an admin actor.")
            self._require_status(request, "pending")
            request.status = "approved"
            request.approved_by = actor_user_id
            request.updated_at = self._now_text()
            await self._persist_locked()
            return replace(request)

    async def reject(
        self,
        approval_id: str,
        *,
        actor_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        _require_approval_role(actor_role)
        async with self._lock:
            request = self._require_request(approval_id)
            self._require_actor_scope(request, actor_user_id)
            if await self._expire_locked(request):
                raise ApprovalValidationError("Approval has expired.")
            self._require_status(request, "pending")
            request.status = "rejected"
            request.approved_by = actor_user_id
            request.updated_at = self._now_text()
            await self._persist_locked()
            return replace(request)

    async def consume(
        self,
        approval_id: str,
        *,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
    ) -> ApprovalRequest:
        async with self._lock:
            request = self._require_request(approval_id)
            if await self._expire_locked(request):
                raise ApprovalValidationError("Approval has expired.")
            self._require_status(request, "approved")
            expected = (
                request.user_id,
                request.session_name,
                request.run_id,
                request.step_id,
                request.tool_call_id,
                request.tool_name,
                request.arguments_sha256,
            )
            actual = (
                context.user_id,
                context.session_name,
                context.run_id,
                context.step_id,
                tool_call_id,
                tool_name,
                arguments_sha256,
            )
            if actual != expected:
                raise ApprovalValidationError(
                    "Approval scope, tool call, or arguments do not match."
                )
            request.status = "consumed"
            request.updated_at = self._now_text()
            await self._persist_locked()
            return replace(request)

    def _require_request(self, approval_id: str) -> ApprovalRequest:
        normalized_id = str(approval_id or "").strip()
        request = self._requests.get(normalized_id)
        if request is None:
            raise ApprovalValidationError("Approval request was not found.")
        return request

    @staticmethod
    def _require_actor_scope(
        request: ApprovalRequest,
        actor_user_id: str,
    ) -> None:
        if request.user_id != actor_user_id:
            raise ApprovalValidationError(
                "Approval belongs to a different user scope."
            )

    async def _expire_locked(self, request: ApprovalRequest) -> bool:
        if request.status in {"consumed", "rejected", "expired"}:
            return request.status == "expired"
        try:
            expires_at = datetime.fromisoformat(request.expires_at)
        except (TypeError, ValueError):
            expires_at = datetime.min.replace(tzinfo=UTC)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if self._now() < expires_at:
            return False
        request.status = "expired"
        request.updated_at = self._now_text()
        await self._persist_locked()
        return True

    @staticmethod
    def _require_status(request: ApprovalRequest, expected: str) -> None:
        if request.status != expected:
            raise ApprovalValidationError(
                f"Approval is {request.status}, not {expected}."
            )

    def _load(self) -> dict[str, ApprovalRequest]:
        if self._path is None or not self._path.exists():
            return {}
        payload = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Approval store must be a JSON object.")
        requests: dict[str, ApprovalRequest] = {}
        for item in payload.get("approvals", []):
            if not isinstance(item, dict):
                continue
            request = ApprovalRequest(
                approval_id=str(item.get("approval_id", "")),
                user_id=str(item.get("user_id", "")),
                session_name=str(item.get("session_name", "")),
                run_id=str(item.get("run_id", "")),
                step_id=str(item.get("step_id", "0")),
                tool_call_id=str(item.get("tool_call_id", "")),
                tool_name=str(item.get("tool_name", "")),
                arguments_sha256=str(item.get("arguments_sha256", "")),
                status=str(item.get("status", "pending")),
                created_at=str(item.get("created_at", "")),
                updated_at=str(item.get("updated_at", "")),
                approved_by=str(item.get("approved_by", "")),
                required_actor_role=str(
                    item.get("required_actor_role", "operator")
                ),
                expires_at=str(item.get("expires_at", "")),
            )
            if request.approval_id:
                requests[request.approval_id] = request
        return requests

    async def _persist_locked(self) -> None:
        if self._path is None:
            return
        payload = {
            "version": 1,
            "approvals": [
                asdict(request)
                for request in sorted(
                    self._requests.values(),
                    key=lambda item: (item.created_at, item.approval_id),
                )
            ],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        await asyncio.to_thread(self._write_atomic, serialized)

    def _write_atomic(self, serialized: str) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(self._path.suffix + ".tmp")
        temporary.write_text(serialized, encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self._path)

    def _now(self) -> datetime:
        value = self._now_factory()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def _now_text(self) -> str:
        return _datetime_text(self._now())


def tool_arguments_sha256(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_approval_role(actor_role: str) -> str:
    role = str(actor_role or "").strip().lower()
    if role not in {"operator", "admin"}:
        raise ApprovalValidationError("Operator or admin approval is required.")
    return role


def _datetime_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


__all__ = [
    "ApprovalRequest",
    "ApprovalRequestStore",
    "ApprovalValidationError",
    "tool_arguments_sha256",
]
