"""The Docker sandbox for real: commands run in the container, which has no network, sees only the project
folder, writes files as you, is killed on timeout and is removed afterwards. Skipped without a Docker daemon
(CI's Linux runners have one)."""
import os
import subprocess

import pytest

from baalebos_ai.agent import DockerSandbox, docker_status

pytestmark = pytest.mark.docker

IMAGE = "alpine:3.20"


@pytest.fixture(scope="module")
def docker():
    ok, detail = docker_status()
    if not ok:
        pytest.skip(f"Docker: {detail}")


@pytest.fixture
def box(docker, tmp_path):
    (tmp_path / "hello.txt").write_text("from the host\n")
    with DockerSandbox(tmp_path, IMAGE) as sandbox:
        yield sandbox, tmp_path


def test_runs_in_the_project_folder_and_writes_as_you(box):
    sandbox, root = box
    result = sandbox.run("cat hello.txt && echo made > out.txt && pwd && id -u", 30)
    assert result.code == 0
    lines = result.output.splitlines()
    assert lines[:2] == ["from the host", "/workspace"]
    assert (root / "out.txt").read_text() == "made\n"
    if hasattr(os, "getuid"):
        assert lines[2] == str(os.getuid())
        assert (root / "out.txt").stat().st_uid == os.getuid()


def test_has_no_network_and_no_capabilities(box):
    sandbox, _ = box
    assert sandbox.run("ls /sys/class/net", 30).output.split() == ["lo"]
    assert sandbox.run("wget -q -T 3 -O- http://1.1.1.1", 30).code != 0
    caps = sandbox.run("grep CapEff /proc/self/status", 30).output.split()
    assert caps[-1] == "0000000000000000"


def test_timeouts_kill_the_command(box):
    sandbox, _ = box
    result = sandbox.run("sleep 30", 2)
    assert result.timed_out and result.code == 137


def test_container_is_removed_after_use(docker, tmp_path):
    sandbox = DockerSandbox(tmp_path, IMAGE)
    with sandbox:
        assert sandbox.run("true", 10).code == 0
    listed = subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"name={sandbox.name}"], capture_output=True,
                            text=True)
    assert listed.stdout.strip() == ""
