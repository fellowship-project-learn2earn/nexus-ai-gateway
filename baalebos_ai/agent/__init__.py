"""The coding agent behind `ai agent`: a bounded tool-calling loop (loop.py), workspace tools confined to the
project folder (tools.py), approval rules (permissions.py) and the Docker sandbox for commands (sandbox.py)."""

from .loop import Agent, AgentResult
from .permissions import Permissions
from .sandbox import DockerSandbox, HostRunner, docker_status, pick_image
from .tools import Toolbox, ToolError, Workspace

__all__ = ["Agent", "AgentResult", "DockerSandbox", "HostRunner", "Permissions", "ToolError", "Toolbox",
           "Workspace", "docker_status", "pick_image"]
