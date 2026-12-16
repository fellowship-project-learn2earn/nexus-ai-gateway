"""Everyday developer commands: `ai commit`, `ai review`, `ai explain` and `ai test-fix`.

They use the same model settings as `ai` (-p, --model, defaults.profile, ...). Nothing here changes your
repository without asking: `ai commit` shows the message first (unless --yes), and `ai test-fix` hands the
fixing to `ai agent`, with its usual permission prompts and sandbox.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..context import Context, _attach_file, _attach_path, git_root
from ..exceptions import BaalebosError
from ..profiles import Backend
from ..render import Renderer
from .common import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    add_generation_flags,
    backend_for,
    interactive,
    load_config,
    resolve_options,
    run_safely,
    stdin_text,
    system_messages,
)

__all__ = ["commit_main", "review_main", "explain_main", "testfix_main", "clean_message", "parse_findings",
           "find_symbol", "detect_test_command"]

MAX_DIFF_CHARS = 80_000
SEVERITIES = ("critical", "high", "medium", "low")


# ---- shared ------------------------------------------------------------------------------------------------
def _git(args: Sequence[str], cwd: Optional[Path] = None, check: bool = True) -> Optional[str]:
    try:
        out = subprocess.run(["git", *args], cwd=str(cwd or Path.cwd()), capture_output=True, text=True,
                             timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if check and out.returncode != 0:
        return None
    return out.stdout


def _cap(text: str, limit: int = MAX_DIFF_CHARS) -> Tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n[... diff truncated to fit the size limit ...]\n", True


_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```[\w+-]*\s*\n(.*?)\n?```\s*$", re.S)


def _strip_wrapping(text: str) -> str:
    text = _THINK.sub("", text or "").strip()
    m = _FENCE.match(text)
    return (m.group(1) if m else text).strip()


def _base_parser(prog: str, description: str, epilog: str = "") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description=description, epilog=epilog or None)
    add_generation_flags(p)
    p.add_argument("--plain", action="store_true", help="plain text, even on a terminal (also: NO_COLOR=1)")
    return p


def _model(args: argparse.Namespace) -> Tuple[Renderer, Backend, List[dict]]:
    """Renderer, backend and the system messages (project instructions included) for these flags."""
    cfg = load_config()
    opts = resolve_options(args, cfg)
    ui = Renderer("plain" if args.plain else opts.render)
    return ui, backend_for(args, cfg, opts, ui), system_messages(opts, args)


# The backend factory, replaced in tests.
make_model: Callable[[argparse.Namespace], Tuple[Renderer, Backend, List[dict]]] = _model


# ---- ai commit ---------------------------------------------------------------------------------------------
COMMIT_PROMPT = """You write git commit messages. Reply with the message only: no preamble, quotes or code fences.

- First line: a summary of at most 72 characters, in the imperative mood ("Add", "Fix", not "Added").
- If the change needs it, a blank line and then a short body wrapped at 72 columns that says what changed
  and why. Skip the body for small, obvious changes.
- Follow the style of the repository's recent commit subjects below (for example a "feat:"/"fix:" prefix or
  a scope) when they have a consistent one.
- Describe only what the diff shows; do not invent motivation."""


def clean_message(text: str) -> str:
    """The model's reply as a commit message: no think tags, fences, quotes or "Commit message:" label."""
    text = _strip_wrapping(text)
    text = re.sub(r"^(?:\*\*)?(?:suggested )?commit message:?(?:\*\*)?:?\s*\n?", "", text, flags=re.I).strip()
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'`":
        text = text[1:-1].strip()
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _commit_request(diff: str, stat: str, recent: str, hint: str) -> str:
    parts = []
    if recent.strip():
        parts.append(f"Recent commit subjects (newest first):\n{recent.strip()}")
    if hint:
        parts.append(f"Note from the author about this change: {hint}")
    parts.append(f"Files changed:\n{stat.strip()}")
    parts.append(f"Staged diff:\n{diff}")
    return "\n\n".join(parts)


