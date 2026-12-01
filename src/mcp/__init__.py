"""MCP 服务模块。

对外提供闲鱼监控结果的只读查询能力，供 AI Agent 通过 MCP 协议访问。
"""

from src.infrastructure.config.settings import MCPSettings

mcp_settings = MCPSettings()

__all__ = ["auth", "server", "tools"]
