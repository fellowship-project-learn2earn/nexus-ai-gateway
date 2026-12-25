# The `ai` command line

`ai` is installed with the Python package. Formatted output (Markdown, highlighted code) needs the optional
`cli` extra; without it everything works in plain text.

```bash
pip install "baalebos-ai[cli]"    # or: pip install baalebos-ai   (plain text only)
ai setup                          # find the models you can use (gateway, provider keys, Ollama) and save them
ai doctor                         # check the gateway, your key, profiles, config, Docker, git and MCP servers
```

- [Getting started: `ai setup`](#getting-started-ai-setup)
- [Daily commands: commit, review, explain, test-fix](#daily-commands)
- [One-shot prompts](#one-shot-prompts)
- [Context: files, diffs, the repository, project conventions](#context)
- [Conversations](#conversations)
- [Shell commands: `ai -x`](#shell-commands-ai--x)
- [Configuration and profiles](#configuration-and-profiles)
- [Other commands](#other-commands)
- [Scripting: output, exit codes, environment](#scripting)

The coding agent (`ai agent`) has its own page: [AGENT.md](AGENT.md), and so does measuring it (`ai eval`):
[EVALS.md](EVALS.md).

## Getting started: `ai setup`

`ai` works with the shared Baalebos gateway out of the box, and also without it: with a provider key of your own,
or a model running locally in Ollama. `ai setup` finds what you can use and makes it the default:

```bash
export GROQ_API_KEY=...          # any of the keys below; free tiers are fine
ai setup                         # checks each source with a one-word request, then asks to save the order
```

```text
  gateway        unavailable  (Could not reach the gateway ...)
  groq           ok  qwen/qwen3.8-27b via $GROQ_API_KEY  (answered (OK))
  ollama         ok  qwen2.5-coder:7b via http://localhost:11434/v1  (answered (OK))
Use groq -> ollama (first available answers)? [Y]es / [n]o / or type an order, e.g. groq,ollama:
Saved profile 'default' = groq -> ollama as the default (~/.config/baalebos_ai/config.toml).
```

It writes a `default` profile with `chain = ["groq", "ollama"]` and sets `defaults.profile = "default"`, so plain
`ai "…"`, `ai chat` and `ai agent` use it: the first source that answers wins, and a rate limit or outage moves on
to the next (before any part of an answer arrives). `--yes` accepts without asking, `--no-check` skips the test
requests, and `--name` names the profile. Run it again whenever your keys change.

Providers retire models. Before testing a provider, `ai setup` checks that it still offers the preset's default
model. If not, it uses the preset's first listed alternative that is still offered and saves it as the profile's
`model`. To choose a model yourself for one run, use `-p groq --model openai/gpt-oss-20b`; to keep it, use `ai
config set profiles.groq.model openai/gpt-oss-20b`. `ai models -p groq` lists what is offered.

If nothing is found, it lists where to get a free key. Built-in providers (usable as `-p NAME` with nothing in
config.toml):

| Provider | Key variable | Default model |
|---|---|---|
| `groq` | `GROQ_API_KEY` | `qwen/qwen3.8-27b` |
| `cerebras` | `CEREBRAS_API_KEY` | `llama-3.3-70b` |
| `gemini` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | `gemini-2.5-flash` |
| `mistral` | `MISTRAL_API_KEY` | `mistral-small-latest` |
| `openrouter` | `OPENROUTER_API_KEY` | `meta-llama/llama-3.3-70b-instruct:free` |
| `openai` | `OPENAI_API_KEY` | `gpt-4o-mini` |
| `ollama` | none (local) | `qwen2.5-coder:7b` |

```bash
ai -p groq "hi"                  # a provider, directly
ai -p gateway "hi"               # the shared gateway, whatever the default is
BAALEBOS_PROFILE=ollama ai chat  # per shell or per command
ai models -p groq                # what the provider offers
```

Keys are only read from the environment; config.toml never holds one. Direct providers retry connection errors
and 502/503/504 twice with a short backoff (never a timeout, which may already have been served and billed).

## Daily commands

They use the same model settings as everything else (`-p`, `--model`, `defaults.profile`), and the project's
`AGENTS.md` / `.ai.md` conventions.

### `ai commit`

```bash
ai commit                        # message for the staged changes, then [c]ommit / [e]dit / [r]egenerate / [q]uit
ai commit -a                     # stage tracked changes first (git add -u)
ai commit -m "fixes the login race"   # a hint for the model
ai commit --yes                  # commit without asking (scripts); --print only prints the message
```

The model sees the staged diff, the list of changed files and your last 15 commit subjects, and follows their
style (for example `feat:` prefixes). The commit goes through `git commit -F`, so your hooks run; `e` opens your
editor on the message first. Without a terminal it never commits unless `--yes` is given.

### `ai review`

```bash
ai review                        # uncommitted changes (staged and unstaged) against HEAD
ai review --staged
ai review --base main            # this branch's changes since it left main
ai review HEAD~3..HEAD
ai review --base main --json --fail-on high     # in CI: exit 1 on a high or critical finding
```

Findings come most severe first (`critical`, `high`, `medium`, `low`) with `file:line`, a title and how to fix it.
Untracked files are not part of `git diff`; `git add -N file` includes one. Diffs over 80,000 characters are
reviewed in part, with a warning.

### `ai explain`

```bash
ai explain src/store.py                  # a file
ai explain src/store.py:120-170          # a range
ai explain Store.trim                    # a symbol: its definition is found with git grep (±40 lines sent)
pytest 2>&1 | ai explain                 # an error
ai explain src/auth.py -q "why is the token refreshed twice?"
```

### `ai test-fix`

```bash
ai test-fix                              # run the project's tests; if they fail, the agent fixes the code
ai test-fix -- pytest tests/test_api.py -x
ai test-fix --sandbox --yes -- npm test  # unattended, in the Docker sandbox
```

The test command is detected (`npm test` from package.json, `cargo test`, `go test ./...`, `pytest`, `make test`)
or given after `--`. When it fails, `ai agent` gets the failure output and may run exactly that command without
asking (other commands and every edit still ask, unless `--sandbox --yes`). Afterwards the command runs again: exit
0 means the tests pass. Undo the agent's changes with `ai agent --undo`.

## One-shot prompts

```bash
ai "explain what a race condition is in one sentence"
cat error.log | ai "what went wrong here?"        # piped text is appended to the prompt
ai -s "answer in one line" "what is DNS?"         # -s: a system message
ai --model groq-llama-3.3-70b "hi"                # one provider (see `ai models`)
ai --mode fallback --models groq-llama-3.3-70b,mistral-small "hi"
ai -t 0.2 "write a regex for ISO dates"           # temperature
ai --no-stream "summarise this"                   # wait for the whole answer
ai --raw "hi"                                     # the gateway's full JSON (provider, routing, usage)
ai -- history of Rome                             # `--`: the words are a prompt, not a subcommand
```

The answer streams as it is generated. On a terminal with `rich` installed it is rendered as Markdown; piped or
redirected (`ai ... | less`, `> file`), or with `--plain` or `NO_COLOR=1`, it is plain text with no colour codes.

## Context

Attach files and repository state to a prompt instead of pasting them:

| You write | What is attached |
|---|---|
| `@src/app.py` | the file |
| `@src/app.py:40-80` | lines 40 to 80, numbered |
| `@"docs/my notes.md"` | a path with spaces |
| `@src/**/*.py` | every match (up to 50 files) |
| `@src/` | the directory listing |
| `--diff` | `git diff --staged` |
| `--diff=all` | staged and unstaged changes (`git diff HEAD`) |
| `--diff=main...HEAD` | any revision range |
| `--tree` | the repository's file list (`git ls-files`) |

```bash
ai "why does @tests/test_api.py:120-160 fail with this error?" < pytest.log
ai --diff "write a commit message for this"
ai --tree "where would rate limiting belong in this project?"
ai --show-context "review @src/app.py"            # print exactly what would be sent; send nothing
```

- An `@` reference stays in the prompt, so the model knows which attachment you mean. Something like `me@example.com`
  is not a reference.
- A reference that looks like a path but matches nothing is reported, not silently dropped.
- Binary files are skipped. Each file is capped at 60,000 characters and all attachments together at 150,000. A cut is
  marked in the text sent, so neither you nor the model mistakes a partial file for a whole one.

**Project conventions.** If the folder (or a parent, up to the repository root) has an `AGENTS.md` or `.ai.md`,
its content is sent as a system message with every prompt, chat and agent run. That is the place for "we use
pytest, not unittest" or "answer in British English". `--no-project` leaves it out.

Everything attached is sent to the gateway, and from there to a third-party model provider. Don't attach secrets.

## Conversations

Every prompt and answer is saved locally (SQLite, `~/.local/share/baalebos_ai/history.db`, readable by you only),
so you can continue where you left off:

```bash
ai "what's the difference between a process and a thread?"
ai -c "and which one does Python's asyncio use?"      # -c: continue the most recent conversation
```

`ai chat` (or `ai` alone, on a terminal) opens an interactive session with line editing and history:

| Command | What it does |
|---|---|
| `/new` | start a new conversation (the current one stays in history) |
| `/model [id]`, `/system [text]` | show or change the model or the system prompt |
| `/profile [name]` | switch to a profile (no name: the gateway) |
| `/attach @paths…` | attach files to your next message (`@refs` in a message work too) |
| `/diff [which]` | attach a git diff to your next message |
| `/history`, `/resume <id>` | list recent conversations, switch to one |
| `/save <file.md>` | write the conversation as Markdown |
| `/clear`, `/exit` | clear the screen, leave (Ctrl-D also leaves) |

Ctrl-C stops an answer and keeps the session. Start a line with `\` to send text that begins with `/`.
`ai chat --resume 12` and `ai chat -c` reopen a saved conversation.

```bash
ai history                     # recent conversations (chat and agent runs)
ai history show 12             # print one
ai history export 12 -o x.md   # as Markdown
ai history rm 12               # delete one;  ai history clear  deletes all
```

Long conversations are trimmed to fit: the system prompt and the newest turns are kept. `--no-history` (or
`BAALEBOS_NO_HISTORY=1`, or `ai config set defaults.history false`) saves nothing.

## Shell commands: `ai -x`

```bash
ai -x "find files over 100MB modified this week"
```

```
  find . -type f -size +100M -mtime -7

files over 100 MB changed in the last 7 days
[r]un, [e]dit, [c]opy or [q]uit?
```

- The proposal is written for your OS and shell, with an explanation and a risk rating.
- Nothing runs until you press `r`.
- A command that matches a destructive pattern is flagged in red and needs you to type `yes`. The patterns cover
  `rm -rf`, `dd`, `mkfs`, `sudo`, force pushes, `git reset --hard`, `curl … | sh`, `chmod 777` and `DROP TABLE`.
- `e` opens the command for editing first.
- `c` copies it to the clipboard, using `pbcopy`, `wl-copy`, `xclip`, `xsel` or `clip`.
- Without a terminal, nothing is ever run; the proposal is only printed.
- `ai -x --print "…"` outputs just the command, for scripts: `cmd=$(ai -x --print "list open ports")`.

## Configuration and profiles

Settings live in `~/.config/baalebos_ai/config.toml` (mode 0600; `BAALEBOS_CONFIG_DIR` moves it). Edit it with
`ai config edit`, or:

```bash
ai config set defaults.model mistral-small
ai config set defaults.system "Be concise."
ai config set defaults.render plain           # auto | plain | rich
ai config get defaults.model
ai config list --all                          # every setting, built-in defaults included
ai config unset defaults.model
ai config path
```

Precedence: command-line flag, then environment variable, then the selected profile, then `[defaults]`, then the
built-in default.

**Profiles** are named presets, selected with `-p NAME`. A profile can also point at any OpenAI-compatible endpoint
(your own Groq or OpenAI key, a local Ollama), and can fall back to another profile when it is rate-limited or
down:

```toml
[profiles.review]
system = "You are a strict code reviewer. Be specific."
model = "groq-llama-3.3-70b"
temperature = 0.2

[profiles.mygroq]                         # bring your own key
base_url = "https://api.groq.com/openai/v1"
model = "qwen/qwen3.8-27b"
api_key_env = "GROQ_API_KEY"              # the NAME of the variable holding the key; keys are never stored here

[profiles.shared]                         # the shared gateway first, your own key when its quota runs out
model = "auto"
fallback = "mygroq"

[profiles.local]
base_url = "http://localhost:11434/v1"    # Ollama
model = "qwen2.5-coder:7b"
```

```bash
ai -p review --diff "review this"
ai -p shared "hi"                         # switches to mygroq on a 429/503 or connection failure, and says so
ai agent -p mygroq "…"
```

A fallback happens before the first word of an answer arrives, so an answer never mixes two models. The name
`gateway` always means the shared gateway: `fallback = "gateway"` is valid in any profile.

A profile can also be built on a provider preset and list a whole chain (this is what `ai setup` writes):

```toml
[defaults]
profile = "default"                       # used when no -p is given; also: BAALEBOS_PROFILE

[profiles.fast]
provider = "groq"                         # preset: base_url, model and key variable
model = "llama-3.1-8b-instant"            # any field can be overridden

[profiles.default]
chain = ["fast", "gemini", "gateway"]     # tried in order on a rate limit, outage or connection failure
```

## Other commands

```bash
ai models                # the active profile's models: the gateway's, or your default profile's (--json for the raw list)
ai models -p groq        # the models a provider or profile offers (-p gateway: the gateway's, not counted against your quota)
ai doctor                # version, gateway URL and health, key, profiles (and missing keys), config, rich,
                         # Docker, git, MCP servers
ai --status              # just the gateway health check
ai mcp list              # MCP servers for the agent; see AGENT.md
eval "$(ai completion bash)"                         # in ~/.bashrc
eval "$(ai completion zsh)"                          # in ~/.zshrc
ai completion fish > ~/.config/fish/completions/ai.fish
```

## Scripting

- **stdout carries only the answer.** Notes, warnings and errors go to stderr, so `ai "…" > answer.md` captures just
  the answer.
- **Exit codes:** `0` success, `1` an error (the gateway, a limit, configuration), `2` a usage error, `130`
  interrupted.
- **Environment:**
  - `BAALEBOS_API_KEY` and `BAALEBOS_API_URL`: the key and the gateway;
  - `BAALEBOS_API_STYLE`: `auto`, `v1` or `legacy`;
  - `BAALEBOS_PROFILE`: the profile to use when `-p` is not given (overrides `defaults.profile`);
  - provider keys for direct profiles: `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, ... (see `ai setup`);
  - `BAALEBOS_CONFIG_DIR`: where `config.toml` and `credentials.json` live;
  - `BAALEBOS_DATA_DIR`: where `history.db` lives;
  - `BAALEBOS_NO_HISTORY=1`: save nothing;
  - `NO_COLOR=1`: plain output.
