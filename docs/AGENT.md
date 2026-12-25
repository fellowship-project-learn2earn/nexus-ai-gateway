# The coding agent: `ai agent`

`ai agent` works on the project in your current folder. It reads and searches the code, edits files, runs your
tests, linters and builds, and fixes what fails. It ends with a summary of what it changed and how it checked it.

```bash
ai agent "make the failing test in tests/test_dates.py pass"
ai agent --sandbox "add type hints to utils.py and run mypy"
ai agent --sandbox --yes "upgrade the code to the new requests API and run the tests"
ai agent --resume 12 "now update the README to match"
ai agent --plan "split config.py into a package"                   # plan first, then approve
ai agent --undo                                                     # put the files back as before the last run
git diff | ai agent "review this change and fix anything risky"     # piped text is added to the task
```

It needs the gateway's `/v1` API, or a direct provider: `ai setup` configures one, or use `-p groq` (see
[CLI.md](CLI.md#getting-started-ai-setup)).

- [How it works](#how-it-works)
- [Security model](#security-model)
- [The Docker sandbox](#the-docker-sandbox)
- [Permissions](#permissions)
- [MCP servers](#mcp-servers)
- [Plan first, undo afterwards](#plan-first-undo-afterwards)
- [Reliability: retries and long runs](#reliability-retries-and-long-runs)
- [Limits, resuming, settings](#limits-resuming-settings)
- [Using it from Python](#using-it-from-python)

## How it works

1. **The loop.** The model is given the task and a set of tools. It calls tools, sees their results and calls
   more, until it replies without a tool call. That reply is its final answer.
2. **The tools.**
   - `read_file` (by line range), `list_dir`, `glob` and `grep`, which honour `.gitignore`;
   - `edit_file`, an exact search-and-replace that must match once;
   - `apply_patch`, a unified diff over one or more files, applied all or nothing with a single approval. Hunks are
     found at the stated line, else at their only match anywhere, else ignoring trailing whitespace; new
     (`--- /dev/null`) and deleted (`+++ /dev/null`) files are supported;
   - `write_file`;
   - `run_command`, which has a timeout and keeps the head and tail of long output;
   - `git_status` and `git_diff`;
   - the tools of any MCP servers you configure.
3. **Two protocols.**
   - Native: OpenAI `tools` / `tool_calls`. The gateway routes these only to providers that support tool calling.
   - JSON fallback: used when no selected provider supports tools (`400 unsupported_feature`), when the gateway
     serves only its legacy API, or with `--json-tools`. The tools are described in the prompt, and the model
     answers with one JSON object per step, which is parsed leniently.
4. **Quota-aware routing.**
   - The provider that answers first is pinned for the rest of the run, for consistent behaviour.
   - When that provider is rate-limited or down, it is released and the gateway picks another.
   - Tool results older than four turns are shortened, so each later request costs less.
   - While the model works, a spinner shows on a terminal (with the `cli` extra). The agent's final answer is
     printed when complete; it is not streamed word by word.

What you see while it works: each tool call (`→ read_file {"path": …}`), a short result, and its reasoning. At the
end you get the final answer and a summary: steps, requests, tokens, the model, files changed (lines +/-), the
commands run, and anything you did not approve.

## Security model

The agent runs code that a language model chose. These are the boundaries, from the outside in:

| Boundary | What it enforces |
|---|---|
| **Project folder** | Every file path is resolved (symlinks and `..` included) and must stay inside the project root: the git repository you are in, or `--root`. Reads, searches and edits outside it are refused before anything is opened. A symlink that points out of the project is skipped by `grep`/`glob`. The agent refuses to start on your home directory or `/`. |
| **Permissions** | Reading never asks. Every edit shows its diff and asks; every command asks, unless it matches your allowlist. Without a terminal to ask on, every edit and command is refused. See [Permissions](#permissions). |
| **Sandbox** | With Docker, commands run in a throwaway container that sees only the project folder, has **no network**, no Linux capabilities and capped resources. See [The Docker sandbox](#the-docker-sandbox). Without Docker, commands run on your machine, and each one needs your approval. |
| **`--yes`** | Approves everything, so it is accepted **only with the Docker sandbox**. |

**What leaves your machine.** The task, your project's `AGENTS.md`/`.ai.md`, and every tool result are sent to the
gateway and from there to a third-party model provider. Tool results include file contents, command output and
diffs. Free tiers may log or train on what they receive. Keep secrets out of the project folder, or out of reach:
the agent is told never to read `.env` files or keys, but a prompt is not an access control.

**What the sandbox does not cover.** File edits are made by the agent's own tools on the host, confined to the
project folder and approved one by one. A command in the container can write to the mounted project folder,
because that is the point. Use git, so `git diff` shows everything that changed and `git checkout .` undoes it.

## The Docker sandbox

```bash
ai agent --sandbox "…"            # require Docker: fail if it is not available
ai agent --no-sandbox "…"         # run commands on this machine (each one still asks)
ai agent "…"                      # default: the sandbox when Docker is usable, otherwise this machine (with a warning)
```

One container per run. It is started when the agent starts and removed when it ends, whatever happens:

```
docker run -d --rm --network none --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 256 --memory 2g --cpus 2 --user <your uid>:<gid> -e HOME=/tmp \
  -v <project>:/workspace -w /workspace <image> sleep infinity
```

- **Commands** run with `docker exec`, under `timeout -s KILL` inside the container, so a command that hangs is
  killed rather than left running.
- **Files** created in the container belong to you, not root.
- **Image:** picked from the project.

  | The project has | Image |
  |---|---|
  | `pyproject.toml` / `requirements.txt` | `python:3.12-slim` |
  | `package.json` | `node:22-slim` |
  | `go.mod` | `golang:1.23` |
  | `Cargo.toml` | `rust:1-slim` |
  | `pom.xml` / `build.gradle` | `eclipse-temurin:21-jdk` |
  | anything else | `debian:bookworm-slim` |

  Override it with `--image` or `ai config set agent.image my/dev-image:tag`. A project image with your dependencies
  preinstalled is the best choice: the sandbox has no network, so it cannot `pip install` or `npm install`.
- **Network:** `--network` (or `agent.network = true`) gives the container network access, for when the agent must
  install packages. It is off by default.

## Permissions

| Action | Default |
|---|---|
| read, list, glob, grep, git status/diff | runs |
| edit or create a file | shows the diff; `y`es / `n`o / `a`lways (for the rest of this run) |
| run a command | asks; `y` / `n` / `a`lways (that exact command) — unless it matches `agent.allow` |
| call an MCP tool | asks, unless the server has `trust = true` |

Allow routine commands without being asked (shell-style wildcards):

```bash
ai config set agent.allow '["pytest*", "ruff *", "npm test*", "go test *"]'
```

When you deny something, the agent is told so, and is instructed to choose another way rather than retry.

## MCP servers

The agent can use tools from any [Model Context Protocol](https://modelcontextprotocol.io) server that runs over
stdio, for example file systems, databases, browsers or issue trackers.

```bash
ai mcp add files -- npx -y @modelcontextprotocol/server-filesystem .
ai mcp add db --trust -- uvx mcp-server-sqlite --db-path data.db     # --trust: call its tools without asking
ai mcp test files        # start it and report whether it answers
ai mcp list              # every server and its tools
ai mcp remove db
```

That writes to `config.toml`, where you can also set `env`, `cwd` and a per-call `timeout`:

```toml
[mcp.servers.files]
command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
env = { LOG_LEVEL = "warn" }     # added to your environment
trust = false
timeout = 60                     # seconds per call
```

- **Tool names.** The agent sees a server's tools as `mcp__<server>__<tool>`.
- **Failures.** A server that fails to start is reported and skipped; the run continues without it.
- **Opting out.** `--no-mcp` starts none.
- **Security.** An MCP server runs on your machine, outside the sandbox, with your permissions. Only add servers you
  would run yourself.

## Plan first, undo afterwards

**`--plan`** runs a first pass with only the reading tools (no edits, no commands, no MCP tools). It ends with a
numbered plan: what is wrong or needed, the files to change, and how it will verify the result. Then:

```text
Execute this plan? [y/N]
```

`y` continues in the same session with every tool available (and the usual permission prompts). Anything else
leaves the project untouched; the plan is saved, and `ai agent --resume ID "execute the plan"` carries it out
later. Without a terminal, `--plan` only prints the plan.

**Checkpoints.** Before the agent changes anything, the state of the project is saved:

- in a git repository, the whole working tree (tracked and untracked files, ignored ones excluded) as a commit
  object under `refs/baalebos/checkpoints/`. It is built through a temporary index, so your index, `HEAD`,
  branches and stash are never touched;
- elsewhere, each file the agent's edit tools touch is copied to the data directory before its first change.

**`ai agent --undo`** finds the last agent run in this folder (or `--undo ID` for a given session), lists what it
will restore, delete or recreate, and asks (`--yes` skips the question). In git it covers every change since the
checkpoint, including those made by commands the agent ran (and any you made meanwhile, which is why it shows the
list first). Outside git it covers only the files changed by the edit tools. The state just before the undo is
saved too, so running `--undo` again redoes. Checkpoints are kept with the session, so they need history on.

## Reliability: retries and long runs

- **Rate limits.** When a provider says how long to wait (its `Retry-After` header, or "try again in 7.98s" in
  the error, as Groq's free tier does for its tokens-per-minute limit), the agent waits that long plus half a
  second and tries again, for up to `agent.rate_limit_wait` seconds in all (default 120). These waits don't use
  up `agent.retries`. A wait of more than a minute, such as a daily cap, isn't waited for.
- **Provider errors.** Any other rate limit, outage or dropped connection is retried `agent.retries` times
  (default 2), with backoff of 2 s, 4 s and so on, up to 30 s. With a `chain` profile, the next provider in the
  chain is tried first. If every attempt fails, the run stops with *the model provider kept
  failing*, exit code 1. The transcript up to that point is saved, so `--resume ID "continue"` picks it up.
- **Rejected tool calls.** Some providers check the model's tool calls before the agent sees them, and refuse
  one that names a tool it wasn't given or whose arguments aren't JSON (Groq's `tool_use_failed`). Then the
  model is told what was wrong and which tools exist, and asked again, up to twice per step. If it keeps
  happening, the run switches to the JSON tool protocol, where the agent checks the calls itself and answers
  mistakes as tool errors. The run doesn't stop for this.
- **Context window.** Each request is kept under `agent.context_chars` (default 120,000 characters, roughly 30k
  tokens). Older tool results are cut short first. Then the oldest whole steps (an assistant turn with its tool
  results) are left out, and a note tells the model so. The system prompt, your first request and the latest one
  always stay. This changes only what is sent: the saved session keeps everything. If a model still answers that
  the request is too long, the budget is halved and the request retried once.
- **Measuring it.** `ai eval` runs the agent on fixed tasks and reports pass rate, steps, tokens and tool-call
  validity, optionally with injected rate limits: [EVALS.md](EVALS.md).

## Limits, resuming, settings

| Setting (`ai config set agent.<key>`) | Default | Meaning |
|---|---|---|
| `max_steps` (or `--max-steps`) | 25 | model turns before it stops |
| `max_requests` | 60 | gateway requests per run (each counts against your daily quota) |
| `max_tokens` | 0 (none) | stop after this many tokens in total |
| `command_timeout` | 120 | seconds per command (the model may ask for up to 600) |
| `sandbox` | `auto` | `auto`, `docker` or `off` |
| `retries` | 2 | retries of a rate-limited or unavailable provider before the run stops |
| `rate_limit_wait` | 120 | seconds in all to wait out rate limits that say how long to wait (0: don't) |
| `context_chars` | 120000 | the most characters sent per request (older steps are left out) |
| `image`, `network`, `allow` | | see above (`--allow PATTERN` adds to `allow` for one run) |

Runs are saved as you go, so even an interrupted or budget-stopped run can be resumed:

```bash
ai history --kind agent
ai agent --resume 12 "continue"
```

**Ctrl-C** stops the current step. On a terminal you are asked whether to continue. A tool call cut short is
recorded as interrupted, so the saved transcript stays valid.

**Exit codes:** `0` finished, `1` stopped early (a budget, a provider error), `2` usage, `130` interrupted.

## Using it from Python

The agent is a library too, with the CLI as one front end:

```python
from pathlib import Path
from baalebos_ai import BaalebosAI
from baalebos_ai.agent import Agent, DockerSandbox, Permissions, Toolbox, Workspace
from baalebos_ai.profiles import GatewayBackend, Options
from baalebos_ai.render import Renderer

root = Path("my-project")
ui = Renderer("plain")
with DockerSandbox(root, "python:3.12-slim") as sandbox:
    toolbox = Toolbox(Workspace(root), sandbox, Permissions(ui, ask=None, auto=True))
    agent = Agent(GatewayBackend(Options(), client=BaalebosAI()), toolbox, max_steps=15,
                  where="inside a Docker sandbox", network="OFF")
    result = agent.run("make the tests pass")
print(result.final, result.stopped, toolbox.activity.edited)
```

For your own tool loop, `BaalebosAI.complete(messages, tools=..., tool_choice=...)` (and its async twin) returns the
raw OpenAI completion, `tool_calls` included. It is in the TypeScript SDK too, as `client.complete()`.
