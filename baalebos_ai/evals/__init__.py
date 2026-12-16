"""`ai eval`: measure the coding agent on built-in tasks (pass rate, steps, tokens, tool-call validity, time).
See docs/EVALS.md."""
from .runner import Report, TaskResult, run_all, run_task
from .tasks import TASKS, EvalTask

__all__ = ["EvalTask", "Report", "TASKS", "TaskResult", "run_all", "run_task"]
