# The `ai` command line

`ai` is installed with the Python package. Formatted output (Markdown, highlighted code) needs the optional
`cli` extra; without it everything works in plain text.

```bash
pip install "baalebos-ai[cli]"    # or: pip install baalebos-ai   (plain text only)
ai doctor                         # check the gateway, your key, config, Docker, git and MCP servers
```

- [One-shot prompts](#one-shot-prompts)
- [Context: files, diffs, the repository, project conventions](#context)
- [Conversations](#conversations)
- [Shell commands: `ai -x`](#shell-commands-ai--x)
- [Configuration and profiles](#configuration-and-profiles)
- [Other commands](#other-commands)
- [Scripting: output, exit codes, environment](#scripting)

The coding agent (`ai agent`) has its own page: [AGENT.md](AGENT.md).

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
model = "llama-3.3-70b-versatile"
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

## Other commands

```bash
ai models                # the models the gateway offers (--json for the raw list; not counted against your quota)
ai doctor                # version, gateway URL and health, key, config, rich, Docker, git, MCP servers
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
  - `BAALEBOS_CONFIG_DIR`: where `config.toml` and `credentials.json` live;
  - `BAALEBOS_DATA_DIR`: where `history.db` lives;
  - `BAALEBOS_NO_HISTORY=1`: save nothing;
  - `NO_COLOR=1`: plain output.
