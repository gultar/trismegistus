"""Importing this package registers every tool in REGISTRY (order = order shown to the model)."""

from . import terminal, files, web, browser, research, vision, todo, notes, memory, clarify, skills, delegate  # noqa: F401
from . import remote_tool, ssh_tool  # noqa: F401  (/ssh, ssh)
from .base import REGISTRY, Tool, ToolContext

__all__ = ["REGISTRY", "Tool", "ToolContext"]
