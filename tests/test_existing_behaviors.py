"""Managed repairs and independent task planning through the normal lifecycle."""

from __future__ import annotations

from unittest import mock

from scripts import dev_spec_flow as flow
from tests.test_dev_spec_flow import FlowTestCase, namespace


class ManagedRepairTests(FlowTestCase):
    behavior = "BR-export-029"
    spec_text = """# Export

### Requirement `BR-export-029`: Exports
Exports include a header.

#### Scenario `SC-export-002`: Empty results
The header appears even for zero rows.
"""

    def setUp(self) -> None:
        super().setUp()
        self.spec = self.write("openspec/specs/export/spec.md", self.spec_text)

    def start(self, *, no_tasks: bool = True) -> flow.Change:
        args = flow.build_parser().parse_args([
            "new", "restore-exports", "--title", "Restore export header", "--domain", "export",
            "--approved", "--existing-behavior", self.behavior, *(["--no-tasks"] if no_tasks else []),
        ])
        flow.run_new(self.root, args)
        return flow.find_change(self.root, args.slug, active_only=True)

    def prepare(self, change: flow.Change) -> None:
        text, proposal = flow.read_metadata(change.proposal)
        proposal["acceptance"][0]["text"] = "The export includes a header."
        implementation = self.write("src/export.py", "header\n")
        proposal.update(affected_code=["src/export.py"], documentation_disposition="no_change_required",
                        no_doc_change_scope=["src/export.py"], no_doc_change_reason="Existing export contract still applies.")
        change.proposal.write_text(flow.replace_metadata(text, proposal).replace("TODO", "Defined"), encoding="utf-8")
        proof = self.write("openspec/changes/restore-exports/evidence/result.txt", "Observed a header in empty export.\n")
        result = {"kind": "command", "description": "Export smoke passed", "ref": proof.relative_to(self.root).as_posix()}
        path = change.path / "verification.md"
        text, verification = flow.read_metadata(path)
        verification["acceptance"][0].update(status="passed", methods=["command"], evidence=[result])
        verification["reviews"][0].update(status="passed", evidence=[result])
        verification.update(evidence=[result], verified_at=proposal["updated_at"],
                            verified_against=f"sha256:{flow.sha256_file(implementation)}@src/export.py")
        path.write_text(flow.replace_metadata(text, verification), encoding="utf-8")

    def test_minimal_repair_closes_without_writing_a_spec_or_plan(self) -> None:
        change = self.start()
        self.assertEqual(sorted(p.name for p in change.path.iterdir()), ["proposal.md", "request.md", "verification.md"])
        self.prepare(change)
        original_spec = self.spec.read_bytes()
        check = flow.validate_change(change, readiness=True)
        self.assertTrue(check["ok"], check["errors"])
        dry = flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=True))[0]
        self.assertNotIn("openspec/specs/export/spec.md", dry["writes"])
        closed = flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))[0]
        self.assertEqual(self.spec.read_bytes(), original_spec)
        self.assertFalse((self.root / closed["archive"] / "tasks.md").exists())
        self.assertTrue(flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))[0]["idempotent"])

    def test_contract_drift_blocks_close_while_other_clauses_can_change(self) -> None:
        change = self.start()
        self.prepare(change)
        self.spec.write_text(self.spec_text + "\n### Requirement `BR-export-099`: Other\nUnrelated.\n", encoding="utf-8")
        self.assertTrue(flow.validate_change(change, readiness=True)["ok"])
        self.spec.write_text(self.spec_text.replace("include a header", "omit the header"), encoding="utf-8")
        with self.assertRaisesRegex(flow.FlowError, "changed since intake"):
            flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))
        self.assertTrue(change.path.is_dir())

    def test_evidence_must_cover_existing_br_and_omitted_plan_is_explicit(self) -> None:
        change = self.start(no_tasks=False)
        self.prepare(change)
        self.assertIn(self.behavior, (change.path / "tasks.md").read_text(encoding="utf-8"))
        (change.path / "tasks.md").unlink()
        path = change.path / "verification.md"
        text, verification = flow.read_metadata(path)
        verification["acceptance"][0]["validates"] = ["AC-1"]
        path.write_text(flow.replace_metadata(text, verification), encoding="utf-8")
        errors = flow.validate_change(change, readiness=True)["errors"]
        self.assertTrue(any("Missing task plan" in error for error in errors), errors)
        self.assertIn(f"acceptance evidence does not cover: {self.behavior}", errors)

    def test_unknown_reference_writes_nothing(self) -> None:
        self.spec.write_text("# Empty", encoding="utf-8")
        with self.assertRaisesRegex(flow.FlowError, "Unknown existing behavior"):
            self.start()
        self.assertFalse((self.root / "openspec/changes").exists())

    def test_delta_and_task_planning_are_independent(self) -> None:
        change = self.ready_change("add-export")
        text, proposal = flow.read_metadata(change.proposal)
        proposal["task_plan"] = "omitted"
        change.proposal.write_text(flow.replace_metadata(text, proposal), encoding="utf-8")
        errors = flow.validate_change(change, readiness=True)["errors"]
        self.assertTrue(any("tasks.md exists" in error for error in errors))
        (change.path / "tasks.md").unlink()
        flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))
        current = self.spec.read_text(encoding="utf-8")
        self.assertIn("BR-export-001", current)
        self.assertIn(self.behavior, current)

    def test_repair_still_requires_risk_review_and_recovers_failed_postcheck(self) -> None:
        change = self.start()
        self.prepare(change)
        text, proposal = flow.read_metadata(change.proposal)
        proposal["risk"] = {"level": "high", "drivers": ["security-privacy"]}
        change.proposal.write_text(flow.replace_metadata(text, proposal), encoding="utf-8")
        self.assertIn("risk driver requires a passed security/privacy review", flow.validate_change(change, readiness=True)["errors"])
        path = change.path / "verification.md"
        text, verification = flow.read_metadata(path)
        verification["reviews"].append(dict(verification["reviews"][0], charter="security/privacy"))
        path.write_text(flow.replace_metadata(text, verification), encoding="utf-8")
        original_spec = self.spec.read_bytes()
        with mock.patch.object(flow, "validate_archived_result", return_value=["interrupted postcheck"]):
            with self.assertRaisesRegex(flow.FlowError, "interrupted postcheck"):
                flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))
        self.assertTrue(change.path.is_dir())
        self.assertEqual(self.spec.read_bytes(), original_spec)
        self.assertTrue(flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))[0]["ok"])

    def test_archived_repair_remains_verifiable_after_legitimate_contract_change(self) -> None:
        change = self.start()
        self.prepare(change)
        flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=False))
        successor = self.ready_change("update-export")
        delta = successor.path / "specs/export/spec.md"
        replacement = self.spec_text.replace("# Export", "## MODIFIED Requirements").replace("include a header", "include a footer")
        delta.write_text(replacement, encoding="utf-8")
        for path in [successor.path / "tasks.md", successor.path / "verification.md"]:
            text = path.read_text(encoding="utf-8").replace("BR-export-001", self.behavior).replace("SC-export-001", "SC-export-002")
            path.write_text(text, encoding="utf-8")
        with mock.patch.object(flow, "now_iso", return_value="2099-01-01T00:00:00+00:00"):
            flow.run_close(self.root, namespace(identifier=successor.path.name, dry_run=False))
        self.assertTrue(flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=True))[0]["idempotent"])
        self.spec.write_text(self.spec.read_text(encoding="utf-8").replace("a footer", "a timestamp"), encoding="utf-8")
        with self.assertRaisesRegex(flow.FlowError, "not current after lineage"):
            flow.run_close(self.root, namespace(identifier=change.path.name, dry_run=True))
