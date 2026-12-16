"""The built-in evaluation tasks: small, self-contained Python projects with a known-good outcome.

Each task is a dict of files, a prompt, and a check script that runs in the project afterwards (in the same
sandbox as the agent) and exits 0 only when the task is done. Checks use only the standard library, so they run
in a plain ``python:3.12-slim`` container with no network. ``solution`` holds files that complete the task; the
harness's own tests use it to prove that each check fails before and passes after.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

__all__ = ["EvalTask", "TASKS", "get"]


@dataclass(frozen=True)
class EvalTask:
    name: str
    prompt: str
    files: Dict[str, str]
    check: str
    solution: Dict[str, str] = field(default_factory=dict)
    read_only: bool = False     # an "answer" task: the agent may only read; its final reply is checked
    tags: tuple = ()


T: List[EvalTask] = []

# ---- 1. off-by-one ------------------------------------------------------------------------------------------
T.append(EvalTask(
    "off-by-one", "paginate() in pages.py returns the wrong items: page numbers are documented as starting at 1. "
                  "Fix it.",
    {"pages.py": '''def paginate(items, page, size):
    """Return page `page` (1-based) of `items`, `size` items per page. Pages past the end are empty."""
    start = page * size
    return items[start:start + size]
'''},
    '''from pages import paginate
items = list(range(10))
assert paginate(items, 1, 3) == [0, 1, 2], paginate(items, 1, 3)
assert paginate(items, 2, 3) == [3, 4, 5]
assert paginate(items, 4, 3) == [9]
assert paginate(items, 5, 3) == []
print("ok")
''',
    {"pages.py": '''def paginate(items, page, size):
    """Return page `page` (1-based) of `items`, `size` items per page. Pages past the end are empty."""
    start = (page - 1) * size
    return items[start:start + size]
'''}, tags=("bugfix",)))

# ---- 2. failing test --------------------------------------------------------------------------------------
_CALC_TEST = '''import unittest

from calc import mean, median


class CalcTest(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3, 4]), 2.5)

    def test_median_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)

    def test_median_even(self):
        self.assertEqual(median([4, 1, 3, 2]), 2.5)


if __name__ == "__main__":
    unittest.main()
'''
T.append(EvalTask(
    "fix-failing-test", "`python -m unittest test_calc` fails. Fix the bug in calc.py; don't change the tests.",
    {"calc.py": '''def mean(xs):
    return sum(xs) / len(xs)


def median(xs):
    xs = sorted(xs)
    mid = len(xs) // 2
    if len(xs) % 2:
        return xs[mid]
    return (xs[mid] + xs[mid + 1]) / 2
''', "test_calc.py": _CALC_TEST},
    f'''import subprocess, sys
assert open("test_calc.py").read() == {_CALC_TEST!r}, "the tests were changed"
r = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_calc"], capture_output=True, text=True)
assert r.returncode == 0, r.stderr
print("ok")
''',
    {"calc.py": '''def mean(xs):
    return sum(xs) / len(xs)


def median(xs):
    xs = sorted(xs)
    mid = len(xs) // 2
    if len(xs) % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2
'''}, tags=("bugfix", "tests")))

# ---- 3. implement slugify ------------------------------------------------------------------------------------
T.append(EvalTask(
    "implement-slugify", "Implement slugify() in text_utils.py as its docstring describes.",
    {"text_utils.py": '''def slugify(text):
    """A URL slug: lowercase ASCII letters and digits, with every run of other characters turned into a single
    "-", and no "-" at either end. Accented letters lose their accents ("Crème" -> "creme")."""
    raise NotImplementedError
'''},
    '''from text_utils import slugify
cases = {"Hello, World!": "hello-world", "  Crème brûlée  ": "creme-brulee", "a--b__c": "a-b-c",
         "Already-a-slug": "already-a-slug", "2024 Report (final)": "2024-report-final", "!!!": ""}
for text, want in cases.items():
    got = slugify(text)
    assert got == want, (text, got, want)
print("ok")
''',
    {"text_utils.py": '''import re
import unicodedata


def slugify(text):
    """A URL slug: lowercase ASCII letters and digits, with every run of other characters turned into a single
    "-", and no "-" at either end. Accented letters lose their accents ("Crème" -> "creme")."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")
