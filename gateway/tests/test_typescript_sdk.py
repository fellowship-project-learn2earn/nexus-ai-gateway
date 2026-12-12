"""Acceptance: the TypeScript SDK (clients/typescript) against a real gateway server.

Runs clients/typescript/test/live.test.mjs under Node against the live_gateway fixture. Skipped when Node or the
SDK's build (clients/typescript/dist, from `npm run build`) is missing; CI builds it.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SDK = Path(__file__).resolve().parents[2] / "clients" / "typescript"
NODE = shutil.which("node")


@pytest.mark.skipif(not NODE, reason="node is not installed")
@pytest.mark.skipif(not (SDK / "dist" / "index.js").exists(), reason="clients/typescript is not built (npm run build)")
def test_typescript_sdk_against_the_gateway(live_gateway, tmp_path):
    base, upstream, quota = live_gateway
    env = {k: v for k, v in os.environ.items() if not k.startswith("BAALEBOS_")}
    env.update({"BAALEBOS_LIVE_URL": base, "BAALEBOS_CONFIG_DIR": str(tmp_path)})
    run = subprocess.run([NODE, "--test", str(SDK / "test" / "live.test.mjs")], cwd=SDK, env=env,
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "# skipped 0" in run.stdout and "# pass 2" in run.stdout, run.stdout

    assert len(quota.signups) == 1  # one key registered, saved, and reused by the second client
    assert json.loads((tmp_path / "credentials.json").read_text())["api_key"] == "minted-1"
    first = upstream.bodies("groq")[0]["messages"]
    assert first == [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]
