"""Native Model Context Protocol client integration."""

from .client import (
    MCPClientError,
    MCPClientFactoryProtocol,
    MCPClientProtocol,
    OfficialMCPClientFactory,
)
from .maintenance_policy import MCPMaintenancePolicy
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
    "MCPMaintenancePolicy",
    "MCPProfileConflictError",
    "MCPProfileRepository",
    "MCPProfileValidationError",
    "MCPRuntimeManager",
    "MCPServerProfile",
    "MCPToolAdapter",
    "OfficialMCPClientFactory",
]
