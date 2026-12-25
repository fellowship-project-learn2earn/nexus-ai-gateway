"""The agent loop: ask the model, run the tools it calls, feed the results back, until it answers in plain text
or a budget runs out.

Two protocols:

* **native**: OpenAI ``tools`` / ``tool_calls`` through ``/v1`` (the gateway sends tool requests only to
  providers that support them, and translates for Gemini and Cohere);
* **json**: when no tool-capable provider is available (HTTP 400 ``unsupported_feature``) or the gateway serves
  only the legacy API, the tools are described in the system prompt and the model replies with one JSON object
  per step, parsed leniently.

The loop pins the provider that answered first for the rest of the run (consistent behaviour, warm cache) and
lets go of it when that provider is rate-limited or down.
"""
from __future__ import annotations

import contextlib
import json
import platform
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, ContextManager, Dict, List, Optional

from ..exceptions import (
    BaalebosAPIError,
    BaalebosConfigError,
    BaalebosRateLimitError,
    BaalebosRequestError,
    BaalebosStructuredOutputError,
)
from ..profiles import SWITCHABLE, Backend, GatewayBackend, text_of
from ..structured import extract_json
from .tools import READ_ONLY, Toolbox

__all__ = ["Agent", "AgentResult", "SYSTEM_PROMPT", "fit_messages", "strip_private"]

KEEP_FULL_TURNS = 4
COMPACT_CHARS = 400

SYSTEM_PROMPT = """You are a careful coding agent working in the user's project at {root} ({os}).
You act through tools. Work in small, verifiable steps:
1. Understand: list, search and read the relevant files before changing anything.
2. Change: make focused edits with edit_file (exact text, enough context to be unique), apply_patch (a unified
   diff, for several changes at once) or write_file (new files).
3. Verify: run the project's tests, linters or build with run_command, and fix what fails.
4. Finish: reply WITHOUT calling a tool, with a short summary of what you changed and how you verified it.
Rules:
- Stay inside the project folder. Never print or exfiltrate secrets (.env files, keys, tokens).
- Commands run {where}; the network is {network}. Don't run long-lived servers or interactive programs.
- If the user denies an edit or a command, don't retry the same thing; explain or choose another way.
- Prefer the project's existing conventions, tools and style. Keep changes minimal and complete."""

JSON_PROTOCOL = """
You cannot call tools natively here. Instead, reply with exactly ONE JSON object and nothing else:
  {{"tool": "<name>", "arguments": {{...}}}}   to use a tool, or
  {{"final": "<your summary for the user>"}}  when you are done.
After each tool call you will receive its result. Available tools:
{tools}"""


@dataclass
class AgentResult:
    final: str = ""
    steps: int = 0
    requests: int = 0
    tokens: int = 0
    stopped: str = ""          # why it stopped early, if it did ("max_steps", "max_requests", "provider_error", ...)
    error: str = ""            # the provider error behind stopped == "provider_error"
    protocol: str = "native"
    model: Optional[str] = None
    messages: List[dict] = field(default_factory=list)


