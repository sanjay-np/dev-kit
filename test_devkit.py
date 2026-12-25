import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import devkit


CLI = Path(__file__).with_name("devkit.py").resolve()
TASK = "T-" + "a" * 16
HYPOTHESES = ("H-" + "1" * 16, "H-" + "2" * 16)


class DevKitCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name).resolve()
        self.kit = self.project / "docs" / "dev-kit"
        self.env = os.environ.copy()
        self.env.pop("DEV_KIT_DIR", None)

    def cli(self, *args, code=0, cwd=None):
        result = subprocess.run([sys.executable, str(CLI), *args], cwd=cwd or self.project,
                                env=self.env, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd or self.project,
                       env=self.env, check=True, capture_output=True, text=True)

    def add_task(self, title, *options, cwd=None):
        return self.cli("task", "add", title, *options, cwd=cwd).stdout.splitlines()[-1]

    def interrupt_write(self, args, operation, match):
        with patch.object(devkit, "ROOT", self.kit), patch.object(devkit, "PROJECT", self.project), \
                patch.object(sys, "argv", [str(CLI), *args]), patch.object(devkit, operation, side_effect=match), \
                redirect_stdout(StringIO()), self.assertRaisesRegex(OSError, "interrupted"):
            devkit.main()

    def snapshot(self):
        return {p.relative_to(self.kit): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.kit.rglob("*") if p.is_file()}

    def test_missing_kit_reads_use_the_resolved_path_without_creating_it(self):
        self.env["DEV_KIT_DIR"] = "project-notes/dev-kit"
        target = self.project / self.env["DEV_KIT_DIR"]
        for args in [("load", "--brief"), ("task", "list", "--read-only"),
                     ("task", "show", TASK, "--read-only")]:
            with self.subTest(args=args):
                result = self.cli(*args, code=1)
                self.assertIn(f"No dev-kit at {target}", result.stderr)
                self.assertFalse(target.parent.exists())
        self.cli("init")
        self.assertTrue((target / "TASKS.md").is_file())

    @unittest.skipUnless(shutil.which("git"), "Git is required for ignore checks")
    def test_init_warns_when_git_ignores_the_kit(self):
        self.assertEqual(self.cli("init").stderr, "")
        self.git("init", "--quiet")
        self.assertEqual(self.cli("init").stderr, "")
        ignore = self.project / ".gitignore"
        ignore.write_text("docs\n", encoding="utf-8")
        self.assertIn("Git ignores this kit (.gitignore:1:docs)", self.cli("init").stderr)
        readme = CLI.with_name("README.md").read_text(encoding="utf-8")
        exception = re.search(r"```gitignore\n(.*?)```", readme, re.S)[1]
        ignore.write_text("docs\n" + exception, encoding="utf-8")
        self.assertEqual(self.cli("init").stderr, "")
        (self.project / "docs" / "private.md").write_text("", encoding="utf-8")
        self.git("check-ignore", "docs/private.md")  # fails unless it is still ignored

    def test_brief_resume_and_task_history(self):
        self.cli("init")
        task = self.cli("task", "add", "Review upload logs").stdout.splitlines()[-1]
        self.cli("task", "start", task)
        self.cli("log", "Reviewed archived upload logs", "--task", task)
        self.cli("handoff", "--changed", "Documented the upload contract",
                 "--in-progress", "Upload tests", "--blockers", "Staging access",
                 "--next", "Open the upload tests")
        self.cli("decision", "new", "Store exports in object storage", "--status", "proposed")
        before = self.snapshot()

        brief = self.cli("load", "--brief").stdout
        self.assertLess(brief.index("Next step: Open the upload tests"), brief.index("Blockers: Staging access"))
        self.assertIn(f"[~] {task} Review upload logs", brief)
        self.assertIn("Reviewed archived upload logs", brief)
        self.assertIn("Knowledge topics", brief)
        self.assertIn("architecture", brief)
        self.assertIn("0001-store-exports-in-object-storage.md  [proposed]", brief)
        detail = self.cli("task", "show", task, "--read-only").stdout
        self.assertIn("Reviewed archived upload logs", detail)
        self.assertEqual(self.snapshot(), before)

    def test_brief_caps_each_list_and_marks_truncated_excerpts(self):
        self.cli("init")
        tasks = [f"- [ ] T-{n:016x} task-{n:02d}" for n in range(1, 13)]
        tasks[0] += " " + "x" * 300 + "end-of-long-line"
        (self.kit / "TASKS.md").write_text("# Tasks\n\n## Open\n\n" + "\n".join(tasks) + "\n\n## Done\n", encoding="utf-8")
        (self.kit / "sessions" / "2026-01-01.md").write_text(
            "\n".join(f"log-{n:02d}" for n in range(1, 13)) + "\n", encoding="utf-8")
        for n in range(1, 13):
            (self.kit / "knowledge" / f"a-topic-{n:02d}.md").write_text("# Topic\n", encoding="utf-8")
            (self.kit / "decisions" / f"{n:04d}-decision.md").write_text("# Decision\n\nStatus: accepted\n", encoding="utf-8")

        output = self.cli("load", "--brief", "--tail", "50").stdout
        self.assertEqual(output.count("(preview truncated)"), 4)
        self.assertIn(f"- [ ] T-{10:016x} task-10", output)
        self.assertNotIn("task-11", output)
        self.assertIn("…", output)
        self.assertNotIn("end-of-long-line", output)
        self.assertIn("log-03", output)
        self.assertNotIn("log-02", output)
        self.assertIn("a-topic-10", output)
        self.assertNotIn("a-topic-11", output)
        self.assertIn("0003-decision.md", output)
        self.assertNotIn("0002-decision.md", output)
        self.assertIn("task list --read-only", output)
        self.assertIn("sessions/2026-01-01.md", output)

    def test_shared_task_id_stays_visible_and_cannot_misattribute_writes(self):
        self.cli("init")
        task = TASK
        path = self.kit / "TASKS.md"
        path.write_text(f"# Tasks\n\n## Open\n\n- [ ] {task} Original task · added 2026-01-01\n"
                        f"- [ ] {task} Merged task · added 2026-01-01\n\n## Done\n", encoding="utf-8")
        before = self.snapshot()

        brief = self.cli("load", "--brief")
        self.assertIn("Ambiguous task IDs", brief.stderr)
        self.assertIn(f"{task} Original task", brief.stdout)
        self.assertIn(f"{task} Merged task", brief.stdout)
        listing = self.cli("task", "list", "--read-only")
        self.assertIn("Ambiguous task IDs", listing.stderr)
        ambiguous = self.cli("task", "show", task, "--read-only", code=1)
        self.assertIn(f"task {task} is ambiguous", ambiguous.stderr)
        self.assertEqual(ambiguous.stdout, "")
        self.cli("task", "start", task, "--read-only", code=2)
        self.assertIn("is ambiguous", self.cli("task", "start", task, code=1).stderr)
        self.assertIn("is ambiguous", self.cli("log", "Some evidence", "--task", task, code=1).stderr)
        full = self.cli("load")
        self.assertIn("Ambiguous task IDs", full.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_bare_task_reads_still_apply_merge_repairs(self):
        self.cli("init")
        task = self.add_task("Original task")
        path = self.kit / "TASKS.md"
        original = next(line for line in path.read_text(encoding="utf-8").splitlines() if task in line)
        started = original.replace("[ ]", "[~]", 1) + " · started 2026-01-01"
        path.write_text(path.read_text(encoding="utf-8").replace("## Done", f"{started}\n\n## Done"), encoding="utf-8")
        result = self.cli("task", "show", task)
        self.assertIn("healed TASKS.md", result.stdout)
        self.assertIn(f"[~] {task} Original task", result.stdout)
        self.assertNotIn(f"[ ] {task}", path.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("git"), "Git is required for branch mismatch checks")
    def test_branch_mismatch_is_reported_in_both_load_modes(self):
        self.git("init", "--quiet")
        self.git("symbolic-ref", "HEAD", "refs/heads/handoff-source")
        self.git("-c", "user.name=DevKit Tests", "-c", "user.email=devkit@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "--quiet", "-m", "Start")
        self.cli("init")
        self.cli("handoff", "--changed", "Added tests", "--next", "Check the upload route")
        self.git("checkout", "--quiet", "-b", "current-branch")
        for options in [(), ("--brief",)]:
            with self.subTest(options=options):
                output = self.cli("load", *options).stdout
                self.assertIn("STATUS.md was written on branch handoff-source, but you are on current-branch", output)
                self.assertRegex(output, r"Last handoff: \d{4}-\d{2}-\d{2} \d{2}:\d{2}")
                self.assertRegex(output, r"Git: branch handoff-source @ [0-9a-f]+")

    @unittest.skipUnless(shutil.which("git"), "Git is required for nested project checks")
    def test_nested_git_repository_resolves_its_own_kit(self):
        child = self.project / "nested"
        child.mkdir()
        self.git("init", "--quiet")
        self.git("init", "--quiet", cwd=child)
        self.cli("init")
        child_kit = child / "docs" / "dev-kit"
        self.assertEqual(Path(self.cli("where", cwd=child).stdout.strip()), child_kit)
        self.cli("load", "--brief", cwd=child, code=1)
        self.cli("init", cwd=child)
        task = self.add_task("Child work", cwd=child)
        self.assertIn(task, (child_kit / "TASKS.md").read_text(encoding="utf-8"))
        self.assertNotIn(task, (self.kit / "TASKS.md").read_text(encoding="utf-8"))
        self.env["DEV_KIT_DIR"] = str(self.kit)
        self.assertEqual(Path(self.cli("where", cwd=child).stdout.strip()), self.kit)

    def test_independent_kits_keep_task_hypothesis_and_parent_links_after_merge(self):
        self.cli("init")
        with tempfile.TemporaryDirectory() as other:
            secondary = Path(other)
            self.cli("init", cwd=secondary)
            first = self.add_task("Review exports")
            second = self.add_task("Review imports", cwd=secondary)
            follow_up = self.add_task("Check import fixture", "--parent", second, cwd=secondary)
            for task in [first, second, follow_up]:
                self.assertRegex(task, r"^T-[0-9a-f]{16}$")
            self.assertEqual(len({first, second, follow_up}), 3)
            one = self.cli("log", "Export hypothesis", "--kind", "hypothesis", "--task", first).stdout
            two = self.cli("log", "Import hypothesis", "--kind", "hypothesis", "--task", second, cwd=secondary).stdout
            first_hyp = re.search(r"H-[0-9a-f]{16}", one).group()
            second_hyp = re.search(r"H-[0-9a-f]{16}", two).group()
            self.assertNotEqual(first_hyp, second_hyp)
            self.cli("log", "Import hypothesis disproved", "--kind", "refuted", "--resolves", second_hyp, cwd=secondary)
            other_kit = secondary / "docs" / "dev-kit"
            merged = (other_kit / "TASKS.md").read_text(encoding="utf-8").split("## Open\n\n", 1)[1].split("## Done", 1)[0]
            tasks = self.kit / "TASKS.md"
            tasks.write_text(tasks.read_text(encoding="utf-8").replace("## Done", merged + "## Done"), encoding="utf-8")
            for log in (other_kit / "sessions").glob("*.md"):
                target = self.kit / "sessions" / log.name
                target.write_text((target.read_text(encoding="utf-8") if target.exists() else "") + log.read_text(encoding="utf-8"), encoding="utf-8")

        info = self.cli("task", "show", second, "--read-only").stdout
        self.assertIn(follow_up, info)
        self.assertIn("Import hypothesis disproved", info)
        self.assertNotIn("Export hypothesis", info)
        opened = self.cli("load", "--brief", "--tail", "0").stdout
        self.assertIn(first_hyp, opened)
        self.assertNotIn(second_hyp, opened)

    def test_ambiguous_hypotheses_require_review(self):
        shared, other = HYPOTHESES
        self.cli("init")
        (self.kit / "sessions" / "2026-01-01.md").write_text(
            f"# Session log\n\n- 10:00 [HYPOTHESIS {shared}] Exports are off\n"
            f"- 10:01 [HYPOTHESIS {shared}] Imports are off\n- 10:02 [REFUTED {shared}] Exports ran\n"
            f"- 10:03 [HYPOTHESIS {other}] Queue is saturated\n", encoding="utf-8")
        brief = self.cli("load", "--brief", "--tail", "0")
        self.assertIn(f"Ambiguous hypothesis IDs in sessions/ (1): {shared}", brief.stderr)
        self.assertIn("Queue is saturated", brief.stdout)
        ambiguous = self.cli("log", "Queue checked", "--kind", "confirmed", "--resolves", shared, code=1)
        self.assertIn(f"hypothesis {shared} is ambiguous", ambiguous.stderr)
        self.cli("log", "Queue checked", "--kind", "confirmed", "--resolves", other)
        self.assertNotIn("Queue is saturated", self.cli("load", "--brief", "--tail", "0").stdout)

    def test_focused_handoff_shows_old_open_hypotheses_blockers_and_evidence(self):
        self.cli("init")
        task = self.add_task("Review uploads")
        other = self.add_task("Review exports")
        (self.kit / "sessions" / "2026-01-01.md").write_text(
            f"# Session log\n\n- 10:00 [HYPOTHESIS {HYPOTHESES[0]}] ({task}) Queue is saturated\n"
            f"- 10:01 [BLOCKER] ({task}) Waiting for staging logs\n"
            f"- 10:02 [FINDING] ({task}) Upload test passed in staging\n"
            f"- 10:03 [HYPOTHESIS {HYPOTHESES[1]}] ({other}) Unrelated hypothesis\n", encoding="utf-8")
        self.cli("handoff", "--task", task, "--changed", "Checked upload route", "--next", "Inspect the staging queue")
        before = self.snapshot()
        auto = self.cli("load", "--brief", "--tail", "0").stdout
        self.assertIn(f"Task: {task}", auto)
        self.assertIn("Next step: Inspect the staging queue", auto)
        explicit = self.cli("load", "--brief", "--tail", "0", "--task", task).stdout
        self.assertIn("Last verified result: 2026-01-01 Upload test passed in staging", explicit)
        self.assertIn("Waiting for staging logs", explicit)
        self.assertIn("Queue is saturated", explicit)
        self.assertNotIn("Unrelated hypothesis", explicit)
        focused_elsewhere = self.cli("load", "--brief", "--task", other).stdout
        self.assertNotIn("Inspect the staging queue", focused_elsewhere)
        self.assertIn("Unrelated hypothesis", focused_elsewhere)
        self.assertEqual(self.snapshot(), before)

    def test_completion_recovers_before_or_after_the_log_write(self):
        self.cli("init")
        for phase in ("task file", "session log", "journal removal"):
            with self.subTest(phase=phase):
                tid = self.add_task(f"Review the {phase} recovery")
                args = ("task", "done", tid, "--evidence", "12 checks passed")
                pending = self.kit / devkit.PENDING_CHANGE

                def fail_save(path, text):
                    if (phase == "task file" and path.name == "TASKS.md"
                            or phase == "session log" and path.parent.name == "sessions"):
                        raise OSError("interrupted write")
                    original_save(path, text)

                original_save = devkit.save
                original_unlink = Path.unlink

                def fail_unlink(path, *a, **kw):
                    if path == pending:
                        raise OSError("interrupted journal removal")
                    return original_unlink(path, *a, **kw)

                if phase == "journal removal":
                    with patch.object(Path, "unlink", fail_unlink):
                        self.interrupt_write(args, "save", original_save)
                else:
                    self.interrupt_write(args, "save", fail_save)
                self.assertTrue(pending.exists())
                before = self.snapshot()
                self.assertIn("A write was interrupted", self.cli("load", "--brief").stderr)
                self.assertEqual(self.snapshot(), before)
                self.assertIn("12 checks passed", self.cli(*args).stdout)
                self.assertIn("12 checks passed", self.cli(*args).stdout)
                self.assertFalse(pending.exists())
                events = "".join(p.read_text(encoding="utf-8") for p in (self.kit / "sessions").glob("*.md"))
                self.assertEqual(events.count(f"task done {tid};"), 1)

    def test_pending_change_will_not_overwrite_an_external_edit(self):
        self.cli("init")
        tid = self.add_task("Review uploads")
        self.interrupt_write(("task", "done", tid, "--evidence", "Checked uploads"), "finish_change",
                             OSError("interrupted before task write"))
        task_file = self.kit / "TASKS.md"
        task_file.write_text(task_file.read_text(encoding="utf-8") + "\nAn external edit\n", encoding="utf-8")
        before = self.snapshot()
        error = self.cli("load", code=1)
        self.assertIn("file changed after the write started", error.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_add_request_id_replays_without_duplicating_the_task(self):
        self.cli("init")
        args = ("--request-id", "approval-work-item-1")
        added = self.add_task("Review uploads", *args)
        self.assertEqual(added, self.add_task("Review uploads", *args))
        self.cli("task", "add", "Different task with the same token", *args, code=1)
        self.assertEqual(self.cli("task", "list", "--read-only").stdout.count(added), 1)

    def test_handoff_recovers_and_replays_without_replacing_a_newer_handoff(self):
        self.cli("init")
        task = self.add_task("Review uploads")
        args = ("handoff", "--request-id", "upload-handoff", "--task", task,
                "--changed", "Tested uploads", "--next", "Review logs")
        original_save = devkit.save

        def fail_session_write(path, text):
            if path.parent.name == "sessions":
                raise OSError("interrupted before session log update")
            original_save(path, text)

        self.interrupt_write(args, "save", fail_session_write)
        self.assertIn("Recovered an interrupted write to STATUS.md", self.cli("load").stderr)
        self.cli("handoff", "--task", task, "--changed", "Reviewed logs", "--next", "Watch staging")
        before = self.snapshot()
        self.assertIn("already recorded", self.cli(*args).stdout)
        self.assertIn("Next step: Watch staging", self.cli("load", "--brief").stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("already used", self.cli(*args, "--next", "Changed next step", code=1).stderr)
        events = "".join(p.read_text(encoding="utf-8") for p in (self.kit / "sessions").glob("*.md"))
        self.assertEqual(events.count("Tested uploads"), 1)

    def test_recap_and_retries_support_tasks_with_and_without_dates(self):
        self.cli("init")
        path = self.kit / "TASKS.md"
        path.write_text(f"# Tasks\n\n## Open\n\n- [ ] {TASK} A hand-written task\n\n## Done\n", encoding="utf-8")
        modern = self.add_task("Spare import step")
        self.cli("task", "move", modern, "--top")
        self.cli("task", "move", modern, "--top")
        self.assertIn(modern, self.cli("task", "list", "--read-only").stdout.splitlines()[0])
        for _ in range(2):
            self.cli("task", "done", TASK, "--evidence", "Verified the task")
            self.cli("task", "drop", modern, "--evidence", "Covered elsewhere")
        recap = self.cli("recap", "--since", "2026-01-01").stdout
        self.assertIn(f"**A hand-written task** ({TASK},", recap)
        self.assertIn(f"Spare import step ({modern},", recap)
        self.assertNotIn("Spare import step · added", recap)
        events = "".join(p.read_text(encoding="utf-8") for p in (self.kit / "sessions").glob("*.md"))
        self.assertEqual(events.count(f"task moved {modern} to top"), 1)
        self.assertEqual(events.count(f"task dropped {modern};"), 1)

    def test_secret_guard_separates_values_from_references(self):
        refused = ["password: hunter2abc", "DB_PASSWORD=hunter2abc", "dbPassword: hunter2abc",
                   "DJANGO_SECRET_KEY=x9$k2mfq81", "password: p4ss.word99", "password: p4$$word99",
                   "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                   '{"password": "hunter2abc"}', "`API_TOKEN`: `hunter2abc`", "**Password:** hunter2abc.",
                   "password: Summer!", "password: p4`ss9"]
        allowed = ["DB_PASSWORD is set in the deploy environment", "DB_PASSWORD: required.", "password: bcrypt-hashed",
                   "password=settings.DB_PASSWORD", "client_secret: config.oauth2.secret", "token = process.env.API_TOKEN",
                   'API_KEY=os.environ["API_KEY"]', "API_KEY=${API_KEY}", "API_KEY=$API_KEY", "token: <your-token-1>",
                   "secret: vault/prod/db1", "DB_PASSWORD: /run/secrets/db_password", "secret: op://prod/db1/password",
                   "secret: arn:aws:secretsmanager:us-east-1:123456789012:secret:Prod1", "private_key: AuthKey_1.p8",
                   "token: `config/auth.py:12`", "token_count: 200000"]
        for text in refused:
            with self.subTest(refused=text):
                self.assertIsNotNone(devkit.secret_reason(text))
        for text in allowed:
            with self.subTest(allowed=text):
                self.assertIsNone(devkit.secret_reason(text))

    def test_secrets_are_refused_in_supersede_reasons_and_note_sections(self):
        self.cli("init")
        self.cli("decision", "new", "Use basic auth")
        self.cli("decision", "new", "Use SSO")
        before = self.snapshot()
        for args in [("decision", "supersede", "1", "2", "--reason", "Leaked DB_PASSWORD=hunter2abc"),
                     ("note", "setup", "Run the tests", "--section", "DB_PASSWORD=hunter2abc")]:
            with self.subTest(args=args):
                self.assertIn("refused", self.cli(*args, code=1).stderr)
        self.assertEqual(self.snapshot(), before)

    def test_check_resolves_dot_directories_and_relative_prefixes(self):
        self.cli("init")
        for name in (".github/workflows/deploy.yml", "src/app.py"):
            path = self.project / name
            path.parent.mkdir(parents=True)
            path.write_text("", encoding="utf-8")
        self.cli("note", "production", "Deploys run from release branches", "--source", ".github/workflows/deploy.yml")
        self.cli("note", "architecture", "The entry point is ./src/app.py")
        self.assertIn("no stale references found", self.cli("check").stdout)
        self.cli("note", "production", "Rollbacks use .github/workflows/rollback.yml")
        output = self.cli("check").stdout
        self.assertIn("missing path .github/workflows/rollback.yml", output)
        self.assertIn("1 possibly stale line(s)", output)

    @unittest.skipUnless(shutil.which("git"), "Git is required for merge checks")
    def test_decisions_sharing_a_number_after_a_merge_need_file_names(self):
        def commit(message):
            self.git("add", "-A")
            self.git(*identity, "commit", "--quiet", "-m", message)

        identity = ("-c", "user.name=DevKit Tests", "-c", "user.email=devkit@example.invalid",
                    "-c", "commit.gpgsign=false")
        self.git("init", "--quiet")
        self.git("symbolic-ref", "HEAD", "refs/heads/base")
        self.cli("init")
        commit("Start")
        for branch, title in [("one", "Use Postgres"), ("two", "Use Redis")]:
            self.git("checkout", "--quiet", "-b", branch, "base")
            self.cli("decision", "new", title)
            commit(title)
        self.git(*identity, "merge", "--quiet", "-m", "Merge", "one")
        self.cli("decision", "new", "Use SQLite")

        for options in [(), ("--brief",)]:
            with self.subTest(options=options):
                self.assertIn("Decision numbers used more than once (1): 0001", self.cli("load", *options).stderr)
        before = self.snapshot()
        error = self.cli("decision", "supersede", "1", "2", code=1).stderr
        self.assertIn("decision 1 is ambiguous: 0001-use-postgres.md, 0001-use-redis.md", error)
        self.assertIn("no decision 9", self.cli("decision", "supersede", "9", "2", code=1).stderr)
        self.assertEqual(self.snapshot(), before)

        self.cli("decision", "supersede", "0001-use-postgres.md", "2")
        decisions = self.kit / "decisions"
        self.assertIn("Status: superseded by 0002-use-sqlite.md", (decisions / "0001-use-postgres.md").read_text(encoding="utf-8"))
        self.assertIn("Status: accepted", (decisions / "0001-use-redis.md").read_text(encoding="utf-8"))
        self.assertIn("Supersedes: 0001-use-postgres.md", (decisions / "0002-use-sqlite.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("git"), "Git is required for merge checks")
    def test_conflicted_status_shows_each_handoff_from_the_session_log(self):
        identity = ("-c", "user.name=DevKit Tests", "-c", "user.email=devkit@example.invalid",
                    "-c", "commit.gpgsign=false")

        def handoff(name, blockers):
            self.cli("handoff", "--changed", f"Work on {name}", "--blockers", blockers, "--next", f"Continue {name}")
            self.git("add", "-A")
            self.git(*identity, "commit", "--quiet", "-m", name)

        self.git("init", "--quiet")
        self.git("symbolic-ref", "HEAD", "refs/heads/base")
        self.cli("init")
        handoff("base", "Shared blocker")
        self.git("checkout", "--quiet", "-b", "one")
        handoff("one", "Shared blocker")
        self.git("checkout", "--quiet", "-b", "two", "base")
        handoff("two", "Only two is blocked")
        self.git("checkout", "--quiet", "one")

        for style in ("merge", "diff3"):
            with self.assertRaises(subprocess.CalledProcessError):
                self.git(*identity, "-c", f"merge.conflictStyle={style}", "merge", "two")
            status = (self.kit / "STATUS.md").read_text(encoding="utf-8")
            self.assertIn("<<<<<<<", status)
            for options in [("--tail", "0"), ("--brief", "--tail", "0")]:
                with self.subTest(style=style, options=options):
                    output = self.cli("load", *options).stdout
                    self.assertIn("STATUS.md has unresolved merge conflicts", output)
                    self.assertNotIn("<<<<<<<", output)
                    self.assertNotIn("Continue base", output)
                    ours, theirs = output.split("=== Handoff from HEAD", 1)[1].split("=== Handoff from two", 1)
                    theirs = theirs.split("===", 1)[0]
                    for text, name, blocker in [(ours, "one", "Shared blocker"), (theirs, "two", "Only two is blocked")]:
                        self.assertIn(f"Git: branch {name} @", text)
                        self.assertIn(f"Next step: Continue {name}", text)
                        self.assertIn(f"Blockers: {blocker}", text)
                        self.assertIn(f"Changed this session: Work on {name}", text)
            if style == "merge":
                self.git("merge", "--abort")

        self.cli("handoff", "--changed", "Merged two", "--next", "Continue both")
        resolved = self.cli("load", "--brief").stdout
        self.assertNotIn("unresolved merge conflicts", resolved)
        self.assertIn("Next step: Continue both", resolved)

    def test_files_and_output_are_utf8_whatever_the_locale(self):
        self.env.update(LC_ALL="en_US.ISO8859-1", PYTHONUTF8="0")
        self.env.pop("PYTHONIOENCODING", None)
        self.cli("init")
        (self.kit / "knowledge" / "setup.md").write_bytes("# Setup\n\n- Café — run `make test`\n".encode("utf-8"))
        task = self.add_task("Review uploads")
        self.cli("handoff", "--task", task, "--changed", "Reviewed uploads", "--next", "Watch staging")
        for options in [(), ("--brief",)]:
            self.cli("load", *options)
        shown = subprocess.run([sys.executable, str(CLI), "show", "setup"], cwd=self.project, env=self.env,
                               check=True, capture_output=True).stdout
        self.assertIn("Café — run", shown.decode("utf-8"))
        self.assertIn(f"{task} Review uploads · added", (self.kit / "TASKS.md").read_text(encoding="utf-8"))
        self.assertIn("(ephemeral —", (self.kit / "STATUS.md").read_text(encoding="utf-8"))

        (self.kit / "knowledge" / "setup.md").write_bytes("- Café".encode("latin-1"))
        self.assertIn("setup.md is not valid UTF-8", self.cli("show", "setup", code=1).stderr)

    def test_undecodable_arguments_are_refused_before_the_write_starts(self):
        self.cli("init")
        before = self.snapshot()
        with patch.object(devkit, "ROOT", self.kit), patch.object(sys, "argv", [str(CLI), "task", "add", "Bad \udcff"]), \
                redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
            devkit.main()
        self.assertIn("must be valid UTF-8", error.getvalue())
        self.assertEqual(self.snapshot(), before)

    def test_one_decision_can_supersede_several(self):
        self.cli("init")
        for title in ("Use Postgres", "Use Redis", "Use SQLite"):
            self.cli("decision", "new", title)
        for old in ("1", "2", "2"):
            self.cli("decision", "supersede", old, "3")
        text = (self.kit / "decisions" / "0003-use-sqlite.md").read_text(encoding="utf-8")
        self.assertIn("Status: accepted\nSupersedes: 0001-use-postgres.md, 0002-use-redis.md\n\n## Context", text)
        self.assertEqual(text.count("Supersedes:"), 1)

    def test_zero_tail_omits_recent_log_and_negative_tail_is_rejected(self):
        self.cli("init")
        self.cli("log", "Log entry for tail test")
        for options in [(), ("--brief",)]:
            with self.subTest(options=options):
                self.assertNotIn("Log entry for tail test", self.cli("load", *options, "--tail", "0").stdout)
                self.assertIn("Log entry for tail test", self.cli("load", *options, "--tail", "1").stdout)
                self.assertIn("--tail must be", self.cli("load", *options, "--tail", "-1", code=2).stderr)

    def test_search_matches_all_words_and_lists_the_whole_phrase_first(self):
        self.cli("init")
        (self.kit / "knowledge" / "example.md").write_text("Test it, then make a build\nRun Make  test\nmake only\n",
                                                           encoding="utf-8")
        lines = self.cli("search", "make test").stdout.splitlines()
        self.assertEqual(lines, ["knowledge/example.md:2: Run Make  test",
                                 "knowledge/example.md:1: Test it, then make a build"])
        self.assertEqual(len(self.cli("search", "test make").stdout.splitlines()), 2)
        limited = self.cli("search", "make test", "--limit", "1").stdout
        self.assertIn("example.md:2:", limited)
        self.assertNotIn("example.md:1:", limited)

    def test_duplicate_tasks_warn_and_duplicate_notes_are_not_added(self):
        self.cli("init")
        first = self.add_task("Review uploads")
        repeated = self.cli("task", "add", "review  uploads")
        self.assertIn(f"Already open with this title: {first}", repeated.stderr)
        second = repeated.stdout.splitlines()[-1]
        self.assertRegex(second, r"^T-[0-9a-f]{16}$")
        for task in (first, second):
            self.cli("task", "done", task, "--evidence", "Reviewed")
        self.assertEqual(self.cli("task", "add", "Review uploads").stderr, "")

        self.cli("note", "setup", "Run make test", "--section", "Test", "--source", "Makefile")
        before = self.snapshot()
        self.assertIn("nothing added: Run make test _(", self.cli("note", "setup", "run make  test").stdout)
        self.assertEqual(self.snapshot(), before)
        self.cli("note", "setup", "Run make test", "--replace", "run make test", "--source", "CI")
        self.cli("note", "setup", "Run make test twice")
        text = (self.kit / "knowledge" / "setup.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"- Run make test _\(\d{4}-\d{2}-\d{2}; CI\)_")
        self.assertEqual(text.count("- Run make test"), 2)

    def test_headings_in_handoff_text_do_not_cut_it_off(self):
        self.cli("init")
        args = ("handoff", "--request-id", "headings", "--changed", "Did X\n\n## Blockers\n\nSolved",
                "--next", "Plan\n\n## Changed this session\n\nStep two")
        self.cli(*args)
        brief = self.cli("load", "--brief", "--tail", "0").stdout
        self.assertIn("Next step: Plan ### Changed this session Step two", brief)
        self.assertIn("Blockers: none", brief)
        self.assertIn("Changed this session: Did X ### Blockers Solved", brief)
        self.assertIn("already recorded", self.cli(*args).stdout)

    def test_check_follows_links_relative_to_the_note(self):
        self.cli("init")
        self.cli("decision", "new", "Use SSO")
        self.cli("note", "security", "Logins follow the [SSO decision](../decisions/0001-use-sso.md)")
        self.assertIn("no stale references found", self.cli("check").stdout)
        self.cli("note", "security", "Tokens follow the [token decision](../decisions/0002-gone.md)")
        output = self.cli("check").stdout
        self.assertIn("missing path ../decisions/0002-gone.md", output)
        self.assertIn("1 possibly stale line(s)", output)

    def test_check_covers_folders_bare_files_and_make_targets(self):
        self.cli("init")
        (self.project / "src" / "lib").mkdir(parents=True)
        for name in ("src/lib/db.ts", "src/Dockerfile"):
            (self.project / name).write_text("", encoding="utf-8")
        makefile = self.project / "Makefile"
        makefile.write_text("OUT := build\n.PHONY: test lint\ntest lint: deps\n\techo a: b\ndeps:\n%.o: %.c\n",
                            encoding="utf-8")
        note = self.kit / "knowledge" / "setup.md"
        fine = ["Run make test, then `make lint`.", "Run make before pushing", "Running make main.o works",
                "We make sure it builds", "`make VAR=1 anything`", "`cd infra && make deploy`", "Built from src/Dockerfile.",
                "Queries live in src/lib/db", "See src/lib/ and ./src/lib/", "Branches start with feature/ or feature/a/b",
                "Supports light/dark and src/test splits", "Covers SRC/API/config", "Globs like src/gone/* are fine", "See https://x.dev/src/gone/"]
        note.write_text("\n".join(f"- {line}" for line in fine) + "\n", encoding="utf-8")
        self.assertIn("no stale references found", self.cli("check").stdout)

        stale = {"Built from src/gone/Dockerfile.": "missing path src/gone/Dockerfile", "See src/gone/": "missing path src/gone/",
                 "Uses src/Procfile": "missing path src/Procfile", "Run make deploy.": "no make target deploy",
                 "`npm ci && make bundle`": "no make target bundle"}
        for line, reason in stale.items():
            with self.subTest(line=line):
                note.write_text(f"- {line}\n", encoding="utf-8")
                self.assertIn(f"knowledge/setup.md:1: {reason}\n", self.cli("check").stdout)
        note.write_text("- Run make deploy\n", encoding="utf-8")
        makefile.write_text("include common.mk\ntest:\n", encoding="utf-8")
        self.assertIn("no stale references found", self.cli("check").stdout)

    def test_search_limit_reports_only_actual_omissions(self):
        self.cli("init")
        (self.kit / "knowledge" / "example.md").write_text("match first\nunrelated\nMATCH second\n", encoding="utf-8")
        (self.kit / "sessions" / "2026-01-01.md").write_text("match third\n", encoding="utf-8")
        limited = self.cli("search", "match", "--limit", "2").stdout
        self.assertIn("knowledge/example.md:1: match first", limited)
        self.assertIn("knowledge/example.md:3: MATCH second", limited)
        self.assertNotIn("match third", limited)
        self.assertIn("more matches exist", limited)
        exact = self.cli("search", "match", "--limit", "3").stdout
        self.assertNotIn("more matches exist", exact)
        self.assertEqual(exact, self.cli("search", "match").stdout)
        self.assertIn("(no matches)", self.cli("search", "no-such-term", "--limit", "1").stdout)
        for limit in ("0", "-1"):
            self.assertIn("--limit must be", self.cli("search", "match", "--limit", limit, code=2).stderr)


if __name__ == "__main__":
    unittest.main()
