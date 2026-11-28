import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deps.sh"


class DependencyScriptTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.source = root / "sources" / "example"
        self.source.mkdir(parents=True)
        self.git(self.source, "init", "-q")

        self.project = root / "journey"
        scripts = self.project / "scripts"
        scripts.mkdir(parents=True)
        shutil.copyfile(SCRIPT, scripts / "deps.sh")
        self.checkout = self.project / ".deps" / "example"

        self.pin(self.commit_source("old"))
        installed = self.prepare(source=self.source.parent)
        self.assertEqual(installed.returncode, 0, installed.stderr)

    def git(self, directory, *args):
        return subprocess.run(
            ["git", "-C", str(directory), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit_source(self, text):
        (self.source / "version.txt").write_text(text, encoding="utf-8")
        self.git(self.source, "add", "version.txt")
        self.git(
            self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", text,
        )
        return self.git(self.source, "rev-parse", "HEAD")

    def pin(self, revision):
        (self.project / "deps.lock").write_text(
            f"example {self.source.as_uri()} {revision[:7]}\n", encoding="utf-8",
        )

    def prepare(self, *, source=None):
        env = os.environ.copy()
        env.pop("SUPPORT_DEPS_SOURCE", None)
        if source is not None:
            env["SUPPORT_DEPS_SOURCE"] = str(source)
        return subprocess.run(
            ["bash", "scripts/deps.sh"], cwd=self.project, env=env,
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_refreshes_an_existing_checkout_and_skips_when_current(self):
        old = self.git(self.checkout, "rev-parse", "HEAD")
        new = self.commit_source("new")
        self.pin(new)
        updated = self.prepare(source=self.source.parent)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), new)
        self.assertEqual((self.checkout / "version.txt").read_text(encoding="utf-8"), "new")

        missing_source = self.project / "missing-source"
        repeated = self.prepare(source=missing_source)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertIn(f"跳过 example（已在 {new[:7]}）", repeated.stdout)

        self.pin(old)
        reverted = self.prepare(source=missing_source)
        self.assertEqual(reverted.returncode, 0, reverted.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), old)
        self.assertEqual((self.checkout / "version.txt").read_text(encoding="utf-8"), "old")

    def test_preserves_local_changes_when_pin_moves(self):
        old = self.git(self.checkout, "rev-parse", "HEAD")
        self.pin(self.commit_source("new"))
        edited = self.checkout / "version.txt"
        edited.write_text("local edit", encoding="utf-8")

        refused = self.prepare(source=self.source.parent)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("未提交的改动", refused.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), old)
        self.assertEqual(edited.read_text(encoding="utf-8"), "local edit")

    def test_refuses_a_dirty_checkout_even_at_the_locked_commit(self):
        pinned = self.git(self.checkout, "rev-parse", "HEAD")
        edited = self.checkout / "version.txt"
        edited.write_text("local edit", encoding="utf-8")

        refused = self.prepare(source=self.source.parent)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("未提交的改动", refused.stderr)
        self.assertNotIn("跳过", refused.stdout)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), pinned)
        self.assertEqual(edited.read_text(encoding="utf-8"), "local edit")

    def test_refreshes_from_lock_url_when_pin_is_on_another_branch(self):
        default = self.git(self.source, "branch", "--show-current")
        self.git(self.source, "checkout", "-qb", "update")
        new = self.commit_source("new")
        self.git(self.source, "checkout", "-q", default)
        self.pin(new)

        updated = self.prepare()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), new)
