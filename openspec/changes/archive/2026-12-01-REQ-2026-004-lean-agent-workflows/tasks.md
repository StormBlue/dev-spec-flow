<!-- docs-architect-meta {"schema_version":1,"id":"PLAN-REQ-2026-004","type":"exec-plan","title":"Implement Separate development routing, evidence, and document impact","status":"completed","owners":[],"sources":["openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/**"],"update_when":["Implementation progress, discoveries, recovery, or verification changes"],"relations":[{"type":"implements","target":"REQ-2026-004"}],"cancellations":[],"evidence":[],"affected_docs":[],"verified_at":"2026-12-01T16:34:23+08:00","verified_against":"sha256:9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30@openspec/changes/archive/2026-12-01-REQ-2026-004-lean-agent-workflows/evidence/command-observation-9879e3fb7d9d464fcb5630baa0dfa57963ea3f476eba64edd8419f6b92465d30.json"} -->

# PLAN-REQ-2026-004: Implement Separate development routing, evidence, and document impact

Resume an `in_progress` task first. Otherwise select the highest-priority task whose dependencies are completed.

| ID | Priority | Status | Depends on | Implements | Task |
|---|---:|---|---|---|---|
| `T-001` | 1 | completed | - | AC-1, BR-workflow-010 | Independent development routing |
| `T-002` | 2 | completed | - | AC-2, BR-workflow-011 | Managed repairs of existing behavior |
| `T-003` | 3 | completed | - | AC-3, BR-workflow-012 | Single-entry acceptance and command evidence |
| `T-004` | 4 | completed | - | AC-4, BR-workflow-013 | Focused document synchronization |

## Evidence plan

| Acceptance | Methods | Expected evidence |
|---|---|---|
| AC-1 through AC-4 | command, inspection | CLI regressions, cross-skill replay and strict closure |

## Progress

- 2026-12-01T16:15:56+08:00 - Plan created.

## Recovery

- Safe resume: use the task selection rule above.
