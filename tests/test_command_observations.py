import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from scripts import dev_spec_flow as flow
from tests.test_dev_spec_flow import FlowTestCase, namespace


class CommandObservationTests(FlowTestCase):
    def test_tracked_edits_in_a_nested_project_change_the_observation(self):
        self.initialize_git()
        code = self.write("service/src/version.py", "VERSION = 1\n")
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=f@example.test",
                        "commit", "-qm", "nested service"], cwd=self.root, check=True)
        self.root = self.root / "service"
        change = self.create_change()
        initial = flow.command_input_state(self.root, change)
        code.write_text("VERSION = 2\n", encoding="utf-8")
        self.assertNotEqual(flow.command_input_state(self.root, change), initial)
        changed = flow.command_input_state(self.root, change)
        code.write_text("VERSION = 3\n", encoding="utf-8")
        self.assertNotEqual(flow.command_input_state(self.root, change), changed)
        self.assertTrue(flow.git_path_exists_at(self.root, initial["commit"], "src/version.py"))

    def initialize_git(self):
        self.write("source.txt", "working\n")
        self.write(".gitignore", "counter\n")
        for command in (
            ["init", "-q"], ["add", "."],
            ["-c", "user.name=Tests", "-c", "user.email=tests@example.invalid",
             "commit", "-qm", "initial"],
        ):
            subprocess.run(["git", *command], cwd=self.root, check=True, capture_output=True)

    def observe(self, *options, script="print('ok')"):
        args = flow.build_parser().parse_args([
            "observe", "--change", "add-export", *options, "--", sys.executable, "-c", script,
        ])
        return flow.run_observe(self.root, args)

    def test_acceptance_descriptions_entered_once_render_multiple_artifacts(self):
        flow.run_new(self.root, self.new_args(acceptance=["First result", "Second result"]))
        change = flow.find_change(self.root, "add-export")
        self.assertEqual(["First result", "Second result"], [ac["text"] for ac in change.metadata["acceptance"]])
        self.assertIn("- [ ] `AC-2` - Second result", change.proposal.read_text(encoding="utf-8"))
        self.assertEqual(["AC-1", "AC-2"], [ac["id"] for ac in flow.verification_state(change)[0]["acceptance"]])
        self.assertIn("AC-2", flow.task_rows(change.path / "tasks.md")[0]["implements"])
        change.metadata["acceptance"][1].update(text="Revised result", status="passed")
        rendered = flow.sync_proposal_prose(
            change.proposal.read_text(encoding="utf-8"), change.metadata["acceptance"], flow.now_iso(),
        )
        self.assertIn("- [x] `AC-2` - Revised result", rendered)
        self.assertNotIn("- [ ] `AC-2` - Second result", rendered)
        self.assertEqual("Legacy prose", flow.render_acceptance("Legacy prose", change.metadata["acceptance"]))

    def test_reuse_checks_committed_and_dirty_inputs_and_receipt_contents(self):
        self.initialize_git()
        flow.run_new(self.root, self.new_args(acceptance=["A", "B"]))
        check = "from pathlib import Path; p=Path('counter'); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
        first, code = self.observe("--acceptance", "AC-1", script=check)
        self.assertEqual(0, code)
        second, code = self.observe("--reuse", "--acceptance", "AC-2", "--aggregate", script=check)
        self.assertEqual(0, code)
        self.assertTrue(second["reused"])
        self.assertEqual(first["path"], second["path"])
        self.assertEqual("x", (self.root / "counter").read_text())
        change = flow.find_change(self.root, "add-export")
        manifest, errors = flow.verification_state(change)
        self.assertFalse(errors, errors)
        self.assertTrue(flow.revision_resolves(manifest["verified_against"], self.root, change))
        for path in ("source.txt", "new-test.py", "openspec/specs/export/spec.md"):
            prior = (self.root / path).read_bytes() if (self.root / path).exists() else None
            self.write(path, "modified input")
            self.assertIn("stale inputs", " ".join(flow.verification_state(change)[1]))
            self.assertFalse(flow.revision_resolves(manifest["verified_against"], self.root, change))
            if prior is None:
                (self.root / path).unlink()
            else:
                self.write(path, prior)
        capture = self.root / first["path"]
        capture.write_text("{}", encoding="utf-8")
        self.assertIn("Invalid command observation", " ".join(flow.verification_state(change)[1]))

    def test_failed_rerun_blocks_readiness_and_keeps_failed_observation(self):
        self.initialize_git()
        change = self.ready_change()
        script = "from pathlib import Path; raise SystemExit(int(Path('counter').read_text()))"
        self.write("counter", "0")
        self.observe("--acceptance", "AC-1", "--aggregate", script=script)
        self.write("counter", "7")
        failed, code = self.observe("--acceptance", "AC-1", "--aggregate", script=script)
        self.assertEqual(1, code)
        self.assertEqual(7, failed["exit_code"])
        self.assertIn("did not pass", " ".join(flow.validate_change(change, readiness=True)["errors"]))
        self.write("counter", "0")
        fixed, code = self.observe("--reuse", "--acceptance", "AC-1", "--aggregate", script=script)
        self.assertEqual(0, code)
        self.assertFalse(fixed["reused"])
        self.assertTrue((self.root / failed["path"]).is_file())
        self.assertTrue(flow.validate_change(change, readiness=True)["ok"])
        archived, _ = flow.run_close(self.root, namespace(identifier="add-export", dry_run=False))
        self.write("source.txt", "later implementation")
        repeated, _ = flow.run_close(self.root, namespace(identifier="add-export", dry_run=False))
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(archived["archive"], repeated["archive"])

    def test_only_configured_derived_indexes_can_change_without_staling_observation(self):
        self.initialize_git()
        self.write(".docs-architect.json", json.dumps({"generated_dir": "docs/generated"}))
        change = self.create_change()
        original = flow.command_input_state(self.root, change)
        self.write("docs/generated/traceability.md", "index")
        self.write("docs/generated/traceability.json", "{}")
        self.assertEqual(original, flow.command_input_state(self.root, change))
        text, meta = flow.read_metadata(change.proposal)
        meta["affected_code"] = ["docs/generated/traceability.md"]
        change.proposal.write_text(flow.replace_metadata(text, meta), encoding="utf-8")
        self.assertNotEqual(original, flow.command_input_state(self.root, change))
        meta["affected_code"] = []
        change.proposal.write_text(flow.replace_metadata(text, meta), encoding="utf-8")
        self.write("docs/generated/hand-authored-spec.md", "really an input")
        self.assertNotEqual(original, flow.command_input_state(self.root, change))

    def test_parallel_cli_registrations_preserve_both_results(self):
        self.initialize_git()
        flow.run_new(self.root, self.new_args(acceptance=["A", "B"]))

        def invoke(criterion):
            return subprocess.run([
                sys.executable, flow.__file__, "--root", str(self.root), "observe", "--change",
                "add-export", "--acceptance", criterion, "--aggregate", "--", sys.executable,
                "-c", f"import time; time.sleep(0.1); print('{criterion}')",
            ], capture_output=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for completed in pool.map(invoke, ["AC-1", "AC-2"]):
                self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        change = flow.find_change(self.root, "add-export")
        manifest, errors = flow.verification_state(change)
        self.assertFalse(errors, errors)
        self.assertEqual(2, len(manifest["evidence"]))
        self.assertEqual(manifest["evidence"], change.metadata["evidence"])
        self.assertEqual(["passed", "passed"], [ac["status"] for ac in manifest["acceptance"]])

    def test_failed_command_on_other_target_prevents_reusing_old_pass(self):
        self.initialize_git()
        flow.run_new(self.root, self.new_args(acceptance=["A", "B"]))
        check = "from pathlib import Path; raise SystemExit(int(Path('counter').read_text()))"
        self.write("counter", "0")
        self.observe("--acceptance", "AC-1", script=check)
        self.write("counter", "1")
        self.observe("--acceptance", "AC-2", script=check)
        retried, code = self.observe("--reuse", "--acceptance", "AC-1", script=check)
        self.assertFalse(retried["reused"])
        self.assertEqual(1, code)

    def test_unknown_acceptance_and_commands_that_modify_inputs_do_not_attest(self):
        self.initialize_git()
        change = self.create_change()
        path = change.path / "verification.md"
        before = path.read_bytes()
        script = "from pathlib import Path; Path('source.txt').write_text('new version')"
        with self.assertRaisesRegex(flow.FlowError, "Unknown acceptance"):
            self.observe("--acceptance", "AC-404", script=script)
        with self.assertRaisesRegex(flow.FlowError, "inputs changed"):
            self.observe("--aggregate", script=script)
        self.assertEqual(before, path.read_bytes())