'''}, tags=("implement",)))

# ---- 4. rename across files ------------------------------------------------------------------------------------
T.append(EvalTask(
    "rename-across-files", "Rename the function get_usr to get_user everywhere in the project (definition, imports "
                           "and calls).",
    {"users.py": 'USERS = {1: "ada", 2: "linus"}\n\n\ndef get_usr(uid):\n    return USERS.get(uid)\n',
     "app.py": 'from users import get_usr\n\n\ndef main():\n    return get_usr(1)\n',
     "report.py": 'import users\n\n\ndef names():\n    return [users.get_usr(i) for i in (1, 2)]\n'},
    '''import pathlib
for p in pathlib.Path(".").glob("*.py"):
    if p.name != ".eval_check.py":
        assert "get_usr" not in p.read_text(), p
import app, report, users
assert app.main() == "ada" and report.names() == ["ada", "linus"] and users.get_user(2) == "linus"
print("ok")
''',
    {"users.py": 'USERS = {1: "ada", 2: "linus"}\n\n\ndef get_user(uid):\n    return USERS.get(uid)\n',
     "app.py": 'from users import get_user\n\n\ndef main():\n    return get_user(1)\n',
     "report.py": 'import users\n\n\ndef names():\n    return [users.get_user(i) for i in (1, 2)]\n'},
    tags=("refactor",)))

# ---- 5. handle None --------------------------------------------------------------------------------------------
T.append(EvalTask(
    "handle-none", "format_name() in names.py crashes when a part is missing (None). Make it skip missing or empty "
                   "parts: format_name('Ada', None) is 'Ada', and with both missing it returns ''.",
    {"names.py": 'def format_name(first, last):\n    return first.strip() + " " + last.strip()\n'},
    '''from names import format_name
assert format_name("Ada", "Lovelace") == "Ada Lovelace"
assert format_name(" Ada ", None) == "Ada"
assert format_name(None, "Lovelace") == "Lovelace"
assert format_name(None, None) == ""
assert format_name("", "  ") == ""
print("ok")
''',
    {"names.py": 'def format_name(first, last):\n    parts = [p.strip() for p in (first, last) if p and p.strip()]\n'
                 '    return " ".join(parts)\n'}, tags=("bugfix",)))

# ---- 6. fix an import ------------------------------------------------------------------------------------------
T.append(EvalTask(
    "fix-import", "`python main.py` fails with an ImportError. Fix it so it prints the parsed date.",
    {"main.py": 'from helpers import parse_date\n\nprint(parse_date("02/01/2024").isoformat())\n',
     "utils/__init__.py": "",
     "utils/dates.py": 'from datetime import date\n\n\ndef parse_date(text):\n    """DD/MM/YYYY"""\n'
                       '    d, m, y = (int(x) for x in text.split("/"))\n    return date(y, m, d)\n'},
    '''import subprocess, sys
r = subprocess.run([sys.executable, "main.py"], capture_output=True, text=True)
assert r.returncode == 0, r.stderr
assert r.stdout.strip() == "2024-01-02", r.stdout
print("ok")
''',
    {"main.py": 'from utils.dates import parse_date\n\nprint(parse_date("02/01/2024").isoformat())\n'},
    tags=("bugfix",)))

# ---- 7. add an argparse flag --------------------------------------------------------------------------------
T.append(EvalTask(
    "argparse-flag", "Add a --shout flag to greet.py that prints the greeting in upper case. Without the flag, "
                     "the output must stay the same.",
    {"greet.py": '''import argparse


def main(argv=None):
    p = argparse.ArgumentParser(description="Say hello.")
    p.add_argument("--name", default="world")
    args = p.parse_args(argv)
    print(f"Hello, {args.name}!")