class Agent:
    def __init__(self, backend: Backend, toolbox: Toolbox, *, max_steps: int = 25, max_requests: int = 60,
                 max_tokens: int = 0, protocol: str = "auto", where: str = "on this machine", network: str = "on",
                 on_step: Optional[Callable[[str, str], None]] = None,
                 on_messages: Optional[Callable[[List[dict]], None]] = None,
                 confirm_continue: Optional[Callable[[], bool]] = None, retries: int = 2,
                 rate_limit_wait: float = 120.0,
                 context_chars: int = 120_000, sleep: Callable[[float], None] = time.sleep,
                 busy: Optional[Callable[[], ContextManager[Any]]] = None):
        self.backend = backend
        self.busy = busy or contextlib.nullcontext  # e.g. a spinner shown while the model thinks
        self.retries = max(0, retries)
        self.rate_limit_wait = max(0.0, rate_limit_wait)
        self.context_chars = context_chars
        self.sleep = sleep
        self.toolbox = toolbox
        self.max_steps, self.max_requests, self.max_tokens = max_steps, max_requests, max_tokens
        self.protocol = "native" if protocol == "auto" else protocol
        self.where, self.network = where, network
        self.on_step = on_step or (lambda kind, text: None)
        self.on_messages = on_messages or (lambda msgs: None)
        self.confirm_continue = confirm_continue
        self.pinned: Optional[str] = None
        self.result = AgentResult()

    # ---- prompts ----
    def system_prompt(self) -> str:
        text = SYSTEM_PROMPT.format(root=self.toolbox.ws.root, os=f"{platform.system()} {platform.release()}",
                                    where=self.where, network=self.network)
        if self.protocol == "json":
            described = "\n".join(
                f"- {t['function']['name']}: {t['function']['description']} "
                f"arguments: {json.dumps(t['function']['parameters'].get('properties', {}))}"
                for t in self.toolbox.specs())
            text += JSON_PROTOCOL.format(tools=described)
        return text

    # ---- one model call ----
    def _complete(self, messages: List[dict]) -> Dict[str, Any]:
        if self.result.requests >= self.max_requests:
            raise _Stop("max_requests")
        self.result.requests += 1
        messages = fit_messages(messages, self.context_chars)
        if self.protocol == "json":
            text = self.backend.chat(_as_text_protocol(strip_private(messages)))
            return {"choices": [{"message": {"role": "assistant", "content": text}}], "model": None}
        options: Dict[str, Any] = {"tools": self.toolbox.specs(), "tool_choice": "auto", "temperature": 0.2}
        if self.pinned and isinstance(self.backend, GatewayBackend):
            options["model"] = self.pinned
        try:
            return self.backend.complete(strip_private(messages), **options)
        except SWITCHABLE:
            if "model" not in options:
                raise
            self.on_step("note", f"{self.pinned} is unavailable; letting the gateway pick another provider")
            self.pinned = None
            options.pop("model")
            return self.backend.complete(strip_private(messages), **options)

    def _call(self, messages: List[dict]) -> Dict[str, Any]:
        """One model call, retried when the provider is briefly unavailable, and once with a smaller context
        when the model says the request is too long.

        A rate limit that says how long to wait (a per-minute token or request limit, as free tiers have) is
        waited out for up to `rate_limit_wait` seconds in all, without using up `retries`; one that says nothing,
        or asks for more than a minute (a daily cap), gets `retries` short back-offs like an outage.

        A tool call the provider rejects before the agent sees it (a tool that wasn't offered, arguments that
        aren't JSON: Groq's `tool_use_failed`) is not the end of the run. The model is told what was wrong and
        which tools exist, and asked again, up to `TOOL_REJECTIONS` times; then the run carries on with the JSON
        tool protocol, which the provider doesn't validate, so the agent's own checks answer the model."""
        attempt, shrunk, waited, rejected = 0, False, 0.0, 0
        while True:
            try:
                with self.busy():
                    return self._call_once(messages)
            except SWITCHABLE as exc:
                asked = getattr(exc, "retry_after", None)
                if (isinstance(exc, BaalebosRateLimitError) and asked is not None and asked <= 60
                        and waited + asked <= self.rate_limit_wait):
                    delay = float(asked) + 0.5     # a little past the window, or the retry hits it again
                    waited += delay
                    self.on_step("note", f"Rate limited — waiting {delay:.0f}s as the provider asks "
                                         f"({waited:.0f}s of {self.rate_limit_wait:.0f}s)")
                    self.sleep(delay)
                    continue
                if attempt >= self.retries:
                    self.result.error = str(exc)
                    raise _Stop("provider_error") from None
                attempt += 1
                delay = min(30.0, float(asked or 2.0 * 2 ** (attempt - 1)))
                self.on_step("note", f"{exc} — retrying in {delay:.0f}s ({attempt}/{self.retries})")
                self.sleep(delay)
            except BaalebosAPIError as exc:
                if _tool_call_rejected(exc) and self.protocol == "native":
                    rejected += 1
                    if rejected > TOOL_REJECTIONS:
                        self.on_step("note", "The provider keeps rejecting the model's tool calls; switching to "
                                             "the JSON tool protocol")
                        self.protocol = "json"
                        messages[0] = {"role": "system", "content": self.system_prompt()}
                        continue
                    self.on_step("note", f"The provider rejected a tool call ({_first_line(str(exc))}); "
                                         f"asking the model again ({rejected}/{TOOL_REJECTIONS})")
                    messages.append({"role": "user", "content": REJECTED_NOTE.format(
                        reason=str(exc), tools=", ".join(self.toolbox.names()))})
                    continue
                if shrunk or not _context_overflow(exc):
                    raise
                shrunk = True
                self.context_chars = max(8_000, self.context_chars // 2)
                self.on_step("note", "The request was too long for the model; sending fewer earlier steps")

    def _call_once(self, messages: List[dict]) -> Dict[str, Any]:
        try:
            completion = self._complete(messages)
        except (BaalebosRequestError, BaalebosConfigError) as exc:
            unsupported = isinstance(exc, BaalebosConfigError) or getattr(exc, "code", None) == "unsupported_feature"
            if self.protocol != "native" or not unsupported:
                raise
            self.on_step("note", "No tool-calling provider available: switching to the JSON tool protocol")
            self.protocol = "json"
            messages[0] = {"role": "system", "content": self.system_prompt()}
            completion = self._complete(messages)
        usage = completion.get("usage") or {}
        self.result.tokens += int(usage.get("total_tokens") or 0)
        model = completion.get("model")
        if model and not self.pinned and self.protocol == "native":
            self.pinned = model
            self.result.model = model
        return completion

    # ---- the loop ----
    def run(self, task: str, history: Optional[List[dict]] = None) -> AgentResult:
        messages: List[dict] = [{"role": "system", "content": self.system_prompt()}]
        messages += [m for m in (history or []) if m.get("role") != "system"]
        messages.append({"role": "user", "content": task})
        self.result.messages = messages
        try:
            while True:
                if self.result.steps >= self.max_steps:
                    raise _Stop("max_steps")
                if self.max_tokens and self.result.tokens >= self.max_tokens:
                    raise _Stop("max_tokens")
                self.result.steps += 1
                try:
                    done = self._step(messages)
                except KeyboardInterrupt:
                    _close_open_calls(messages)
                    if self.confirm_continue and self.confirm_continue():
                        continue
                    raise _Stop("interrupted") from None
                self.on_messages(messages)
                if done:
                    break
        except _Stop as stop:
            self.result.stopped = stop.reason
            self.on_messages(messages)
        except BaseException:
            self.on_messages(messages)  # keep what was done, whatever stopped the run
            raise
        self.result.protocol = self.protocol
        return self.result

    def _step(self, messages: List[dict]) -> bool:
        _compact(messages)
        completion = self._call(messages)
        message = (completion.get("choices") or [{}])[0].get("message") or {}
        if self.protocol == "json":
            return self._json_step(messages, text_of(completion))
        calls = message.get("tool_calls") or []
        content = text_of(completion)
        assistant: Dict[str, Any] = {"role": "assistant", "content": content or None}
        if calls:
            assistant["tool_calls"] = calls
        messages.append(assistant)
        if not calls:
            self.result.final = content
            return True
        if content:
            self.on_step("thought", content)
        for call in calls:
            fn = call.get("function") or {}
            name, args = fn.get("name", ""), fn.get("arguments") or "{}"
            self.on_step("tool", f"{name} {_short(args)}")
            output = self.toolbox.call(name, args)
            self.on_step("result", output if name not in READ_ONLY else _first_line(output))
            messages.append({"role": "tool", "tool_call_id": call.get("id") or name, "content": output})
        return False

    def _json_step(self, messages: List[dict], text: str) -> bool:
        messages.append({"role": "assistant", "content": text})
        try:
            data = extract_json(text)
        except BaalebosStructuredOutputError:
            data = None
        if not isinstance(data, dict) or ("tool" not in data and "final" not in data):
            if text.strip() and "{" not in text:  # a plain answer: take it as the final reply
                self.result.final = text.strip()
                return True
            messages.append({"role": "user", "content": 'Reply with one JSON object: {"tool": ..., "arguments": '
                                                        '{...}} or {"final": "..."}.'})
            return False
        if "final" in data:
            self.result.final = str(data["final"])
            return True
        name, args = str(data.get("tool")), data.get("arguments") or {}
        self.on_step("tool", f"{name} {_short(json.dumps(args))}")
        output = self.toolbox.call(name, args)
        self.on_step("result", output if name not in READ_ONLY else _first_line(output))
        messages.append({"role": "user", "content": f"Result of {name}:\n{output}"})
        return False


class _Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _first_line(text: str) -> str:
    lines = text.splitlines()
    return (lines[0] if lines else "") + (f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else "")


def _close_open_calls(messages: List[dict]) -> None:
    """After an interrupt, give every tool call that has no result yet an "interrupted" one: providers reject a
    transcript with unanswered tool calls, and a resumed session must stay valid."""
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    for i in range(len(messages) - 1, -1, -1):
        calls = messages[i].get("tool_calls") or []
        if calls:
            ids = [c.get("id") or (c.get("function") or {}).get("name", "") for c in calls]
            messages.extend({"role": "tool", "tool_call_id": cid, "content": "interrupted by the user"}
                            for cid in ids if cid not in answered)
            return


def _compact(messages: List[dict]) -> None:
    """Shorten tool results older than the last KEEP_FULL_TURNS assistant turns: the model has acted on them,
    and resending them in full costs every later request."""
    assistant_idx = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    if len(assistant_idx) <= KEEP_FULL_TURNS:
        return
    cutoff = assistant_idx[-KEEP_FULL_TURNS]
    for m in messages[:cutoff]:
        content = m.get("content")
        is_result = m.get("role") == "tool" or (m.get("role") == "user" and str(content).startswith("Result of "))
        if is_result and isinstance(content, str) and len(content) > COMPACT_CHARS and not m.get("_compacted"):
            m["content"] = content[:COMPACT_CHARS] + f"\n[... compacted: {len(content) - COMPACT_CHARS:,} " \
                                                     "characters of an earlier result ...]"
            m["_compacted"] = True


TOOL_REJECTIONS = 2
REJECTED_NOTE = ("Your last reply was rejected by the model provider: {reason}\n"
                 "Call only these tools, by exactly these names: {tools}. Give each call's arguments as one JSON "
                 "object. If you have finished, reply with your answer as plain text instead.")
_TOOL_REJECTED = re.compile(r"tool call validation failed|failed to parse tool call|tool_use_failed|"
                            r"not in request\.tools|invalid tool call|failed_generation|"
                            r"generated output that could not be parsed", re.I)
_REJECTED_CODES = ("tool_use_failed", "output_parse_failed")


def _tool_call_rejected(exc: Exception) -> bool:
    """True when the provider refused the model's own output as a malformed tool call (HTTP 400), as opposed
    to refusing the request the agent sent."""
    if getattr(exc, "status_code", None) not in (400, 422, None):
        return False
    return getattr(exc, "code", None) in _REJECTED_CODES or bool(_TOOL_REJECTED.search(str(exc)))


_OVERFLOW = re.compile(r"context.{0,20}(length|window)|maximum context|too many tokens|prompt is too long|"
                       r"reduce the length|request too large", re.I)


def _context_overflow(exc: Exception) -> bool:
    return getattr(exc, "code", None) == "context_length_exceeded" or bool(_OVERFLOW.search(str(exc)))


def _size(m: dict) -> int:
    return len(str(m.get("content") or "")) + (len(json.dumps(m["tool_calls"])) if m.get("tool_calls") else 0)


def _is_followup(m: dict) -> bool:
    """A user message the loop wrote (a JSON-protocol tool result or format reminder), not the user's."""
    content = str(m.get("content") or "")
    return m.get("role") == "user" and content.startswith(("Result of ", "Reply with one JSON", "Your last reply was "
                                                           "rejected"))


def fit_messages(messages: List[dict], limit: int) -> List[dict]:
    """What to send so the request stays under `limit` characters. The transcript itself is not changed.

    First every tool result before the latest assistant turn is cut short; then whole steps (an assistant
    message with its tool results) are left out, oldest first. The system prompt, the first request and the
    latest request are always kept, and a note tells the model that steps were left out."""
    if not limit or sum(_size(m) for m in messages) <= limit:
        return messages
    last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=len(messages))
    out = []
    for i, m in enumerate(messages):
        content = m.get("content")
        is_result = m.get("role") == "tool" or _is_followup(m)
        if i < last_assistant and is_result and isinstance(content, str) and len(content) > 200:
            m = {**m, "content": content[:200] + f"\n[... {len(content) - 200:,} characters left out ...]"}
        out.append(m)
    if sum(_size(m) for m in out) <= limit:
        return out
    users = [i for i, m in enumerate(out) if m.get("role") == "user" and not _is_followup(m)]
    protected = {0, *users[:1], *users[-1:]}
    groups: List[List[int]] = []
    for i in range(1, len(out)):
        if groups and (out[i].get("role") == "tool" or _is_followup(out[i])):
            groups[-1].append(i)
        else:
            groups.append([i])
    total = sum(_size(m) for m in out)
    dropped = set()
    for group in groups[:-1]:  # the newest step always stays
        if total <= limit:
            break
        if protected & set(group):
            continue
        dropped.update(group)
        total -= sum(_size(out[i]) for i in group)
    if not dropped:
        return out
    note = {"role": "user", "content": f"[{len(dropped)} earlier messages were left out to fit the model's context "
                                       "window. Read files again if you need their current content.]"}
    kept = [m for i, m in enumerate(out) if i not in dropped]
    first_user = next((k for k, m in enumerate(kept) if m.get("role") == "user"), 0)
    return kept[:first_user + 1] + [note] + kept[first_user + 1:]


def _as_text_protocol(messages: List[dict]) -> List[dict]:
    """A native-protocol transcript in the JSON protocol's shape (no tool roles), for a mid-run switch."""
    out = []
    for m in messages:
        m = {k: v for k, v in m.items() if not k.startswith("_")}
        if m.get("role") == "tool":
            out.append({"role": "user", "content": f"Result of {m.get('tool_call_id', 'tool')}:\n{m.get('content')}"})
        elif m.get("tool_calls"):
            calls = [{"tool": c.get("function", {}).get("name"), "arguments": c.get("function", {}).get("arguments")}
                     for c in m["tool_calls"]]
            out.append({"role": "assistant", "content": json.dumps(calls[0] if len(calls) == 1 else calls)})
        else:
            out.append({"role": m.get("role", "user"), "content": m.get("content") or ""})
    return out


def strip_private(messages: List[dict]) -> List[dict]:
    """Messages without the loop's bookkeeping keys, ready to send or store."""
    return [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]