def _git_commit(message: str, edit: bool, extra: Sequence[str] = ()) -> int:
    fd, path = tempfile.mkstemp(prefix="ai-commit-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(message.rstrip() + "\n")
        # hooks (pre-commit, commit-msg) run as usual; -e opens your editor on the message
        return subprocess.run(["git", "commit", *(["-e"] if edit else []), "-F", path, *extra]).returncode
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def commit_main(argv: List[str], read: Callable[[str], str] = input) -> int:
    p = _base_parser("ai commit", "Write a commit message for the staged changes, then commit.",
                     'Examples:  ai commit  |  ai commit -a  |  ai commit -m "fixes the login race"  |  '
                     "ai commit --print")
    p.add_argument("-a", "--all", action="store_true", help="stage changes to tracked files first (git add -u)")
    p.add_argument("-m", "--hint", default="", help="a note about the change for the model to take into account")
    p.add_argument("-y", "--yes", action="store_true", help="commit without asking")
    p.add_argument("--print", dest="print_only", action="store_true", help="print the message and don't commit")
    p.add_argument("--no-verify", action="store_true", help="pass --no-verify to git commit (skip hooks)")
    args = p.parse_args(argv)
    cfg_ui = Renderer("plain" if args.plain else "auto")

    if git_root() is None:
        cfg_ui.error("Not a git repository.")
        return EXIT_USAGE
    if args.all and _git(["add", "-u"]) is None:
        cfg_ui.error("git add -u failed.")
        return EXIT_ERROR
    diff = _git(["--no-pager", "diff", "--staged", "--no-color", "--no-ext-diff"]) or ""
    if not diff.strip():
        cfg_ui.error("Nothing is staged. Stage files with `git add`, or use `ai commit -a` for all tracked changes.")
        return EXIT_USAGE
    stat = _git(["--no-pager", "diff", "--staged", "--stat", "--no-color"]) or ""
    recent = _git(["--no-pager", "log", "-15", "--format=%s"]) or ""
    diff, cut = _cap(diff)
    if cut:
        cfg_ui.warn(f"The staged diff is large; the model sees the first {MAX_DIFF_CHARS:,} characters and the "
                    "full file list.")
    extra = ["--no-verify"] if args.no_verify else []

    ui, backend, system = make_model(args)

    def generate() -> str:
        messages = [{"role": "system", "content": COMMIT_PROMPT}, *system,
                    {"role": "user", "content": _commit_request(diff, stat, recent, args.hint)}]
        message = clean_message(backend.chat(messages))
        if not message:
            raise BaalebosError("The model returned an empty message.")
        return message

    def go() -> int:
        try:
            message = generate()
            if args.print_only:
                print(message)
                return EXIT_OK
            if args.yes:
                return _git_commit(message, edit=False, extra=extra)
            if not interactive():
                ui.error("Not a terminal, so there is no one to confirm the commit. Use --yes to commit, or "
                         "--print to see the message.")
                print(message)
                return EXIT_USAGE
            while True:
                print("\n" + message + "\n")
                try:
                    answer = (read("[c]ommit / [e]dit / [r]egenerate / [q]uit: ") or "").strip().lower()[:1]
                except EOFError:
                    answer = "q"
                if answer == "c":
                    return _git_commit(message, edit=False, extra=extra)
                if answer == "e":
                    return _git_commit(message, edit=True, extra=extra)
                if answer == "r":
                    message = generate()
                    continue
                if answer == "q":
                    ui.note("Not committed. The changes are still staged.")
                    return EXIT_OK
        finally:
            backend.close()

    return run_safely(ui, go)


# ---- ai review ---------------------------------------------------------------------------------------------
REVIEW_PROMPT = """You are a careful senior engineer reviewing a code change. Look for real problems: bugs,
security issues, data loss, race conditions, broken error handling, missing edge cases, API misuse and
performance traps. Mention style only when it hides a bug. Do not praise and do not repeat the diff.

Reply with JSON only, in this shape:
{"summary": "one or two sentences on the change and its overall risk",
 "findings": [{"severity": "critical|high|medium|low", "file": "path/in/diff", "line": 123,
               "title": "short statement of the problem", "detail": "why it is wrong and how to fix it"}]}

Use the line numbers of the new version of the file. An empty "findings" list is fine when nothing is wrong."""


def parse_findings(text: str) -> Optional[Dict[str, Any]]:
    """The model's review as {"summary", "findings"}, or None when it is not the JSON asked for."""
    text = _strip_wrapping(text)
    data: Any = None
    try:
        data = json.loads(text)
    except ValueError:
        starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
        if starts:
            try:
                data, _ = json.JSONDecoder().raw_decode(text[min(starts):])
            except ValueError:
                data = None
    if isinstance(data, list):
        data = {"summary": "", "findings": data}
    if not isinstance(data, dict) or not isinstance(data.get("findings", []), list):
        return None
    findings = []
    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        severity = str(f.get("severity", "low")).lower()
        line = f.get("line")
        try:
            line = int(line) if line not in (None, "") else None
        except (TypeError, ValueError):
            line = None
        findings.append({"severity": severity if severity in SEVERITIES else "low",
                         "file": str(f.get("file") or ""), "line": line,
                         "title": str(f.get("title") or "").strip(), "detail": str(f.get("detail") or "").strip()})
    findings.sort(key=lambda f: (SEVERITIES.index(f["severity"]), f["file"], f["line"] or 0))
    return {"summary": str(data.get("summary") or "").strip(), "findings": findings}


def _review_diff(args: argparse.Namespace) -> Tuple[Optional[str], str]:
    """(diff, description) for the requested range."""
    base = ["--no-pager", "diff", "--no-color", "--no-ext-diff"]
    if args.staged:
        return _git([*base, "--staged"]), "staged changes"
    if args.base:
        return _git([*base, f"{args.base}...HEAD"]), f"changes since {args.base}"
    if args.range:
        return _git([*base, args.range]), args.range
    return _git([*base, "HEAD"]), "uncommitted changes"


def _render_review(review: Dict[str, Any]) -> str:
    lines = []
    if review["summary"]:
        lines.append(review["summary"])
        lines.append("")
    if not review["findings"]:
        lines.append("No problems found.")
    for f in review["findings"]:
        where = f["file"] + (f":{f['line']}" if f["line"] else "")
        lines.append(f"{f['severity'].upper():<8} {where}  {f['title']}")
        if f["detail"]:
            lines.extend("         " + d for d in f["detail"].splitlines())
    return "\n".join(lines)


def review_main(argv: List[str]) -> int:
    p = _base_parser("ai review", "Review a diff for bugs and risks, most severe first, with file:line.",
                     "Examples:  ai review  |  ai review --staged  |  ai review --base main  |  "
                     "ai review HEAD~3..HEAD  |  ai review --base main --json --fail-on high   (CI)")
    p.add_argument("range", nargs="?", help="a revision or range to review (default: uncommitted changes vs HEAD)")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--staged", action="store_true", help="review only the staged changes")
    which.add_argument("--base", metavar="BRANCH", help="review this branch's changes since it left BRANCH")
    p.add_argument("--json", action="store_true", help="print the findings as JSON")
    p.add_argument("--fail-on", choices=SEVERITIES, metavar="SEVERITY",
                   help="exit 1 when a finding is this severe or worse (critical, high, medium, low)")
    args = p.parse_args(argv)
    if args.range and (args.staged or args.base):
        p.error("give a range, --staged or --base, not several")
    early = Renderer("plain" if args.plain else "auto")
    if git_root() is None:
        early.error("Not a git repository.")
        return EXIT_USAGE
    diff, what = _review_diff(args)
    if diff is None:
        early.error(f"git diff failed for {what} (is the revision right, and is there a first commit?).")
        return EXIT_USAGE
    if not diff.strip():
        early.note(f"Nothing to review: no {what}.")
        if args.json:
            print(json.dumps({"summary": "", "findings": [], "reviewed": what}, indent=2))
        return EXIT_OK
    diff, cut = _cap(diff)
    if cut:
        early.warn(f"The diff is large; the review covers its first {MAX_DIFF_CHARS:,} characters.")

    ui, backend, system = make_model(args)

    def go() -> int:
        try:
            answer = backend.chat([{"role": "system", "content": REVIEW_PROMPT}, *system,
                                   {"role": "user", "content": f"Review these {what}:\n\n{diff}"}])
        finally:
            backend.close()
        review = parse_findings(answer)
        if review is None:
            if args.json or args.fail_on:
                ui.error("The model did not answer in the expected JSON format; try again or another model (-p).")
                return EXIT_ERROR
            ui.answer(answer)
            return EXIT_OK
        if args.json:
            print(json.dumps({**review, "reviewed": what}, indent=2))
        else:
            print(_render_review(review))
        if args.fail_on:
            limit = SEVERITIES.index(args.fail_on)
            if any(SEVERITIES.index(f["severity"]) <= limit for f in review["findings"]):
                return EXIT_ERROR
        return EXIT_OK

    return run_safely(ui, go)


# ---- ai explain --------------------------------------------------------------------------------------------
EXPLAIN_PROMPT = """You explain code and errors to a developer who works on this project. Be concrete and
brief: what it does (or what went wrong and the likely cause), how it fits with the code around it, and anything
surprising or risky. For an error, end with the most likely fix. Refer to code as file:line."""

_DEFINITION = (r"(\b(def|class|function|func|fn|const|let|var|type|interface|struct|enum|trait|module|"
               r"record|object)\s+\*?{name}\b|\b{name}\s*[:=]\s*(async\s+)?(function\b|\())")
_SYMBOL = re.compile(r"^[A-Za-z_$][\w$]*(?:[.:]{1,2}[A-Za-z_$][\w$]*)*$")


def find_symbol(name: str, cwd: Optional[Path] = None, limit: int = 3) -> List[Tuple[str, int]]:
    """Where `name` (or the last part of `Class.method`) is defined: [(path, line)] via git grep."""
    short = re.split(r"[.:]+", name)[-1]
    pattern = _DEFINITION.format(name=re.escape(short))
    cwd = cwd or Path.cwd()
    # tracked and untracked (not ignored) files in a repository; every file under cwd outside one
    args = ["grep", "--untracked" if git_root(cwd) else "--no-index", "-n", "-I", "-E", pattern]
    out = _git(args, cwd) or ""
    hits = []
    for line in out.splitlines():
        path, _, rest = line.partition(":")
        num, _, _ = rest.partition(":")
        if num.isdigit():
            hits.append((path, int(num)))
    return hits[:limit]


def explain_main(argv: List[str]) -> int:
    p = _base_parser("ai explain", "Explain a file, a line range, a symbol, or an error piped in.",
                     "Examples:  ai explain src/app.py:40-80  |  ai explain parse_config  |  "
                     "pytest 2>&1 | ai explain  |  ai explain Store.trim -q \"why keep the first message?\"")
    p.add_argument("target", nargs="?", help="a path, path:start-end, or a symbol name")
    p.add_argument("-q", "--question", default="", help="what you want to know (default: a general explanation)")
    p.add_argument("--no-stream", action="store_true", help="print the answer when it is complete")
    args = p.parse_args(argv)
    early = Renderer("plain" if args.plain else "auto")
    piped = stdin_text()
    if not args.target and not piped:
        p.print_usage(sys.stderr)
        print("Name a file, a range or a symbol, or pipe an error in, e.g.  pytest 2>&1 | ai explain",
              file=sys.stderr)
        return EXIT_USAGE

    ctx = Context()
    what = "the input below"
    if args.target:
        cwd = Path.cwd()
        if _attach_path(ctx, args.target, cwd):
            what = args.target
        elif _SYMBOL.match(args.target):
            hits = find_symbol(args.target)
            if not hits:
                early.error(f"{args.target}: no such file, and no definition of it found (git grep).")
                return EXIT_USAGE
            for path, line in hits:
                _attach_file(ctx, cwd / path, cwd, max(1, line - 40), line + 40)
            what = f"`{args.target}` (defined at {', '.join(f'{p}:{n}' for p, n in hits)})"
        else:
            early.error(f"{args.target}: no such file.")
            return EXIT_USAGE
    if piped:
        ctx.add("piped input", piped)
    for w in ctx.warnings:
        early.warn(w)
    question = args.question or f"Explain {what}."
    if args.question and args.target:
        question = f"About {what}: {args.question}"

    ui, backend, system = make_model(args)

    def go() -> int:
        messages = [{"role": "system", "content": EXPLAIN_PROMPT}, *system,
                    {"role": "user", "content": question + "\n\n" + ctx.render()}]
        try:
            if args.no_stream:
                ui.answer(backend.chat(messages))
            else:
                ui.stream(backend.stream(messages))
        finally:
            backend.close()
        return EXIT_OK

    return run_safely(ui, go)


# ---- ai test-fix -------------------------------------------------------------------------------------------
def detect_test_command(root: Path) -> Optional[List[str]]:
    """The project's usual test command, from the files in its root."""
    if (root / "package.json").is_file():
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        if "test" in scripts:
            return ["npm", "test", "--silent"]
    if (root / "Cargo.toml").is_file():
        return ["cargo", "test"]
    if (root / "go.mod").is_file():
        return ["go", "test", "./..."]
    python = any((root / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini"))
    if python or (root / "tests").is_dir() or list(root.glob("test_*.py")):
        return ["pytest", "-x", "-q"] if shutil.which("pytest") else [sys.executable, "-m", "pytest", "-x", "-q"]
    if (root / "Makefile").is_file() and re.search(r"^test:", (root / "Makefile").read_text(errors="replace"), re.M):
        return ["make", "test"]
    return None


def _run_tests(cmd: List[str], root: Path, timeout: int) -> Tuple[int, str]:
    try:
        out = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout,
                             errors="replace")
    except FileNotFoundError:
        return 127, f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return out.returncode, (out.stdout or "") + (out.stderr or "")


def _literal(pattern: str) -> str:
    """`pattern` as an fnmatch pattern that matches only itself."""
    return re.sub(r"([*?\[])", r"[\1]", pattern)


def _tail(text: str, lines: int) -> str:
    return "\n".join(text.rstrip().splitlines()[-lines:])


def testfix_main(argv: List[str], run_agent: Optional[Callable[[List[str]], int]] = None) -> int:
    rest: List[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(
        prog="ai test-fix", description="Run the tests; if they fail, let the agent fix the code, then run them "
                                        "again to check.",
        epilog="Examples:  ai test-fix  |  ai test-fix -- pytest tests/test_api.py -x  |  "
               "ai test-fix --sandbox --yes -- npm test")
    p.add_argument("-p", "--profile", help="the profile for the agent")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--sandbox", action="store_true", help="the agent runs commands in Docker (see ai agent)")
    mode.add_argument("--no-sandbox", action="store_true", help="the agent runs commands on this machine")
    p.add_argument("-y", "--yes", action="store_true", help="approve the agent's edits (needs --sandbox)")
    p.add_argument("--max-steps", type=int, help="most agent steps (default: agent.max_steps)")
    p.add_argument("--timeout", type=int, default=900, help="seconds a test run may take (default 900)")
    p.add_argument("--plain", action="store_true", help="plain output")
    p.add_argument("--no-history", action="store_true", help="don't save the agent session")
    args = p.parse_args(argv)
    ui = Renderer("plain" if args.plain else "auto")
    root = git_root() or Path.cwd()
    cmd = rest or detect_test_command(root)
    if not cmd:
        ui.error("Could not tell how to run this project's tests. Give the command after --, e.g. "
                 "`ai test-fix -- make check`.")
        return EXIT_USAGE
    shown = shlex.join(cmd)

    ui.note(f"$ {shown}")
    code, output = _run_tests(cmd, root, args.timeout)
    if code == 0:
        ui.note("The tests pass; nothing to fix.")
        return EXIT_OK
    if code in (124, 127):
        ui.error(output)
        return EXIT_ERROR
    ui.out.write(_tail(output, 30) + "\n")
    ui.warn(f"`{shown}` failed (exit {code}). Handing it to the agent…")

    task = (f"The test command `{shown}` fails (exit code {code}). The last part of its output:\n\n```\n"
            f"{_tail(output, 200)}\n```\n\nFind the root cause and fix the code. Change a test only if the test "
            f"itself is wrong, and say so. When done, run `{shown}` to confirm that it passes.")
    agent_argv = ["--allow", _literal(shown)]
    for flag, on in (("--sandbox", args.sandbox), ("--no-sandbox", args.no_sandbox), ("--yes", args.yes),
                     ("--plain", args.plain), ("--no-history", args.no_history)):
        if on:
            agent_argv.append(flag)
    if args.profile:
        agent_argv += ["-p", args.profile]
    if args.max_steps:
        agent_argv += ["--max-steps", str(args.max_steps)]
    if run_agent is None:
        from .agent import main as run_agent
    agent_code = run_agent([*agent_argv, "--", task])
    if agent_code in (EXIT_INTERRUPTED, EXIT_USAGE):
        return agent_code

    ui.note(f"Checking: $ {shown}")
    code, output = _run_tests(cmd, root, args.timeout)
    if code == 0:
        ui.note("The tests pass now. Review the changes with `git diff` (or `ai review`).")
        return EXIT_OK
    ui.out.write(_tail(output, 30) + "\n")
    ui.error(f"`{shown}` still fails (exit {code}). The agent's changes are in place; see `git diff`. Undo them "
             "with `ai agent --undo`, or continue with `ai agent --resume <id> \"continue\"`.")
    return EXIT_ERROR
