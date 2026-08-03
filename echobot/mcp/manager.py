from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..secrets import SecretStore, SecretStoreError
from .client import MCPClientError, MCPClientFactoryProtocol
from .models import MCPDiscoveredTool, MCPServerProfile
from .profiles import MCPProfileRepository
from .tools import MCPToolAdapter


@dataclass(frozen=True, slots=True)
class MCPHealthSnapshot:
    status: str = "unknown"
    checked_at: str = ""
    latency_ms: int = 0
    tool_count: int = 0
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "checked_at": self.checked_at,
            "latency_ms": self.latency_ms,
            "tool_count": self.tool_count,
            "error_code": self.error_code,
        }


class MCPRuntimeManager:
    """Own MCP profiles, discovery, health, and policy-wrapped adapters."""

    def __init__(
        self,
        repository: MCPProfileRepository,
        client_factory: MCPClientFactoryProtocol,
        secret_store: SecretStore,
    ) -> None:
        self._repository = repository
        self._client_factory = client_factory
        self._secret_store = secret_store
        self._health: dict[str, MCPHealthSnapshot] = {}
        self._health_lock = asyncio.Lock()

    def tool_adapters(self) -> list[MCPToolAdapter]:
        adapters: list[MCPToolAdapter] = []
        for profile in self._repository.list_profiles():
            if not profile.enabled:
                continue
            discovered = {tool.name: tool for tool in profile.discovered_tools}
            for allowed_tool in profile.allowed_tools:
                discovered_tool = discovered.get(allowed_tool.name)
                if discovered_tool is None:
                    continue
                adapters.append(
                    MCPToolAdapter(
                        manager=self,
                        profile=profile,
                        discovered_tool=discovered_tool,
                        allowed_tool=allowed_tool,
                    )
                )
        return adapters

    async def list_profiles(self) -> list[dict[str, Any]]:
        profiles = await asyncio.to_thread(self._repository.list_profiles)
        return [await self._public_profile(profile) for profile in profiles]

    async def get_profile(self, profile_id: str) -> dict[str, Any]:
        profile = await asyncio.to_thread(self._repository.get, profile_id)
        return await self._public_profile(profile)

    async def create_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        profile = await asyncio.to_thread(self._repository.create, payload)
        return await self._public_profile(profile)

    async def update_profile(
        self,
        profile_id: str,
        payload: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        profile = await asyncio.to_thread(
            self._repository.update,
            profile_id,
            payload,
            expected_revision=expected_revision,
        )
        return await self._public_profile(profile)

    async def delete_profile(
        self,
        profile_id: str,
        *,
        expected_revision: int | None = None,
    ) -> None:
        await asyncio.to_thread(
            self._repository.delete,
            profile_id,
            expected_revision=expected_revision,
        )
        async with self._health_lock:
            self._health.pop(profile_id, None)

    async def discover(self, profile_id: str) -> dict[str, Any]:
        profile = await asyncio.to_thread(self._repository.get, profile_id)
        started = asyncio.get_running_loop().time()
        try:
            self._client_factory.check_maintenance_access(profile)
            tools = await self._client_factory.list_tools(
                profile,
                maintenance=True,
            )
            updated = await asyncio.to_thread(
                self._repository.replace_discovered_tools,
                profile.profile_id,
                tools,
                expected_revision=profile.revision,
            )
        except MCPClientError as exc:
            await self._record_health(
                profile.profile_id,
                status="error",
                started=started,
                error_code=exc.code,
            )
            raise
        await self._record_health(
            profile.profile_id,
            status="ok",
            started=started,
            tool_count=len(tools),
        )
        return await self._public_profile(updated)

    async def check_health(self, profile_id: str) -> dict[str, Any]:
        profile = await asyncio.to_thread(self._repository.get, profile_id)
        started = asyncio.get_running_loop().time()
        try:
            self._client_factory.check_maintenance_access(profile)
        except MCPClientError as exc:
            await self._record_health(
                profile.profile_id,
                status="error",
                started=started,
                error_code=exc.code,
            )
            raise
        try:
            tools = await self._client_factory.list_tools(
                profile,
                maintenance=True,
            )
        except MCPClientError as exc:
            snapshot = await self._record_health(
                profile.profile_id,
                status="error",
                started=started,
                error_code=exc.code,
            )
            return snapshot.to_dict()
        snapshot = await self._record_health(
            profile.profile_id,
            status="ok",
            started=started,
            tool_count=len(tools),
        )
        return snapshot.to_dict()

    async def health_snapshot(self, profile_id: str) -> dict[str, Any]:
        await asyncio.to_thread(self._repository.get, profile_id)
        async with self._health_lock:
            return self._health.get(profile_id, MCPHealthSnapshot()).to_dict()

    async def call_tool(
        self,
        profile_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        profile = await asyncio.to_thread(self._repository.get, profile_id)
        if not profile.enabled:
            raise MCPClientError("profile_disabled")
        allowed_names = {tool.name for tool in profile.allowed_tools}
        discovered_names = {tool.name for tool in profile.discovered_tools}
        if tool_name not in allowed_names or tool_name not in discovered_names:
            raise MCPClientError("tool_not_allowed")
        return await self._client_factory.call_tool(profile, tool_name, arguments)

    async def _public_profile(self, profile: MCPServerProfile) -> dict[str, Any]:
        configured = False
        configuration_error = False
        if profile.secret_ref:
            try:
                metadata = await asyncio.to_thread(
                    self._secret_store.metadata,
                    profile.secret_ref,
                )
                configured = metadata.configured
            except SecretStoreError:
                configuration_error = True
        payload = profile.to_public_dict(secret_configured=configured)
        payload["secret_configuration_error"] = configuration_error
        async with self._health_lock:
            payload["health"] = self._health.get(
                profile.profile_id,
                MCPHealthSnapshot(),
            ).to_dict()
        return payload

    async def _record_health(
        self,
        profile_id: str,
        *,
        status: str,
        started: float,
        tool_count: int = 0,
        error_code: str = "",
    ) -> MCPHealthSnapshot:
        elapsed = max(asyncio.get_running_loop().time() - started, 0.0)
        snapshot = MCPHealthSnapshot(
            status=status,
            checked_at=datetime.now(timezone.utc).isoformat(),
            latency_ms=int(elapsed * 1000),
            tool_count=tool_count,
            error_code=error_code,
        )
        async with self._health_lock:
            self._health[profile_id] = snapshot
        return snapshot


__all__ = ["MCPHealthSnapshot", "MCPRuntimeManager"]
