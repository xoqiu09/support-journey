"""Load the pinned local imports without writing into their checkouts."""

import sys
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / ".deps"
ENTRY_POINTS = {
    "support-memory": "supportmemory/bot.py",
    "kb-retrieval-eval": "kbeval/retrieve.py",
    "support-answer-check": "answercheck/models.py",
    "support-actions": "supportactions/runner.py",
    "agent-watch": "agentwatch/alerts.py",
}


class MissingDependencies(RuntimeError):
    pass


@contextmanager
def dependency_imports():
    paths = [DEPS / name for name in ENTRY_POINTS]
    if any(not (DEPS / name / entry).is_file() for name, entry in ENTRY_POINTS.items()):
        raise MissingDependencies("先运行 scripts/deps.sh")

    sys.path[:0] = [str(path) for path in paths if str(path) not in sys.path]
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        sys.dont_write_bytecode = previous


def locked_commits():
    return {
        name: revision
        for name, _, revision in (line.split() for line in (ROOT / "deps.lock").read_text().splitlines())
    }