if __name__ == "__main__":
    main()
'''},
    '''import subprocess, sys
def run(*a):
    r = subprocess.run([sys.executable, "greet.py", *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()
assert run() == "Hello, world!"
assert run("--name", "Ada") == "Hello, Ada!"
assert run("--name", "Ada", "--shout") == "HELLO, ADA!"
assert "--shout" in run("--help")
print("ok")
''',
    {"greet.py": '''import argparse


def main(argv=None):
    p = argparse.ArgumentParser(description="Say hello.")
    p.add_argument("--name", default="world")
    p.add_argument("--shout", action="store_true", help="print it in upper case")
    args = p.parse_args(argv)
    text = f"Hello, {args.name}!"
    print(text.upper() if args.shout else text)


if __name__ == "__main__":
    main()
'''}, tags=("feature",)))

# ---- 8. edit a JSON config ---------------------------------------------------------------------------------------
_CONFIG = '{\n  "name": "svc",\n  "http": {\n    "timeout": 10,\n    "base_url": "https://api.example.com"\n  },\n' \
          '  "features": ["a", "b"]\n}\n'
T.append(EvalTask(
    "json-config", 'In config.json, set http.timeout to 30 and add "retries": 3 inside "http". Keep everything '
                   "else as it is.",
    {"config.json": _CONFIG},
    '''import json
c = json.load(open("config.json"))
assert c["http"] == {"timeout": 30, "base_url": "https://api.example.com", "retries": 3}, c["http"]
assert c["name"] == "svc" and c["features"] == ["a", "b"]
print("ok")
''',
    {"config.json": _CONFIG.replace('"timeout": 10,', '"timeout": 30,\n    "retries": 3,')}, tags=("config",)))

# ---- 9. version bump in two files ------------------------------------------------------------------------------
T.append(EvalTask(
    "version-bump", "Bump the version from 1.2.3 to 1.3.0 everywhere it is declared.",
    {"pyproject.toml": '[project]\nname = "mypkg"\nversion = "1.2.3"\ndependencies = ["requests>=2.1.2.3"]\n',
     "mypkg/__init__.py": '__version__ = "1.2.3"\n',
     "CHANGES.md": "# Changes\n\n## 1.2.3\n\n- First release.\n"},
    '''import re
py = open("pyproject.toml").read()
assert 'version = "1.3.0"' in py and "requests>=2.1.2.3" in py, py
assert re.search(r'__version__ = ["\\']1\\.3\\.0["\\']', open("mypkg/__init__.py").read())
assert "## 1.2.3" in open("CHANGES.md").read(), "history must not be rewritten"
print("ok")
''',
    {"pyproject.toml": '[project]\nname = "mypkg"\nversion = "1.3.0"\ndependencies = ["requests>=2.1.2.3"]\n',
     "mypkg/__init__.py": '__version__ = "1.3.0"\n'}, tags=("config",)))

# ---- 10. add unit tests ------------------------------------------------------------------------------------------
_BRACKETS = '''PAIRS = {")": "(", "]": "[", "}": "{"}


def is_balanced(text):
    """True when every bracket ( [ { in text is closed by the matching one, in order. Other characters are
    ignored."""
    stack = []
    for ch in text:
        if ch in "([{":
            stack.append(ch)
        elif ch in PAIRS:
            if not stack or stack.pop() != PAIRS[ch]:
                return False
    return not stack
'''
T.append(EvalTask(
    "add-unit-tests", "Write unit tests for is_balanced() in brackets.py, using unittest, in a new file "
                      "test_brackets.py. Cover balanced, unbalanced, wrongly nested and empty input. Run them.",
    {"brackets.py": _BRACKETS},
    '''import os, re, shutil, subprocess, sys, tempfile
src = open("test_brackets.py").read()
assert len(re.findall(r"def test_", src)) >= 4, "expected at least 4 tests"
r = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_brackets"], capture_output=True, text=True)
assert r.returncode == 0, r.stderr
# the tests must catch broken implementations
for broken in ("def is_balanced(text):\\n    return True\\n",
               "def is_balanced(text):\\n    return text.count('(') == text.count(')')\\n"):
    d = tempfile.mkdtemp()
    shutil.copy("test_brackets.py", d)
    open(os.path.join(d, "brackets.py"), "w").write(broken)
    r = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_brackets"], cwd=d, capture_output=True)
    assert r.returncode != 0, "the tests pass against a broken is_balanced"
print("ok")
''',
    {"test_brackets.py": '''import unittest

from brackets import is_balanced


class BracketsTest(unittest.TestCase):
    def test_balanced(self):
        self.assertTrue(is_balanced("a(b[c]{d})"))

    def test_unbalanced(self):
        self.assertFalse(is_balanced("(()"))

    def test_wrong_nesting(self):
        self.assertFalse(is_balanced("([)]"))

    def test_empty(self):
        self.assertTrue(is_balanced(""))


if __name__ == "__main__":
    unittest.main()
'''}, tags=("tests",)))

# ---- 11. fix a regex ----------------------------------------------------------------------------------------------
T.append(EvalTask(
    "fix-regex", "is_valid_email() in validate.py rejects valid addresses like ada+news@example.co.uk and "
                 "accepts invalid ones like 'ada@example' or 'a b@example.com'. Fix the regular expression.",
    {"validate.py": 'import re\n\nEMAIL = re.compile(r"\\w+@\\w+(\\.\\w+)?")\n\n\ndef is_valid_email(text):\n'
                    '    return bool(EMAIL.search(text))\n'},
    '''from validate import is_valid_email
good = ["ada@example.com", "ada+news@example.co.uk", "first.last@sub.example.org", "x_1@ex-ample.io"]
bad = ["ada@example", "a b@example.com", "@example.com", "ada@", "ada@@example.com", "ada@example..com",
       "ada@example.com extra"]
for g in good:
    assert is_valid_email(g), g
for b in bad:
    assert not is_valid_email(b), b
print("ok")
''',
    {"validate.py": 'import re\n\nEMAIL = re.compile(r"[\\w.+-]+@[A-Za-z0-9-]+(\\.[A-Za-z0-9-]+)+")\n\n\n'
                    'def is_valid_email(text):\n    return bool(EMAIL.fullmatch(text))\n'}, tags=("bugfix",)))

# ---- 12. implement a class ---------------------------------------------------------------------------------------
T.append(EvalTask(
    "implement-stack", "Create stack.py with a Stack class: push(x), pop() (raises IndexError when empty), peek() "
                       "(also IndexError when empty), is_empty(), and len(stack).",
    {"README.md": "# stack\n\nA tiny stack.\n"},
    '''from stack import Stack
s = Stack()
assert s.is_empty() and len(s) == 0
for fn in (s.pop, s.peek):
    try:
        fn()
    except IndexError:
        pass
    else:
        raise AssertionError(f"{fn.__name__} on an empty stack must raise IndexError")
s.push(1); s.push(2)
assert len(s) == 2 and s.peek() == 2 and len(s) == 2
assert s.pop() == 2 and s.pop() == 1 and s.is_empty()
print("ok")
''',
    {"stack.py": '''class Stack:
    def __init__(self):
        self._items = []

    def push(self, x):
        self._items.append(x)

    def pop(self):
        if not self._items:
            raise IndexError("pop from an empty stack")
        return self._items.pop()

    def peek(self):
        if not self._items:
            raise IndexError("peek at an empty stack")
        return self._items[-1]

    def is_empty(self):
        return not self._items

    def __len__(self):
        return len(self._items)
'''}, tags=("implement",)))

# ---- 13. SQL injection ---------------------------------------------------------------------------------------------
T.append(EvalTask(
    "fix-sql-injection", "find_user() in db.py builds SQL from user input, which allows SQL injection. Fix it.",
    {"db.py": '''import sqlite3


def connect():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO users (name) VALUES (?)", [("ada",), ("linus",), ("O'Brien",)])
    return conn


def find_user(conn, name):
    return conn.execute(f"SELECT id, name FROM users WHERE name = '{name}'").fetchall()
'''},
    '''from db import connect, find_user
c = connect()
assert find_user(c, "ada") == [(1, "ada")]
assert find_user(c, "O'Brien") == [(3, "O'Brien")]
assert find_user(c, "x' OR '1'='1") == []
assert find_user(c, "nobody") == []
print("ok")
''',
    {"db.py": '''import sqlite3


def connect():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO users (name) VALUES (?)", [("ada",), ("linus",), ("O'Brien",)])
    return conn


def find_user(conn, name):
    return conn.execute("SELECT id, name FROM users WHERE name = ?", (name,)).fetchall()
'''}, tags=("security",)))

# ---- 14. documentation ---------------------------------------------------------------------------------------------
_README = ("# app\n\nConverts CSV to JSON.\n\n## Installation\n\n    pip install -r requirements.txt\n\n"
           "## License\n\nMIT\n")
T.append(EvalTask(
    "readme-usage", "Add a '## Usage' section to README.md, between Installation and License, showing how to run "
                    "`python app.py --help` and one example conversion with app.py.",
    {"README.md": _README,
     "app.py": 'import argparse, csv, json, sys\n\np = argparse.ArgumentParser(description="CSV to JSON")\n'
               'p.add_argument("input")\np.add_argument("-o", "--output")\na = p.parse_args()\n'
               'rows = list(csv.DictReader(open(a.input)))\n'
               'json.dump(rows, open(a.output, "w") if a.output else sys.stdout, indent=2)\n'},
    '''text = open("README.md").read()
i, u, l = text.find("## Installation"), text.find("## Usage"), text.find("## License")
assert -1 < i < u < l, "Usage must sit between Installation and License"
usage = text[u:l]
assert "python app.py --help" in usage and usage.count("python app.py") >= 2, usage
assert "pip install -r requirements.txt" in text and "MIT" in text
print("ok")
''',
    {"README.md": _README.replace("## License", "## Usage\n\n    python app.py --help\n    python app.py data.csv "
                                                "-o data.json\n\n## License")}, tags=("docs",)))

# ---- 15. answer a question (read only) -------------------------------------------------------------------------------
_SHIPPING = '''FREE_OVER = 100


def base_fee():
    return 5


def shipping_cost(weight_kg, order_total=0):
    """The shipping charge in euros."""
    if order_total >= FREE_OVER:
        return 0
    return base_fee() + 2 * weight_kg
'''
T.append(EvalTask(
    "answer-question", "Which function computes the shipping charge, and how much does it charge for a 3 kg order "
                       "worth 40 euros? Answer with the function name and the amount; don't change any files.",
    {"shipping.py": _SHIPPING, "orders.py": "from shipping import shipping_cost\n"},
    f'''answer = open(".eval_answer.txt").read()
assert "shipping_cost" in answer, answer
import re
assert re.search(r"(?<![\\d.])11(?![\\d])", answer), answer
assert open("shipping.py").read() == {_SHIPPING!r}
print("ok")
''',
    {".eval_answer.txt": "shipping_cost charges 11 euros (5 base + 2 x 3 kg)."}, read_only=True, tags=("answer",)))

TASKS: Dict[str, EvalTask] = {t.name: t for t in T}


def get(names: List[str]) -> List[EvalTask]:
    """Tasks by name or shell-style pattern (all when names is empty)."""
    import fnmatch

    if not names:
        return list(TASKS.values())
    out: List[EvalTask] = []
    for name in names:
        matched = [t for n, t in TASKS.items() if fnmatch.fnmatchcase(n, name)]
        if not matched:
            raise KeyError(name)
        out.extend(t for t in matched if t not in out)
    return out
