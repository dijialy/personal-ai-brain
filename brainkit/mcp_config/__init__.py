"""用户级 Brain MCP 客户端配置检查与安全合并包。"""

from brainkit.mcp_config.cli import main
from brainkit.mcp_config.config import (
    DEFAULT_SERVER_NAME,
    SUPPORTED_TARGETS,
    TARGET_SPECS,
    ConfigBackups,
    TargetSpec,
    build_expected_entry,
    editable_install_status,
    manage_mcp_configs,
    resolve_python_cmd,
    validate_server_name,
)

__all__ = [
    "DEFAULT_SERVER_NAME",
    "SUPPORTED_TARGETS",
    "TARGET_SPECS",
    "ConfigBackups",
    "TargetSpec",
    "build_expected_entry",
    "editable_install_status",
    "main",
    "manage_mcp_configs",
    "resolve_python_cmd",
    "validate_server_name",
]
