"""Exercise the automation against real local Git repositories, without GitHub writes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("sync_upstream.py")


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.git(self.seed, "init", "-b", "main")
        self.git(self.seed, "config", "user.name", "Test")
        self.git(self.seed, "config", "user.email", "test@example.invalid")
        self.commit(self.seed, "shared.txt", "original\n", "Initial")
        self.upstream = self.root / "upstream.git"
        self.origin = self.root / "origin.git"
        self.git(self.root, "clone", "--bare", str(self.seed), str(self.upstream))
        self.git(self.root, "clone", "--bare", str(self.seed), str(self.origin))
        self.work = self.root / "work"
        self.git(self.root, "clone", str(self.origin), str(self.work))
        self.git(self.work, "config", "user.name", "Test")
        self.git(self.work, "config", "user.email", "test@example.invalid")
        self.git(self.work, "config", f"url.{self.upstream}.insteadOf",
                 "https://github.com/example/upstream.git")
        self.state = self.root / "api.json"
        self.state.write_text("[]")
        bindir = self.root / "bin"
        bindir.mkdir()
        fake = bindir / "gh"
        fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
from urllib.parse import parse_qs, urlsplit
args = sys.argv[1:]
endpoint = args[1]
path = pathlib.Path(os.environ["TEST_API_STATE"])
prs = json.loads(path.read_text())
if endpoint in ("repos/example/fork", "repos/example/upstream"):
    print(json.dumps({"default_branch": "main"}))
elif endpoint.startswith("repos/example/fork/pulls?"):
    query = parse_qs(urlsplit(endpoint).query)
    head = query["head"][0].split(":", 1)[1]
    print(json.dumps([p for p in prs if p["head"] == head and p["base"] == query["base"][0]]))
elif endpoint == "repos/example/fork/pulls" and "POST" in args:
    pr = json.load(sys.stdin)
    pr.update(number=1, state="open", html_url="https://github.com/example/fork/pull/1")
    prs.append(pr)
    path.write_text(json.dumps(prs))
    print(json.dumps(pr))
else:
    sys.exit("Unexpected API call: " + repr(args))
''')
        fake.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                        GITHUB_REPOSITORY="example/fork",
                        UPSTREAM_REPOSITORY="example/upstream",
                        TEST_API_STATE=str(self.state),
                        GITHUB_STEP_SUMMARY=str(self.root / "summary.md"))
        self.base = self.git(self.work, "rev-parse", "HEAD")

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True,
                                       stderr=subprocess.PIPE).strip()

    def commit(self, repo, name, content, title):
        (repo / name).write_text(content)
        self.git(repo, "add", "--", name)
        self.git(repo, "commit", "-m", title)
        return self.git(repo, "rev-parse", "HEAD")

    def add_upstream(self, name="upstream file.txt", content="new\n", title="Add parser"):
        tip = self.commit(self.seed, name, content, title)
        self.git(self.seed, "push", str(self.upstream), "main")
        return tip

    def run_sync(self):
        result = subprocess.run(["python3", str(SCRIPT)], cwd=self.work, env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        return result

    def prs(self):
        return json.loads(self.state.read_text())

    def test_no_changes_does_not_push_or_open_pr(self):
        self.run_sync()
        self.assertEqual(self.prs(), [])
        self.assertEqual(self.git(self.origin, "branch", "--list"), "* main")

    def test_clean_sync_preserves_fork_changes_and_lists_commits_and_files(self):
        self.base = self.commit(self.work, "fork.txt", "keep\n", "Fork customization")
        self.git(self.work, "push", "origin", "main")
        tip = self.add_upstream(title="Fix `parser` @someone <tag>")
        self.run_sync()
        pr, = self.prs()
        self.assertRegex(pr["title"], r"^同步上游 \d{4}-\d{2}-\d{2}$")
        self.assertTrue(pr["draft"])
        self.assertEqual(pr["base"], "main")
        self.assertIn("upstream file.txt", pr["body"])
        self.assertIn("Fix", pr["body"])
        self.assertNotIn("@someone", pr["body"])
        self.assertIn("&#64;someone", pr["body"])
        self.assertIn(tip, pr["body"])
        self.assertIn("未发现", pr["body"])
        self.assertEqual(self.git(self.origin, "show", f'{pr["head"]}:fork.txt'), "keep")
        self.assertEqual(self.git(self.origin, "rev-list", "--parents", "-n", "1", pr["head"]).split()[1:],
                         [self.base, tip])

    def test_conflict_is_draft_with_real_upstream_head_and_conflict_paths(self):
        self.base = self.commit(self.work, "shared.txt", "fork\n", "Fork change")
        self.git(self.work, "push", "origin", "main")
        tip = self.add_upstream("shared.txt", "upstream\n", "Upstream change")
        self.run_sync()
        pr, = self.prs()
        self.assertTrue(pr["draft"])
        self.assertIn("shared.txt", pr["body"].split("## 冲突检查")[1])
        self.assertEqual(self.git(self.origin, "rev-parse", pr["head"]), tip)
        self.assertEqual(self.git(self.origin, "show", "main:shared.txt"), "fork")

    def test_repeated_run_does_not_duplicate_or_overwrite_human_branch_changes(self):
        self.add_upstream()
        self.run_sync()
        pr, = self.prs()
        self.git(self.work, "switch", pr["head"])
        human = self.commit(self.work, "human.txt", "review\n", "Manual review")
        self.git(self.work, "push", "origin", pr["head"])
        self.run_sync()
        self.assertEqual(len(self.prs()), 1)
        self.assertEqual(self.git(self.origin, "rev-parse", pr["head"]), human)

    def test_closed_pr_is_not_reopened_for_same_snapshot(self):
        self.add_upstream()
        self.run_sync()
        prs = self.prs()
        prs[0]["state"] = "closed"
        self.state.write_text(json.dumps(prs))
        self.run_sync()
        self.assertEqual(len(self.prs()), 1)
        self.assertEqual(self.prs()[0]["state"], "closed")

    def test_deleted_and_renamed_files_are_listed(self):
        self.git(self.seed, "mv", "shared.txt", "renamed.txt")
        self.git(self.seed, "commit", "-m", "Rename parser")
        self.add_upstream("temporary.txt", "temporary\n", "Temporary file")
        self.git(self.seed, "rm", "temporary.txt")
        self.git(self.seed, "commit", "-m", "Remove temporary file")
        self.git(self.seed, "push", str(self.upstream), "main")
        self.run_sync()
        body = self.prs()[0]["body"]
        for value in ("shared.txt", "renamed.txt", "temporary.txt", "Rename parser", "Remove temporary file"):
            self.assertIn(value, body)

    def test_retry_after_push_recovers_branch_without_force_push(self):
        self.add_upstream()
        self.run_sync()
        pr, = self.prs()
        previous = self.git(self.origin, "rev-parse", pr["head"])
        self.state.write_text("[]")  # Simulate PR API failing after a successful push.
        self.run_sync()
        self.assertEqual(len(self.prs()), 1)
        self.assertEqual(self.git(self.origin, "rev-parse", pr["head"]), previous)

    def test_new_snapshot_gets_another_pr(self):
        self.add_upstream()
        self.run_sync()
        self.add_upstream("second.txt", "next\n", "Next upstream change")
        self.run_sync()
        self.assertEqual(len(self.prs()), 2)
        self.assertNotEqual(self.prs()[0]["head"], self.prs()[1]["head"])

    def test_merged_upstream_is_not_proposed_again(self):
        self.add_upstream()
        self.run_sync()
        pr, = self.prs()
        self.git(self.work, "fetch", "origin", pr["head"])
        self.git(self.work, "switch", "main")
        self.git(self.work, "merge", "--no-ff", "--no-edit", "FETCH_HEAD")
        self.git(self.work, "push", "origin", "main")
        self.base = self.git(self.work, "rev-parse", "HEAD")
        self.run_sync()
        self.assertEqual(len(self.prs()), 1)

    def test_unrelated_history_fails_without_pushing(self):
        self.git(self.seed, "checkout", "--orphan", "replacement")
        self.git(self.seed, "rm", "-rf", ".")
        self.commit(self.seed, "replacement.txt", "new history\n", "Rewrite")
        self.git(self.seed, "push", "--force", str(self.upstream), "HEAD:main")
        result = subprocess.run(["python3", str(SCRIPT)], cwd=self.work, env=self.env,
                                text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.prs(), [])
        self.assertEqual(self.git(self.origin, "branch", "--list"), "* main")


if __name__ == "__main__":
    unittest.main()
