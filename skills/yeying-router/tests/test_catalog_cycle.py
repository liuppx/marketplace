import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "catalog_cycle.py"
SPEC = importlib.util.spec_from_file_location("yeying_router_catalog_cycle", SCRIPT)
CATALOG_CYCLE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(CATALOG_CYCLE)


def result(outcome="no_change"):
    return {
        "outcome": outcome,
        "summary": "catalog checked",
        "migration_version": None,
        "providers": [],
        "scanned_providers": ["openai"],
        "models": [],
        "search_queries": ["site:platform.openai.com/docs/models OpenAI model catalog"],
        "sources": [],
        "tests": [],
        "blockers": [],
    }


class ResultValidationTests(unittest.TestCase):
    def test_accepts_no_change(self):
        no_change = result()
        no_change["sources"] = [{"provider_id": "openai", "url": "https://provider.example/models", "checked_at": "2026-12-27T01:00:00Z", "claim": "OpenAI public model catalog checked"}]
        self.assertEqual(CATALOG_CYCLE.validate_agent_result(no_change, dry_run=False, inventory={"openai"})["outcome"], "no_change")

    def test_candidate_requires_dry_run_and_source(self):
        candidate = result("candidate_found")
        candidate["sources"] = [{"provider_id": "openai", "url": "https://provider.example/models", "checked_at": "2026-12-27T01:00:00Z", "claim": "OpenAI public model catalog checked"}]
        with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "read-only rehearsal"):
            CATALOG_CYCLE.validate_agent_result(candidate, dry_run=False, inventory={"openai"})
        self.assertEqual(CATALOG_CYCLE.validate_agent_result(candidate, dry_run=True, inventory={"openai"})["outcome"], "candidate_found")

    def test_pr_requires_evidence_changed_models_and_passing_tests(self):
        pr = result("prepared")
        pr.update({
            "migration_version": "202612270100_refresh_test_catalog",
            "providers": ["openai"],
            "scanned_providers": ["openai", "anthropic"],
            "models": ["gpt-example"],
            "sources": [
                {"provider_id": "openai", "url": "https://platform.openai.com/docs/models", "checked_at": "2026-12-27T01:00:00Z", "claim": "official list includes model"},
                {"provider_id": "anthropic", "url": "https://docs.anthropic.com/en/docs/about-claude/models", "checked_at": "2026-12-27T01:00:00Z", "claim": "public model catalog checked with page coverage recorded"},
            ],
            "tests": [{"command": "go test ./internal/admin/model", "exit_code": 0, "summary": "passed"}],
        })
        self.assertEqual(CATALOG_CYCLE.validate_agent_result(pr, dry_run=False, inventory={"openai"})["outcome"], "prepared")
        pr["tests"][0]["exit_code"] = False
        with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "passing test receipts"):
            CATALOG_CYCLE.validate_agent_result(pr, dry_run=False, inventory={"openai"})

    def test_blocked_result_cannot_claim_a_pr(self):
        blocked = result("blocked")
        blocked["blockers"] = ["Search MCP unavailable"]
        blocked["pr_url"] = "https://github.com/yeying-community/router/pull/123"
        with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "schema"):
            CATALOG_CYCLE.validate_agent_result(blocked, dry_run=False, inventory={"openai"})

    def test_no_change_requires_the_source_inventory_even_if_claimed_scan_is_consistent(self):
        value = result()
        value["sources"] = [{"provider_id": "openai", "url": "https://provider.example/models",
                             "checked_at": "2026-12-27T01:00:00Z", "claim": "catalog"}]
        with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "inventory"):
            CATALOG_CYCLE.validate_agent_result(value, dry_run=True, inventory={"openai", "deepseek"})

    def test_gateway_can_report_a_blocker_before_the_first_query(self):
        value = result("blocked")
        value.update(search_queries=[], scanned_providers=[], blockers=["MCP unavailable"])
        self.assertEqual(CATALOG_CYCLE.validate_agent_result(value, dry_run=True, inventory={"openai"}), value)


