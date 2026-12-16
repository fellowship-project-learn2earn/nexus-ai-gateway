"""Where the agent's shell commands run: a throwaway Docker container (the sandbox) or, without Docker, this
machine (every command then needs your approval or an allowlist match).

The container sees only the project folder (mounted at /workspace), has no network unless you ask for it,
drops every Linux capability, cannot gain privileges, and is capped in processes, memory and CPU. It is
removed when the agent finishes. File reads and edits are done by the agent's own tools on the same folder,
confined to it, so they work identically with or without the sandbox.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

__all__ = ["CommandResult", "DockerSandbox", "HostRunner", "docker_status", "pick_image", "truncate_output"]

MAX_OUTPUT_CHARS = 12_000


class CommandResult:
    def __init__(self, code: int, output: str, timed_out: bool = False):
        self.code, self.output, self.timed_out = code, output, timed_out

    def render(self) -> str:
        head = "[timed out]\n" if self.timed_out else ""
        return f"{head}exit code {self.code}\n{truncate_output(self.output)}"


def truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep the head and the tail (where errors usually are) of long command output."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - limit:,} characters omitted ...]\n{text[-half:]}"


def docker_status() -> Tuple[bool, str]:
    """(usable, detail)."""
    exe = shutil.which("docker")
    if not exe:
        return False, "not installed: the agent asks before every command instead"
    try:
        out = subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"docker did not answer ({exc})"
    if out.returncode != 0:
        reason = (out.stderr or out.stdout).strip().splitlines()[-1:] or ["daemon not running"]
        return False, f"daemon not reachable: {reason[0][:120]}"
    return True, f"server {out.stdout.strip()}"


def pick_image(root: Path) -> str:
    """A sensible default image for the project's language (override with --image or agent.image)."""
    has = lambda *names: any((root / n).exists() for n in names)  # noqa: E731
    if has("pyproject.toml", "requirements.txt", "setup.py", "Pipfile"):
        return "python:3.12-slim"
    if has("package.json"):
        return "node:22-slim"
    if has("go.mod"):
        return "golang:1.23"
    if has("Cargo.toml"):
        return "rust:1-slim"
    if has("pom.xml", "build.gradle", "build.gradle.kts"):
        return "eclipse-temurin:21-jdk"
    return "debian:bookworm-slim"


class HostRunner:
    """Runs commands directly on this machine, in the project root."""

    sandboxed = False
    description = "this machine (no sandbox)"

    def __init__(self, root: Path):
        self.root = root.resolve()

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def run(self, command: str, timeout: int) -> CommandResult:
        shell = ["cmd.exe", "/c"] if os.name == "nt" else [os.environ.get("SHELL") or "/bin/sh", "-c"]
        try:
            out = subprocess.run([*shell, command], cwd=str(self.root), capture_output=True, text=True,
                                 timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            text = (exc.stdout or "") if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
            return CommandResult(124, text, timed_out=True)
        return CommandResult(out.returncode, (out.stdout or "") + (out.stderr or ""))

    def __enter__(self) -> "HostRunner":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


class DockerSandbox:
    """One container per agent session; each command is a `docker exec` into it."""

    sandboxed = True

    def __init__(self, root: Path, image: str, network: bool = False, memory: str = "2g", cpus: str = "2",
                 pids: int = 256, docker: str = "docker"):
        self.root, self.image, self.network = root.resolve(), image, network  # docker -v needs an absolute path
        self.memory, self.cpus, self.pids, self.docker = memory, cpus, pids, docker
        self.name = f"baalebos-agent-{uuid.uuid4().hex[:12]}"
        self.started = False

    @property
    def description(self) -> str:
        return f"Docker sandbox ({self.image}, network {'on' if self.network else 'off'})"

    def run_args(self) -> List[str]:
        """The `docker run` command line. Kept separate so its hardening can be checked without Docker."""
        args = [
            self.docker, "run", "-d", "--rm", "--name", self.name,
            "--network", "bridge" if self.network else "none",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(self.pids),
            "--memory", self.memory,
            "--cpus", self.cpus,
            "-e", "HOME=/tmp",
            "-v", f"{self.root}:/workspace",
            "-w", "/workspace",
        ]
        if hasattr(os, "getuid"):  # files the agent creates stay yours, not root's
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        return args + [self.image, "sleep", "infinity"]

    def exec_args(self, command: str, timeout: int) -> List[str]:
        # `timeout` inside the container stops the command itself, not just our wait for it
        return [self.docker, "exec", "-w", "/workspace", self.name, "sh", "-c",
                f"if command -v timeout >/dev/null 2>&1; then exec timeout -s KILL {int(timeout)} sh -c \"$0\"; "
                f"else exec sh -c \"$0\"; fi", command]

    def start(self) -> None:
        if self.started:
            return
        pull = subprocess.run([self.docker, "image", "inspect", self.image], capture_output=True, text=True)
        if pull.returncode != 0:
            fetched = subprocess.run([self.docker, "pull", self.image], capture_output=True, text=True, timeout=600)
            if fetched.returncode != 0:
                raise RuntimeError(f"could not pull {self.image}: {fetched.stderr.strip()[-300:]}")
        out = subprocess.run(self.run_args(), capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            raise RuntimeError(f"could not start the sandbox: {out.stderr.strip()[-300:]}")
        self.started = True

    def run(self, command: str, timeout: int) -> CommandResult:
        if not self.started:
            self.start()
        try:
            out = subprocess.run(self.exec_args(command, timeout), capture_output=True, text=True,
                                 timeout=timeout + 15, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return CommandResult(124, "", timed_out=True)
        timed_out = out.returncode == 137 and timeout > 0
        return CommandResult(out.returncode, (out.stdout or "") + (out.stderr or ""), timed_out=timed_out)

    def stop(self) -> None:
        if self.started:
            subprocess.run([self.docker, "rm", "-f", self.name], capture_output=True, text=True, timeout=60)
            self.started = False

    def __enter__(self) -> "DockerSandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def make_runner(root: Path, mode: str, image: Optional[str], network: bool):
    """mode: auto (Docker when usable), docker (required), off (this machine)."""
    if mode == "off":
        return HostRunner(root)
    ok, detail = docker_status()
    if not ok:
        if mode == "docker":
            raise RuntimeError(f"--sandbox needs Docker, and Docker is {detail}")
        return HostRunner(root)
    return DockerSandbox(root, image or pick_image(root), network=network)
