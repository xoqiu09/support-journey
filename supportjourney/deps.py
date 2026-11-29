"""Load the pinned local imports without writing into their checkouts."""

import subprocess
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
    if not DEPS.is_dir():
        raise MissingDependencies("先运行 scripts/deps.sh")

    pins = {
        name: revision
        for name, _, revision in (line.split() for line in (ROOT / "deps.lock").read_text().splitlines())
    }
    commits = {}
    for name in ENTRY_POINTS:
        revision = pins.get(name)
        if revision is None:
            raise MissingDependencies(f"deps.lock 缺少 {name} 的锁定提交")

        checkout = DEPS / name
        result = subprocess.run(
            ["git", f"--git-dir={checkout / '.git'}", "rev-parse", "HEAD", f"{revision}^{{commit}}"],
            capture_output=True, text=True,
        )
        hashes = result.stdout.splitlines()
        if result.returncode or len(hashes) != 2 or hashes[0] != hashes[1]:
            raise MissingDependencies(f"{name} 的已安装版本与锁定提交 {revision} 不一致，请重新运行 scripts/deps.sh")

        status = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True, text=True,
        )
        if status.returncode:
            raise MissingDependencies(f"无法检查 {name} 的本地改动，请重新运行 scripts/deps.sh")
        if status.stdout:
            raise MissingDependencies(f"{name} 有未提交的改动，请先处理这些改动，再重新运行 scripts/deps.sh")
        commits[name] = revision
    return commits