class ConfigTests(unittest.TestCase):
    def test_requires_owner_only_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = root / "router"
            router.mkdir()
            config = {
                "schema_version": 1,
                "router_repo": str(router),
                "state_dir": str(root / "state"),
                "lock_file": str(root / "run" / "lock"),
                "codex_command": "/usr/bin/true",
                "codex_home": str(root / "codex"),
                "github_config": str(root / "github.toml"),
                "search_mcp_server": "web-research",
            }
            path = root / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            path.chmod(0o640)
            with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "owner"):
                CATALOG_CYCLE.load_config(str(path))

    def test_state_and_lock_must_be_outside_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = root / "router"
            router.mkdir()
            path = root / "config.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_repo": str(router),
                "state_dir": str(router / "state"),
                "lock_file": str(root / "lock"),
                "codex_command": "/usr/bin/true",
                "codex_home": str(root / "codex"),
                "github_config": str(root / "github.toml"),
                "search_mcp_server": "web-research",
            }), encoding="utf-8")
            path.chmod(0o600)
            with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "outside the Router repository"):
                CATALOG_CYCLE.load_config(str(path))


class StateTests(unittest.TestCase):
    def test_prunes_run_receipts_to_configured_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            runs = state / "runs"
            runs.mkdir(mode=0o700)
            (runs / "unrelated").mkdir()
            for index in range(1, 5):
                run = runs / f"20261227T000000-000000000-{index}"
                run.mkdir()
                (run / "receipt.json").write_text("{}")
                os.utime(run, (index, index))
            CATALOG_CYCLE.prune_run_dirs(state, 2)
            self.assertEqual(sorted(item.name for item in runs.iterdir()),
                             ["20261227T000000-000000000-3", "20261227T000000-000000000-4", "unrelated"])


class InstallationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "cron account"
        self.home.mkdir(mode=0o700)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        self.codex = self.home / ".codex"
        self.codex.mkdir(mode=0o700)
        self.installed = self.codex / "skills/yeying-router"
        shutil.copytree(SCRIPT.parents[1], self.installed, ignore=shutil.ignore_patterns("__pycache__"))
        self.wrapper = self.installed / "scripts/catalog-scheduled.sh"
        self.controller = self.installed / "scripts/catalog_cycle.py"
        self.github = self.codex / "skills/yeying-github"
        (self.github / "scripts").mkdir(parents=True)
        (self.github / "SKILL.md").touch()
        for script in ("github_delivery.py", "github_review.py"):
            (self.github / "scripts" / script).write_text("raise AssertionError('unexpected delivery')\n")
        github_config = self.home / ".yeying/skills/github/config.toml"
        github_config.parent.mkdir(parents=True)
        github_config.touch(mode=0o600)
        self.repo = self.home / "code/router-catalog"
        model = self.repo / CATALOG_CYCLE.MODEL_DIR
        model.mkdir(parents=True)
        (model / "provider_migration_snapshot.json").write_text('[{"Provider":"openai"}]')
        (model / "provider_migration_snapshot.go").write_text("//go:embed provider_migration_snapshot.json\n")
        (model / "migration_runner.go").write_text("package model\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/README.md").write_text("# Docs\n")
        for args in (["init", "--quiet", "--initial-branch=main"], ["add", "."], ["commit", "--quiet", "-m", "base"],
                     ["remote", "add", "origin", "https://github.com/example/router.git"],
                     ["remote", "add", "upstream", "https://github.com/yeying-community/router.git"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True)
        self.base = CATALOG_CYCLE.git(self.repo, "rev-parse", "HEAD")
        self.state = self.home / ".local/state/yeying/router-catalog"
        self.config = self.home / ".config/yeying/router/catalog.json"
        self.config.parent.mkdir(parents=True)
        fake = self.home / "fake-codex"
        fake.write_text("""#!/usr/bin/env python3
import sys, json, os
from pathlib import Path
if sys.argv[1:] == ["mcp", "list", "--json"]:
    print(json.dumps([{"name":"search", "enabled":True}]))
    sys.exit()
assert sys.argv[1:4] == ["--ask-for-approval", "never", "exec"]
assert sys.argv[sys.argv.index("--sandbox")+1] == "read-only" and "--add-dir" not in sys.argv
assert "YEYING_GITHUB_CONFIG" not in os.environ
assert Path.cwd() != Path.home() / "code/router-catalog"
assert "openai" in sys.argv[-1]
schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema")+1]).read_text())
data = json.loads(os.environ["ANSWER"])
assert set(data) == set(schema["required"])
if os.environ.get("SIMULATE_FAILURE"):
    Path("untracked.json").write_text("candidate")
    sys.exit(1)
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(json.dumps(data))
""")
        fake.chmod(0o700)
        config = json.loads((self.installed / "assets/catalog.json.example").read_text())
        config.update(codex_command=str(fake), search_mcp_server="search")
        self.config.write_text(json.dumps(config))
        self.config.chmod(0o600)
        response = result()
        response["sources"] = [{"provider_id": "openai", "url": "https://provider.example/models",
                                "checked_at": "2026-12-27T01:00:00Z", "claim": "catalog"}]
        self.env["ANSWER"] = json.dumps(response)

    def invoke(self, *args, expected=0):
        proc = subprocess.run(args, cwd=self.home, capture_output=True, env=self.env, text=True, timeout=30)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc.stdout

    def test_installed_commands_work_from_an_unrelated_directory(self):
        self.assertEqual(json.loads(self.invoke(sys.executable, self.controller, "doctor"))["status"], "ready")
        self.assertIn("cycle=no_change", self.invoke("bash", self.wrapper, "--dry-run"))
        latest = json.loads(self.invoke(sys.executable, self.controller, "status"))
        self.assertTrue(latest["dry_run"])
        run_dir = self.state / "runs" / latest["run_id"]
        self.assertEqual((run_dir / "receipt.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(CATALOG_CYCLE.git(self.repo, "status", "--porcelain"), "")

    def test_explicit_path_and_model_failure_preserve_checkout(self):
        alt = self.config.rename(self.home / "other file.json")
        self.env["SIMULATE_FAILURE"] = "1"
        self.assertIn("cycle=failed", self.invoke("bash", self.wrapper, alt, "--dry-run", expected=1))
        self.assertEqual(CATALOG_CYCLE.git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertFalse((self.repo / "untracked.json").exists())
        self.assertFalse(list(self.state.rglob(".git")))

    def test_scheduler_and_manual_runs_share_the_lock(self):
        self.state.mkdir(mode=0o700, parents=True)
        with (self.state / "catalog-cycle.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("already_running", self.invoke("bash", self.wrapper))
            self.assertFalse((self.state / "latest.json").exists())

    def test_dirty_source_is_never_cleaned(self):
        other = self.repo / "other"
        other.write_text("operator work")
        self.invoke("bash", self.wrapper, "--dry-run", expected=1)
        self.assertEqual(other.read_text(), "operator work")
        self.assertIn("clean", json.loads((self.state / "latest.json").read_text())["error"])

    def candidate(self):
        work = self.home / "work"
        CATALOG_CYCLE.prepare_checkout(self.repo, work, dry_run=True)
        CATALOG_CYCLE.git(work, "update-ref", "refs/remotes/upstream/main", self.base)
        model = work / CATALOG_CYCLE.MODEL_DIR
        name = "provider_catalog_refresh_20261227.json"
        (model / name).write_text('[{"Provider":"openai"}]\n')
        (model / "provider_migration_snapshot.go").write_text(
            "//go:embed provider_migration_snapshot.json\n//go:embed " + name + "\n")
        (model / "migration_runner.go").write_text("202612271000_refresh_test_catalog\n")
        (model / "provider_catalog_refresh_20261227_test.go").write_text("package model\n")
        record = work / CATALOG_CYCLE.RECORDS / "2026-12-27.md"
        record.parent.mkdir(parents=True)
        record.write_text("test record\n")
        (work / "docs/README.md").write_text("new entry\n")
        return work

    def test_prepared_change_allows_only_catalog_files(self):
        work = self.candidate()
        version = "202612271000_refresh_test_catalog"
        self.assertTrue(CATALOG_CYCLE.stage_catalog(work, self.base, version))
        (work / "channel.go").write_text("out of scope")
        with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "only catalog"):
            CATALOG_CYCLE.stage_catalog(work, self.base, version)

    def test_failed_verification_stops_before_commit_or_delivery(self):
        work = self.candidate()
        receipt = {"start_sha": self.base, "result": {"migration_version": "202612271000_refresh_test_catalog",
                   "tests": []}, "diagnostics": {"origin": "example/router", "upstream": "yeying-community/router"}}
        with mock.patch.object(CATALOG_CYCLE, "check_models", side_effect=CATALOG_CYCLE.CycleError("tests failed")):
            with self.assertRaisesRegex(CATALOG_CYCLE.CycleError, "tests failed"):
                CATALOG_CYCLE.publish({"router_repo": str(work)}, self.home, receipt)
        self.assertEqual(CATALOG_CYCLE.git(work, "rev-parse", "HEAD"), self.base)
        self.assertNotIn("delivery_attempted", receipt)

    def test_controller_commits_and_checks_published_head_in_disposable_clone(self):
        work = self.candidate()
        version = "202612271000_refresh_test_catalog"
        url = "https://github.com/yeying-community/router/pull/42"
        origin, base = CATALOG_CYCLE.repository_route(work)
        receipt = {"start_sha": self.base, "result": {"migration_version": version, "tests": []},
                   "diagnostics": {"origin": origin, "upstream": base}}
        config = {"router_repo": str(work), "codex_home": str(self.codex),
                  "github_config": str(self.home / ".yeying/skills/github/config.toml"),
                  "current_run_dir": str(self.home)}
        events = []
        real_run = CATALOG_CYCLE.run_capture

        def fake_external(command, **kwargs):
            if command[0] == "git":
                if "fetch" in command:
                    return ""
                return real_run(command, **kwargs)
            head = CATALOG_CYCLE.git(work, "rev-parse", "HEAD")
            self.assertNotEqual(head, self.base)
            if command[1].endswith("github_delivery.py"):
                if "--dry-run" in command:
                    events.append("preview")
                    return ""
                events.append("publish")
                CATALOG_CYCLE.git(work, "update-ref", "refs/remotes/origin/main", head)
                return "created PR: " + url
            events.append(command[2])
            report = {"evidence_status": "current", "preflight_status": "evidence_ready", "head": {"sha": head},
                      "origin_comparison": {"remote_sha": self.base}, "pr_status": "open",
                      "pr": {"url": url, "number": 42, "head": {"sha": head, "repository": origin, "ref": "main"},
                             "base": {"repository": base, "ref": "main"}}}
            Path(command[command.index("--output") + 1]).write_text(json.dumps(report))
            return ""

        with mock.patch.dict(os.environ, self.env), mock.patch.object(CATALOG_CYCLE, "run_capture", fake_external), \
                mock.patch.object(CATALOG_CYCLE, "check_models", side_effect=lambda *args: events.append("verify")):
            CATALOG_CYCLE.publish(config, self.home, receipt)
        self.assertEqual(events, ["verify", "preflight", "preview", "publish", "pr-status"])
        self.assertEqual(receipt["published_pr"]["url"], url)
        self.assertEqual(receipt["result"]["outcome"], "pr_ready")
        self.assertEqual(CATALOG_CYCLE.git(self.repo, "rev-parse", "HEAD"), self.base)


if __name__ == "__main__":
    unittest.main()
