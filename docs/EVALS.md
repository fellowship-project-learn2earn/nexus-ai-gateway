# Measuring the agent: `ai eval`

`ai eval` runs the coding agent on a fixed set of small tasks and reports how it did. Use it to compare models and
profiles, to check that a change to the agent didn't make it worse, and to see how it copes when a provider fails.

```bash
ai eval --list                          # the tasks
ai eval                                 # all 15 tasks with your default profile, in the Docker sandbox
ai eval -p groq                         # another profile or provider
ai eval --task 'fix-*' -v               # a subset, showing every tool call
ai eval --inject-429 1                  # fail each task's first model call with a rate limit
ai eval --json > report.json            # machine-readable
ai eval --fail-under 80                 # exit 1 if fewer than 80% pass (default: 100)
```

The report looks like this (the numbers here are only an illustration):

```text
task                   result steps  reqs   tokens   secs  tool err  stop
off-by-one             PASS       4     4    6,210    7.9       0/3
fix-failing-test       PASS       5     5    9,876   11.2       1/4
…
Passed 14/15 (93%) · 4.6 steps on average · 131,402 tokens · tool calls valid 96% · 142.0 s · Docker sandbox
```

## The tasks

Fifteen self-contained Python projects, each with a prompt and a check script that passes only when the task is
done. The checks use only the standard library.

| Task | What it tests |
|---|---|
| `off-by-one` | fix a 1-based paging bug |
| `fix-failing-test` | make a failing unittest suite pass without touching the tests |
| `implement-slugify` | implement a function from its docstring (Unicode, edge cases) |
| `rename-across-files` | rename a function in its definition, imports and calls across three files |
| `handle-none` | make a function cope with missing values |
| `fix-import` | repair an import that points at the wrong module |
| `argparse-flag` | add a CLI flag without changing the existing behaviour |
| `json-config` | edit a nested JSON setting and keep the rest |
| `version-bump` | bump a version in two files without rewriting history in the changelog |
| `add-unit-tests` | write tests that pass, *and* fail against two broken implementations |
| `fix-regex` | correct an e-mail regex (valid and invalid cases) |
| `implement-stack` | create a class with a specified interface and errors |
| `fix-sql-injection` | replace string-built SQL with parameters, keeping names like O'Brien working |
| `readme-usage` | add a documentation section in the right place |
| `answer-question` | read-only: find a function and compute an answer, changing nothing |

Every task ships with a reference solution. The harness's own test suite checks that each check fails on the
starting files and passes on the solution, so a failing task means the agent's work was wrong, not the check.

## How a run works

1. Each task is copied into a fresh temporary folder, made into a git repository.
2. The agent runs the task with the normal loop and tools, every edit and command **approved automatically**,
   at most `--max-steps` (default 15) steps.
3. The check runs in the same place. For the read-only task, the agent's final answer is checked.
4. The folder is deleted (`--keep` keeps it and prints where).

Because everything is approved, commands and checks run in the **Docker sandbox** (`python:3.12-slim`, no network,
no capabilities, capped memory and CPU; `--image` changes it). Without Docker, `ai eval` refuses to start unless you
pass `--allow-host`, which runs the model's code on your machine.

## What is measured

| Metric | Meaning |
|---|---|
| `pass_rate` | tasks whose check passed |
| `steps` | model turns, per task and on average |
| `requests` | model requests, failed attempts included |
| `tokens` | as reported by the provider (0 when it reports none) |
| `seconds` | time for the agent's work (setup and check excluded) |
| `tool_call_validity` | share of tool calls that did not return an error (a wrong path, unmatched edit text, bad JSON arguments, a tool not allowed) |
| `stopped` | runs that ended early, by reason: `max_steps`, `max_requests`, `provider_error`, … |

`--json` adds per-task detail: the model that answered, the protocol (native tool calls or JSON), any error, and
the end of the check's output.

## Failure injection

`--inject-429 N` makes the first `N` model calls of every task fail with a rate-limit error that asks for a
0.01 s wait, like a per-minute limit. The agent waits these out without using up `agent.retries`, so every task
should still pass. It checks that a flaky provider costs time, not results. To test what happens when the waits
run out, set `agent.rate_limit_wait` to 0: then `agent.retries` (default 2) applies, and `--inject-429 3` stops
every task with `provider_error`.

## Measured results

Groq free tier, Docker sandbox (python:3.12-slim), December 2026:

| Model | Code and settings | Passed | Avg steps | Tool calls valid | Requests | Tokens | Time |
|---|---|---|---|---|---|---|---|
| `qwen/qwen3.8-27b` (the `groq` preset's default) | 1.4.0 (with rate-limit waits), defaults | 14/15 | 5.3 | 94% | 148 | 154k | 10.6 min |
| `qwen/qwen3.8-27b` | before rate-limit waits, `agent.retries = 8` | 15/15 | 5.4 | 94% | 273 | 162k | 13.5 min |
| `openai/gpt-oss-120b` | before rate-limit waits, defaults | 3/15 | 2.9 | — | 90 | 30k | 2.8 min |

- With the current code and default settings, no task stopped early: the agent waited out each per-minute
  limit for as long as Groq asked, instead of retrying blindly. That needed about half the requests of the
  earlier run, which only got through by raising `agent.retries` to 8. `Requests` counts every attempt, including
  the ones refused with a rate limit.
- The one failure in the latest qwen run was `fix-regex`: the model's pattern still accepted `ada@example..com`,
  so the check failed. The run itself finished normally. The same task passed in the earlier run, so this is
  run-to-run variation; compare averages over a few runs, not single runs.
- The gpt-oss-120b run predates the counting of rejected tool calls, so it has no tool-call validity figure. It
  had two retries and was cut short by the old retry behaviour (11 tasks ended in
  `provider_error`). Most of its other failures came from calls to tools it wasn't given (`open_file`,
  `repo_browser.print_tree`), which Groq rejects before the agent sees them. That used to stop the task; now the
  model is told and asked again, and each rejection counts as an invalid tool call in `tool_call_validity`.
- Groq's free tier allows each model 100 requests a day and 8,000 tokens a minute. A full run of the 15 tasks
  needs roughly 80–100 successful requests, so expect one full run per model per day, with waits for the
  per-minute limit along the way.

## Notes

- Results vary between runs: models are not deterministic. Compare averages over a few runs, not single runs.
- Each task uses up to a few dozen requests. With the shared gateway, they count against your daily quota; on a
  provider's free tier, against its daily request limit.
- The tasks are Python only for now.
