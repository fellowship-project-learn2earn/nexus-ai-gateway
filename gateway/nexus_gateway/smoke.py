"""Smoke-test a deployment, and check which backend serves each path during the n8n -> gateway cut-over.

    nexus-gateway-smoke https://gateway.example --stage a            # key from BAALEBOS_SMOKE_KEY
    nexus-gateway-smoke https://staging.example --stage b --signup   # registers a throwaway key first

Stages (see docs/CUTOVER.md):
    before   /webhook/baalebos-ai* served by n8n; no /v1 yet
    a        /v1/* served by the gateway; /webhook/baalebos-ai* still n8n
    b        everything served by the gateway (also: a staging hostname pointed straight at the gateway)
    rollback same expectations as "before"

The gateway stamps every response with `x-baalebos-gateway`; n8n does not. That header is how each path's
backend is told apart. Chat checks need a key (BAALEBOS_SMOKE_KEY, --key, or --signup); without one, only the
unauthenticated checks run. With a key, three requests count against its daily quota (legacy chat, /v1 chat and
/v1 stream; /v1/models and the bad-key probes count nothing). The master key has no quota.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import httpx

STAGES = {
    # stage: (backend expected on the legacy paths, backend expected on /v1; None = no /v1 route)
    "before": ("n8n", None),
    "rollback": ("n8n", None),
    "a": ("n8n", "gateway"),
    "b": ("gateway", "gateway"),
}
PROMPT = "Reply with the single word: pong"
BAD_KEY = "smoke-test-invalid-key"


class CheckFailed(Exception):
    pass


@dataclass
class Report:
    lines: List[str] = field(default_factory=list)
    failures: int = 0

    def run(self, name: str, fn: Callable[[], str]) -> None:
        started = time.monotonic()
        try:
            detail = fn()
            status = "PASS"
        except CheckFailed as exc:
            detail, status = str(exc), "FAIL"
            self.failures += 1
        except httpx.HTTPError as exc:
            detail, status = f"{type(exc).__name__}: {exc}", "FAIL"
            self.failures += 1
        ms = (time.monotonic() - started) * 1000
        line = f"{status}  {name:<34} {ms:6.0f} ms  {detail}"
        self.lines.append(line)
        print(line, flush=True)


def backend_of(resp: httpx.Response) -> str:
    return "gateway" if "x-baalebos-gateway" in resp.headers else "n8n"


def expect_backend(resp: httpx.Response, expected: Optional[str]) -> str:
    got = backend_of(resp)
    if expected and got != expected:
        raise CheckFailed(f"served by {got}, expected {expected} (HTTP {resp.status_code})")
    return got


def need(cond: bool, message: str) -> None:
    if not cond:
        raise CheckFailed(message)


def body(resp: httpx.Response):
    try:
        return resp.json()
    except ValueError:
        return None


def run(base: str, stage: str, key: Optional[str], signup: bool, timeout: float,
        transport: Optional[httpx.BaseTransport] = None) -> int:
    base = base.rstrip("/")
    legacy_backend, v1_backend = STAGES[stage]
    legacy = f"{base}/webhook/baalebos-ai"
    v1 = f"{base}/v1"
    report = Report()
    print(f"Smoke test of {base}, stage {stage!r}: legacy paths -> {legacy_backend}, "
          f"/v1 -> {v1_backend or 'absent'}", flush=True)

    with httpx.Client(timeout=timeout, transport=transport, headers={"User-Agent": "nexus-gateway-smoke"}) as http:
        def legacy_health():
            r = http.get(f"{legacy}-health")
            who = expect_backend(r, legacy_backend)
            need(r.status_code == 200 and (body(r) or {}).get("status") == "ok",
                 f"HTTP {r.status_code}: {r.text[:120]}")
            return who

        def legacy_rejects_bad_key():
            r = http.post(legacy, json={"message": "hi"}, headers={"x-api-key": BAD_KEY})
            who = expect_backend(r, legacy_backend)
            need(r.status_code == 401, f"expected 401, got HTTP {r.status_code}")
            return who

        report.run("legacy health", legacy_health)
        report.run("legacy rejects a bad key", legacy_rejects_bad_key)

        if v1_backend is None:
            def no_v1():
                r = http.post(f"{v1}/chat/completions", json={"model": "auto", "messages": []},
                              headers={"Authorization": f"Bearer {BAD_KEY}"})
                who = expect_backend(r, "n8n")
                need(r.status_code in (404, 405), f"expected no /v1 route, got HTTP {r.status_code}")
                return f"{who}, HTTP {r.status_code} (SDK 1.2+ falls back to the legacy API)"

            report.run("no /v1 route yet", no_v1)
        else:
            def gateway_health():
                r = http.get(f"{base}/health")
                expect_backend(r, "gateway")
                data = body(r) or {}
                need(r.status_code == 200, f"HTTP {r.status_code}: {r.text[:120]}")
                need(data.get("providers_available", 0) > 0, f"no provider available: {data}")
                return (f"{data.get('status')}, version {data.get('version')}, "
                        f"{data.get('providers_available')}/{data.get('providers_configured')} providers")

            def v1_rejects_bad_key():
                r = http.post(f"{v1}/chat/completions", json={"model": "auto", "messages": [
                    {"role": "user", "content": "hi"}]}, headers={"Authorization": f"Bearer {BAD_KEY}"})
                expect_backend(r, "gateway")
                need(r.status_code == 401 and isinstance((body(r) or {}).get("error"), dict),
                     f"expected a 401 OpenAI error, got HTTP {r.status_code}")
                return "401 invalid key"

            report.run("gateway /health", gateway_health)
            report.run("/v1 rejects a bad key", v1_rejects_bad_key)

        if signup and not key:
            def do_signup():
                nonlocal key
                r = http.post(f"{legacy}-signup")
                who = expect_backend(r, legacy_backend)
                need(r.status_code == 200 and (body(r) or {}).get("api_key"), f"HTTP {r.status_code}: {r.text[:120]}")
                key = body(r)["api_key"]
                return f"{who}, key {key[:6]}..."

            report.run("signup", do_signup)

        if not key:
            print("SKIP  chat checks: no key (set BAALEBOS_SMOKE_KEY, or pass --key or --signup)", flush=True)
        else:
            def legacy_chat():
                r = http.post(legacy, json={"message": PROMPT, "temperature": 0}, headers={"x-api-key": key})
                who = expect_backend(r, legacy_backend)
                data = body(r) or {}
                need(r.status_code == 200 and data.get("success") and data.get("text"),
                     f"HTTP {r.status_code}: {r.text[:160]}")
                return f"{who}, {data.get('usedModel')}: {data['text'].strip()[:40]!r}"

            report.run("legacy chat", legacy_chat)

            if v1_backend is not None:
                auth = {"Authorization": f"Bearer {key}"}

                def models():
                    r = http.get(f"{v1}/models", headers=auth)
                    expect_backend(r, "gateway")
                    ids = [m.get("id") for m in (body(r) or {}).get("data", [])]
                    need(r.status_code == 200 and "auto" in ids, f"HTTP {r.status_code}: {r.text[:120]}")
                    return f"{len(ids)} models"

                def v1_chat():
                    r = http.post(f"{v1}/chat/completions", headers=auth, json={
                        "model": "auto", "temperature": 0, "messages": [{"role": "user", "content": PROMPT}]})
                    expect_backend(r, "gateway")
                    data = body(r) or {}
                    need(r.status_code == 200 and data.get("choices"), f"HTTP {r.status_code}: {r.text[:160]}")
                    text = data["choices"][0]["message"].get("content") or ""
                    return f"{data.get('model')}: {text.strip()[:40]!r}"

                def v1_stream():
                    pieces, done = [], False
                    with http.stream("POST", f"{v1}/chat/completions", headers=auth, json={
                            "model": "auto", "temperature": 0, "stream": True,
                            "messages": [{"role": "user", "content": PROMPT}]}) as r:
                        expect_backend(r, "gateway")
                        need(r.status_code == 200, f"HTTP {r.status_code}: {r.read()[:160]!r}")
                        need(r.headers.get("content-type", "").startswith("text/event-stream"),
                             f"content-type {r.headers.get('content-type')}")
                        for line in r.iter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                done = True
                                break
                            event = json.loads(data)
                            need("error" not in event, f"error event: {event.get('error')}")
                            for choice in event.get("choices") or []:
                                pieces.append((choice.get("delta") or {}).get("content") or "")
                    need(done, "stream ended without [DONE]")
                    return f"{len(pieces)} chunks: {''.join(pieces).strip()[:40]!r}"

                report.run("/v1/models", models)
                report.run("/v1 chat", v1_chat)
                report.run("/v1 streaming chat", v1_stream)

    verdict = "all checks passed" if not report.failures else f"{report.failures} check(s) failed"
    print(f"\n{verdict}", flush=True)
    return 1 if report.failures else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="nexus-gateway-smoke", description=__doc__.split("\n\n")[0])
    parser.add_argument("base_url", help="the public origin, e.g. https://gateway.example (no path)")
    parser.add_argument("--stage", choices=sorted(STAGES), required=True,
                        help="which cut-over stage to verify (see docs/CUTOVER.md)")
    parser.add_argument("--key", default=os.getenv("BAALEBOS_SMOKE_KEY"),
                        help="API key for the chat checks (default: $BAALEBOS_SMOKE_KEY; prefer the env var, "
                             "which stays out of shell history)")
    parser.add_argument("--signup", action="store_true", help="register a new key and use it (when no key is set)")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per request (default 60)")
    args = parser.parse_args(argv)
    if not args.base_url.startswith(("http://", "https://")):
        parser.error("base_url must start with http:// or https://")
    return run(args.base_url, args.stage, args.key, args.signup, args.timeout)


if __name__ == "__main__":
    sys.exit(main())
