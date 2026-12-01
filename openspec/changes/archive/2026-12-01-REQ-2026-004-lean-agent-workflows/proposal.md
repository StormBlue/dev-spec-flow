<!-- docs-architect-meta {"schema_version":1,"id":"REQ-2026-004","type":"requirement","title":"Separate development routing, evidence, and document impact","status":"done","owners":[],"origin":{"kind":"request","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/request.md"},"approval":{"kind":"request-record","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/request.md"},"sources":[],"update_when":["Scope, acceptance, risk, implementation, evidence, or documentation disposition changes"],"relations":[],"dependencies":[],"acceptance":[{"id":"AC-1","text":"Development routing and handoff are selectable independently of strict documentation certification; active and risky work remain managed.","status":"passed","evidence":[{"kind":"command","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json","description":"Observed command, exit 0: python","observation":"dev-spec-flow-command-v1","sha256":"9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30","command_sha256":"710609add84d420e85cd5ab4d71f832cc178ec25a4fbd4d3ccee99390ebdc8ec"}]},{"id":"AC-2","text":"Managed repairs can cite existing behavior and omit a single-step plan. Changed contracts, stale evidence and incomplete reviews still gate closure.","status":"passed","evidence":[{"kind":"command","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json","description":"Observed command, exit 0: python","observation":"dev-spec-flow-command-v1","sha256":"9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30","command_sha256":"710609add84d420e85cd5ab4d71f832cc178ec25a4fbd4d3ccee99390ebdc8ec"}]},{"id":"AC-3","text":"Each acceptance statement has one authoring location and a real command can supply version-bound evidence for multiple criteria.","status":"passed","evidence":[{"kind":"command","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json","description":"Observed command, exit 0: python","observation":"dev-spec-flow-command-v1","sha256":"9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30","command_sha256":"710609add84d420e85cd5ab4d71f832cc178ec25a4fbd4d3ccee99390ebdc8ec"}]},{"id":"AC-4","text":"Everyday documentation sync identifies current claims and their reasons, distinguishes historical context and keeps strict auditing available.","status":"passed","evidence":[{"kind":"log","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/replay.txt","description":"Paired old/new CLI behavior and an independent three-arm documentation task"},{"kind":"command","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-47fe60a0479f115c4230ae4941b45c2b85c01d3ddfb0b08e34bb5e1df534462d.json","description":"Observed command, exit 0: python","observation":"dev-spec-flow-command-v1","sha256":"47fe60a0479f115c4230ae4941b45c2b85c01d3ddfb0b08e34bb5e1df534462d","command_sha256":"138bba4fcf68add108f54e53a6371e26af68d2b8a9a3744ec342e174ca9b49bf"}]}],"evidence":[{"kind":"command","ref":"openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json","description":"Observed command, exit 0: python","observation":"dev-spec-flow-command-v1","sha256":"9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30","command_sha256":"710609add84d420e85cd5ab4d71f832cc178ec25a4fbd4d3ccee99390ebdc8ec"}],"affected_code":["scripts/dev_spec_flow.py","tests/**",".dev-spec-flow.json","templates/**","agents/openai.yaml","SKILL.md","README.md","references/**","manifest.json"],"affected_docs":["SKILL.md","README.md"],"open_questions":[],"documentation_disposition":"updated","no_doc_change_scope":[],"no_doc_change_reason":null,"slug":"lean-agent-workflows","complexity":"medium","risk":{"level":"medium","drivers":[]},"retention":"summary","domains":["workflow"],"spec_baselines":{"workflow":"d64482c7bc14a6dcbe668ece127718571ad3f7ced0f7b7de857794117d07850a"},"ephemeral_artifacts":[],"created_at":"2026-12-01T16:15:56+08:00","updated_at":"2026-12-01T16:37:22+08:00","status_changed_at":"2026-12-01T16:37:22+08:00","completed_at":"2026-12-01T16:37:22+08:00","archived_at":"2026-12-01T16:37:22+08:00","status_history":[{"status":"accepted","at":"2026-12-01T16:15:56+08:00","reason":"Change created"},{"status":"in_progress","at":"2026-12-01T16:23:26+08:00","reason":"Implement the approved two-skill optimization."},{"status":"done","at":"2026-12-01T16:37:22+08:00","reason":"Close completed"}],"verified_at":"2026-12-01T16:34:23+08:00","verified_against":"sha256:9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30@openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json","docs_policy_at_close":"strict"} -->

# REQ-2026-004: Separate development routing, evidence, and document impact

## Need

- Routine work in strict repositories can require unrelated lifecycle files and historical reading.

## Scope

### In scope

- Route, verify and synchronize the two skills through their actual CLI entry points.

### Out of scope

- Deployment, publishing and changes to consumers' existing configuration.

## Acceptance Criteria

<!-- dev-spec-flow:acceptance -->
- [x] `AC-1` - Development routing and handoff are selectable independently of strict documentation certification; active and risky work remain managed.
- [x] `AC-2` - Managed repairs can cite existing behavior and omit a single-step plan. Changed contracts, stale evidence and incomplete reviews still gate closure.
- [x] `AC-3` - Each acceptance statement has one authoring location and a real command can supply version-bound evidence for multiple criteria.
- [x] `AC-4` - Everyday documentation sync identifies current claims and their reasons, distinguishes historical context and keeps strict auditing available.
<!-- /dev-spec-flow:acceptance -->

## Documentation Disposition

- Result: updated
- Affected docs: `SKILL.md`, `README.md`

## History

- 2026-12-01T16:15:56+08:00 - Change created.

- 2026-12-01T16:37:22+08:00 - Close completed; requirement archived.
