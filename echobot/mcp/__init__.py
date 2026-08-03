"""Native Model Context Protocol client integration."""

from .client import (
    MCPClientError,
    MCPClientFactoryProtocol,
    MCPClientProtocol,
    OfficialMCPClientFactory,
)
from .manager import MCPHealthSnapshot, MCPRuntimeManager
from .models import (
    MCPAllowedTool,
    MCPDiscoveredTool,
    MCPProfileValidationError,
    MCPServerProfile,
)
from .profiles import MCPProfileConflictError, MCPProfileRepository
from .tools import MCPToolAdapter

__all__ = [
    "MCPAllowedTool",
    "MCPClientError",
    "MCPClientFactoryProtocol",
    "MCPClientProtocol",
    "MCPDiscoveredTool",
    "MCPHealthSnapshot",
    "MCPProfileConflictError",
    "MCPProfileRepository",
    "MCPProfileValidationError",
    "MCPRuntimeManager",
    "MCPServerProfile",
    "MCPToolAdapter",
    "OfficialMCPClientFactory",
]
