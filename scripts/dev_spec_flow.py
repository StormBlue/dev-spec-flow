#!/usr/bin/env python3
"""Manage dev-spec-flow changes and safely distribute the canonical Skill.

The tool deliberately uses only Python's standard library.  Markdown prose remains
human-owned; this module automates only identities, lifecycle metadata, structural
checks, stable-ID delta merging, close/archive transactions, and managed installs.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Sequence


METADATA_RE = re.compile(
    r"<!--\s*docs-architect-meta\s*(\{.*?\})\s*-->", re.DOTALL
)
REQ_HEADING_RE = re.compile(
    r"^### Requirement\s+`(?P<id>BR-[A-Za-z0-9][A-Za-z0-9-]*)`:\s*(?P<title>\S.*)$",
    re.MULTILINE,
)
SCENARIO_HEADING_RE = re.compile(
    r"^#### Scenario\s+`(?P<id>SC-[A-Za-z0-9][A-Za-z0-9-]*)`:\s*(?P<title>\S.*)$",
    re.MULTILINE,
)
DELTA_SECTION_RE = re.compile(
    r"^## (ADDED|MODIFIED|REMOVED|RENAMED) Requirements\s*$", re.MULTILINE
)
TASK_ID_RE = re.compile(r"^T-\d{3,}$")
REQ_ID_RE = re.compile(r"^REQ-(\d{4})-(\d{3,}|u[0-9a-f]{32})$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WINDOWS_RESERVED = {
    "AUX", "CLOCK$", "CON", "NUL", "PRN",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
REQUIRED_TIMES = ("created_at", "updated_at", "status_changed_at")
COMPLEXITIES = {"small", "medium", "large"}
RISK_LEVELS = {"low", "medium", "high", "critical"}
RETENTIONS = {"minimal", "summary", "compliance"}
DOCUMENTATION_DISPOSITIONS = {"pending", "updated", "no_change_required"}
TASK_STATES = {"pending", "ready", "in_progress", "blocked", "completed", "cancelled"}
FINAL_TASK_STATES = {"completed", "cancelled"}
EVIDENCE_RESULTS = {"pending", "passed", "failed", "waived", "deferred"}
EVIDENCE_METHODS = {"existing-test", "automated", "command", "runtime", "inspection", "screenshot"}
EVIDENCE_KINDS = {"test", "command", "log", "screenshot", "pull-request", "commit", "release", "document", "other"}
AUTHORITY_KINDS = {"commit", "document", "issue-state", "pull-request", "request-record"}
PROPOSAL_ACCEPTANCE_STATES = {"pending", "passed", "failed", "not_applicable"}
REVIEW_STATES = {"pending", "passed", "failed"}
REQUIRED_RISK_REVIEWS = {"security-privacy": "security/privacy"}
CAPTURED_OBSERVATION_KINDS = {"command", "log", "screenshot", "document"}
DOCS_OPERATIONS = {"impact", "check", "index"}
PACKAGE_OWNED_ROOTS = {"SKILL.md", "manifest.json", "scripts", "references", "templates", "adapters", "agents"}
REQUIREMENT_STATES = {
    "intake", "clarifying", "accepted", "planned", "in_progress", "verifying",
    "documented", "done", "deferred", "rejected", "superseded",
}
APPROVED_REQUIREMENT_STATES = {
    "accepted", "planned", "in_progress", "verifying", "documented", "done",
}
PACKAGE_MANIFEST = "manifest.json"
INSTALL_RECORD = ".dev-spec-flow-install.json"
JOURNAL = ".dev-spec-flow-close.json"
REVISION_CAPTURE_KIND = "dev-spec-flow-revision-capture"
OBSERVATION_KIND = "dev-spec-flow-command-v1"
PACKAGE_SCHEMA = 1
CHANGE_SCHEMA = 1


class FlowError(Exception):
    """Expected validation or safety failure."""


@dataclass(frozen=True)
class Clause:
    clause_id: str
    title: str
    text: str


@dataclass
class Delta:
    added: list[Clause]
    modified: list[Clause]
    removed: list[Clause]
    renamed: list[tuple[str, str, str]]
    scenario_ids: list[str]


@dataclass
class Change:
    path: Path
    proposal: Path
    metadata: dict[str, Any]


def now_iso() -> str:
    return dt.datetime.now().astimezone().replace(microsecond=0).isoformat()


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def normalize_relative(value: str) -> str:
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value


def safe_relative(value: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    normalized = normalize_relative(value)
    win = PureWindowsPath(value)
    if PurePosixPath(normalized).is_absolute() or win.anchor or win.drive:
        return False
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    for part in parts:
        if part.endswith((".", " ")) or ":" in part:
            return False
        if part.split(".", 1)[0].upper() in WINDOWS_RESERVED:
            return False
    return True


def within(root: Path, relative: str) -> Path:
    if not safe_relative(relative):
        raise FlowError(f"Unsafe repository-relative path: {relative!r}")
    root = root.resolve()
    current = root
    for part in PurePosixPath(normalize_relative(relative)).parts:
        current = current / part
        if path_is_linklike(current):
            raise FlowError(f"Path traverses a symlink or junction: {relative!r}")
        if not current.exists():
            break
    result = (root / normalize_relative(relative)).resolve()
    try:
        result.relative_to(root)
    except ValueError as exc:
        raise FlowError(f"Path escapes root: {relative!r}") from exc
    return result


def path_is_linklike(path: Path) -> bool:
    try:
        if path.is_symlink() or (
            hasattr(path, "is_junction") and path.is_junction()
        ):
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def require_real_directory(path: Path, label: str) -> None:
    if path_is_linklike(path):
        raise FlowError(f"{label} cannot be a symlink or junction: {path}")


def repository_root_for_change(change: Change) -> Path:
    for candidate in (change.path, *change.path.parents):
        if candidate.name == "openspec":
            return candidate.parent
    raise FlowError(f"Change is not under an openspec directory: {change.path}")


def valid_iso(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def parse_iso(value: str) -> dt.datetime:
    """Return an aware ISO timestamp normalized for reliable comparisons."""
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def git_commit_exists(root: Path, reference: str) -> bool:
    try:
        process = subprocess.run(
            ["git", "cat-file", "-t", reference], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            text=True,
        )
    except OSError:
        return False
    return process.returncode == 0 and process.stdout.strip() == "commit"


def immutable_git_commit_resolves(root: Path, reference: Any) -> bool:
    return (
        isinstance(reference, str)
        and re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", reference) is not None
        and git_commit_exists(root, reference)
    )


def https_reference(value: str) -> bool:
    return value.startswith("https://") and len(value) > len("https://")


def repository_reference_path(reference: str) -> str:
    return reference.split("::", 1)[0].split("#", 1)[0]


def evidence_reference_resolves(item: dict[str, Any], root: Path) -> bool:
    kind = item["kind"]
    reference = item["ref"].strip()
    if kind == "commit":
        return immutable_git_commit_resolves(root, reference)
    if kind == "release":
        return reference.lower() not in {"head", "latest", "main", "master", "develop"}
    if https_reference(reference):
        return True
    if kind == "pull-request":
        return False
    path_reference = repository_reference_path(reference)
    if not safe_relative(path_reference):
        return False
    try:
        return within(root, path_reference).is_file()
    except FlowError:
        return False


def valid_evidence_item(item: Any, root: Path) -> bool:
    return (
        isinstance(item, dict)
        and item.get("kind") in EVIDENCE_KINDS
        and isinstance(item.get("ref"), str) and bool(item["ref"].strip())
        and isinstance(item.get("description"), str) and bool(item["description"].strip())
        and evidence_reference_resolves(item, root)
    )


def captured_observation(item: Any, root: Path, change: Change) -> bool:
    """Return whether an evidence item points to a locally captured observation.

    A source test, commit, or arbitrary repository file can be useful supporting
    context, but it cannot prove that a command or review was actually observed.
    Captures are deliberately constrained to regular files under the change's
    evidence directory so a readiness check cannot be satisfied by a source stub.
    """
    if not valid_evidence_item(item, root) or item.get("kind") not in CAPTURED_OBSERVATION_KINDS:
        return False
    reference = item.get("ref")
    if not isinstance(reference, str) or not reference.strip():
        return False
    if any(token in reference for token in ("#", "::")):
        return False
    path_reference = repository_reference_path(reference)
    if path_reference != reference or not safe_relative(path_reference):
        return False
    try:
        path = within(root, path_reference)
        evidence_root = (change.path / "evidence").resolve()
        path.relative_to(evidence_root)
    except (FlowError, ValueError):
        return False
    return path.is_file() and not path_is_linklike(path)


def _read_local_json_capture(item: Any, root: Path, change: Change) -> dict[str, Any] | None:
    if not captured_observation(item, root, change):
        return None
    try:
        path = within(root, item["ref"])
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FlowError, OSError, UnicodeError, json.JSONDecodeError, KeyError):
        return None
    return value if isinstance(value, dict) else None


def command_input_state(root: Path, change: Change) -> dict[str, str]:
    """Anchor a check to committed, dirty, deleted and untracked inputs."""
    head = git_head_oid(root)
    paths = git_changed_paths(root, head) if head else None
    if paths is None:
        raise FlowError("observe requires a Git worktree with a readable HEAD commit")
    prefix = change.path.relative_to(root).as_posix() + "/"
    own_records = {prefix + name for name in ("verification.md", "proposal.md", "tasks.md")}
    _, proposal = read_metadata(change.proposal)
    config_path = within(root, ".docs-architect.json")
    if config_path.is_file():
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        generated = config.get("generated_dir", "docs/generated") if isinstance(config, dict) else None
        if not safe_relative(generated):
            raise FlowError("Invalid docs-architect generated_dir for observation")
        for name in ("traceability.md", "traceability.json"):
            derived = normalize_relative(generated) + "/" + name
            if not any(path_matches_scope(derived, pattern) for pattern in proposal.get("affected_code", [])):
                own_records.add(derived)
    changes = []
    for relative in paths:
        if relative in own_records or relative.startswith(prefix + "evidence/"):
            continue
        path = within(root, relative)
        if not path.exists():
            changes.append([relative, "deleted"])
        elif path.is_file() and not path_is_linklike(path):
            changes.append([relative, path.stat().st_mode, sha256_file(path)])
        else:
            raise FlowError(f"Cannot fingerprint command input: {relative}")
    criteria = [(ac["id"], ac["text"]) for ac in proposal["acceptance"]]
    digest = sha256_bytes(json.dumps([changes, criteria], separators=(",", ":")).encode())
    return {"commit": head, "worktree_sha256": digest}


def observation_receipt(item: dict[str, Any], root: Path, change: Change) -> dict[str, Any]:
    payload = _read_local_json_capture(item, root, change)
    ref = item.get("ref", "")
    digest = item.get("sha256", "")
    if (not payload or payload.get("kind") != OBSERVATION_KIND
            or payload.get("requirement") != change.metadata.get("id")
            or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest)
            or Path(ref).name != f"command-observation-{digest}.json"
            or sha256_file(within(root, ref)) != digest):
        raise FlowError(f"Invalid command observation: {ref}")
    argv, inputs = payload.get("command"), payload.get("inputs")
    if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv)
            or not valid_iso(payload.get("observed_at")) or type(payload.get("exit_code")) is not int
            or not isinstance(inputs, dict) or not isinstance(inputs.get("commit"), str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", inputs["commit"])
            or not isinstance(inputs.get("worktree_sha256"), str)
            or not SHA256_RE.fullmatch(inputs["worktree_sha256"])):
        raise FlowError(f"Malformed command observation: {ref}")
    return payload


def observation_items(verification: dict[str, Any]) -> Iterable[dict[str, Any]]:
    groups = [verification]
    for name in ("acceptance", "reviews"):
        if isinstance(verification.get(name), list):
            groups.extend(verification[name])
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("evidence"), list):
            for item in group["evidence"]:
                if isinstance(item, dict) and (
                    "observation" in item or Path(str(item.get("ref", ""))).name.startswith("command-observation-")
                ):
                    yield item


def docs_architect_capture(
    item: Any, root: Path, change: Change, operation: str
) -> bool:
    """Validate one captured docs-architect operation result."""
    if operation not in DOCS_OPERATIONS or not isinstance(item, dict):
        return False
    if item.get("operation") != operation or item.get("kind") not in {"command", "log"}:
        return False
    payload = _read_local_json_capture(item, root, change)
    if payload is None or payload.get("ok") is not True:
        return False
    if operation == "impact":
        return all(isinstance(payload.get(key), list) for key in ("changed_files", "affected_documents", "findings"))
    if operation == "check":
        summary = payload.get("summary")
        return isinstance(summary, dict) and summary.get("errors") == 0
    return (
        payload.get("write") is True
        and isinstance(payload.get("files"), dict)
        and isinstance(payload.get("findings"), list)
    )


def authority_resolves(authority: Any, root: Path) -> bool:
    if not isinstance(authority, dict) or authority.get("kind") not in AUTHORITY_KINDS:
        return False
    reference = authority.get("ref")
    if not isinstance(reference, str) or not reference.strip():
        return False
    if authority["kind"] == "commit":
        return immutable_git_commit_resolves(root, reference)
    if authority["kind"] in {"issue-state", "pull-request"}:
        return https_reference(reference)
    path_reference = reference.split("#", 1)[0]
    return safe_relative(path_reference) and within(root, path_reference).is_file()


def git_head_oid(root: Path) -> str | None:
    try:
        process = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            text=True,
        )
    except OSError:
        return None
    value = process.stdout.strip()
    return value.lower() if process.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value) else None


def git_changed_paths(root: Path, base_commit: str) -> list[str] | None:
    """Return the current worktree delta from HEAD without rename ambiguity."""
    if git_head_oid(root) != base_commit.lower():
        return None
    commands = (
        ["git", "diff", "--relative", "--name-only", "-z", "--no-renames", base_commit, "--", "."],
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "."],
    )
    changed: set[str] = set()
    for command in commands:
        try:
            process = subprocess.run(
                command, cwd=root, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, check=False,
            )
        except OSError:
            return None
        if process.returncode != 0:
            return None
        try:
            values = process.stdout.decode("utf-8", errors="strict").split("\0")
        except UnicodeError:
            return None
        for value in values:
            if not value:
                continue
            normalized = normalize_relative(value)
            if not safe_relative(normalized):
                return None
            changed.add(normalized)
    return sorted(changed)


def path_matches_scope(path: str, pattern: str) -> bool:
    path = normalize_relative(path)
    pattern = normalize_relative(pattern)
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    return fnmatch.fnmatchcase(path, pattern)


def capture_scope(change: Change) -> list[str] | None:
    scope = change.metadata.get("affected_code")
    if not isinstance(scope, list) or not scope:
        return None
    normalized: list[str] = []
    for pattern in scope:
        if not isinstance(pattern, str) or not safe_relative(pattern):
            return None
        normalized.append(normalize_relative(pattern))
    return sorted(set(normalized)) if len(normalized) == len(set(normalized)) else None


def git_path_exists_at(root: Path, commit: str, relative: str) -> bool:
    try:
        process = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}:./{relative}"], cwd=root,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return False
    return process.returncode == 0


def revision_capture_payload(root: Path, change: Change, capture_relative: str) -> dict[str, Any]:
    """Build a deterministic capture of the change's declared implementation scope."""
    scope = capture_scope(change)
    base_commit = git_head_oid(root)
    if scope is None or base_commit is None:
        raise FlowError("Revision capture needs non-empty safe affected_code and a Git HEAD commit")
    changed = git_changed_paths(root, base_commit)
    if changed is None:
        raise FlowError("Cannot inspect the worktree against the current Git HEAD")
    scoped = sorted(
        path for path in changed
        if any(path_matches_scope(path, pattern) for pattern in scope)
    )
    if not scoped:
        raise FlowError("Revision capture scope contains no changed paths")
    if any(path_matches_scope(capture_relative, pattern) for pattern in scope):
        raise FlowError("Revision capture cannot include its own output path in affected_code")
    entries: list[dict[str, Any]] = []
    for relative in scoped:
        path = within(root, relative)
        if not path.exists():
            entries.append({"path": relative, "status": "deleted", "sha256": None})
            continue
        if path_is_linklike(path) or not path.is_file():
            raise FlowError(f"Revision capture path is not a regular file: {relative}")
        status = "modified" if git_path_exists_at(root, base_commit, relative) else "added"
        entries.append({"path": relative, "status": status, "sha256": sha256_file(path)})
    return {
        "schema_version": 1,
        "kind": REVISION_CAPTURE_KIND,
        "base_commit": base_commit,
        "scope": scope,
        "changed_paths": scoped,
        "worktree_state": "scoped-dirty",
        "entries": entries,
    }


def revision_capture_resolves(path: Path, root: Path, change: Change) -> bool:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("kind") != REVISION_CAPTURE_KIND:
            return False
        base_commit = payload.get("base_commit")
        scope = payload.get("scope")
        changed_paths = payload.get("changed_paths")
        entries = payload.get("entries")
        if (
            payload.get("schema_version") != 1
            or
            not isinstance(base_commit, str)
            or not immutable_git_commit_resolves(root, base_commit)
            or not isinstance(scope, list)
            or not isinstance(changed_paths, list)
            or not isinstance(entries, list)
            or scope != capture_scope(change)
            or not changed_paths
            or changed_paths != sorted(changed_paths)
            or len(changed_paths) != len(set(changed_paths))
        ):
            return False
        if any(
            not isinstance(item, str) or not safe_relative(item)
            for item in [*scope, *changed_paths]
        ):
            return False
        if changed_paths != [entry.get("path") for entry in entries if isinstance(entry, dict)]:
            return False
        if any(
            not isinstance(entry, dict) or entry.get("path") != sorted(changed_paths)[index]
            for index, entry in enumerate(entries)
        ):
            return False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("status") not in {"added", "modified", "deleted"}:
                return False
            relative = entry.get("path")
            if not isinstance(relative, str) or not safe_relative(relative):
                return False
            if not any(path_matches_scope(relative, pattern) for pattern in scope):
                return False
            path_value = within(root, relative)
            if entry["status"] == "deleted":
                if (
                    entry.get("sha256") is not None
                    or path_value.exists()
                    or not git_path_exists_at(root, base_commit, relative)
                ):
                    return False
            else:
                expected_status = (
                    "modified" if git_path_exists_at(root, base_commit, relative) else "added"
                )
                if (
                    entry["status"] != expected_status
                    or not path_value.is_file()
                    or path_is_linklike(path_value)
                    or not isinstance(entry.get("sha256"), str)
                    or not SHA256_RE.fullmatch(entry["sha256"])
                    or sha256_file(path_value).lower() != entry["sha256"].lower()
                ):
                    return False
        # A post-close archive may be checked after HEAD advances; the captured
        # base still proves the observed implementation revision while hashes
        # prove that scoped files have not drifted.
        if payload.get("worktree_state") != "scoped-dirty":
            return False
        # While the repository is still at the capture's base commit, ensure
        # that no additional path entered the declared scope after capture.
        # Once Close creates a later commit, git_changed_paths() deliberately
        # returns None and the immutable base plus recorded hashes remain the
        # applicable anchor.
        current_changed = git_changed_paths(root, base_commit)
        if current_changed is not None:
            current_scoped = sorted(
                path for path in current_changed
                if any(path_matches_scope(path, pattern) for pattern in scope)
            )
            if current_scoped != changed_paths:
                return False
    except (FlowError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return False
    return True


def revision_resolves(value: Any, root: Path, change: Change | None = None) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if immutable_git_commit_resolves(root, value):
        return True
    match = re.fullmatch(r"sha256:([0-9a-fA-F]{64})@(.+)", value)
    if match is None or not safe_relative(match.group(2)):
        return False
    try:
        path = within(root, match.group(2))
    except FlowError:
        return False
    if not path.is_file() or path_is_linklike(path) or sha256_file(path).lower() != match.group(1).lower():
        return False
    if change is None:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict) and payload.get("kind") == REVISION_CAPTURE_KIND:
        try:
            path.relative_to((change.path / "evidence").resolve())
        except ValueError:
            return False
        return revision_capture_resolves(path, root, change)
    if isinstance(payload, dict) and payload.get("kind") == OBSERVATION_KIND:
        item = {"observation": OBSERVATION_KIND, "kind": "command", "ref": match.group(2),
                "description": "Observed command revision", "sha256": match.group(1).lower()}
        try:
            receipt = observation_receipt(item, root, change)
            return (receipt.get("exit_code") == 0
                    and receipt.get("inputs") == command_input_state(root, change))
        except (FlowError, OSError):
            return False
    scope = capture_scope(change)
    if (
        scope is None
        or len(scope) != 1
        or any(character in scope[0] for character in "*?[")
        or normalize_relative(match.group(2)) != scope[0]
    ):
        return False
    # An exact, literal one-file scope plus a matching observed hash is the
    # narrow exception that does not need a repository-wide diff capture. When
    # Git is available, prove that no second path is dirty in that scope.
    head = git_head_oid(root)
    if head is None:
        return True
    changed = git_changed_paths(root, head)
    return changed is None or (
        scope[0] in changed
        and sum(1 for item in changed if path_matches_scope(item, scope[0])) == 1
    )


def metadata_from_text(text: str, source: str) -> dict[str, Any]:
    matches = METADATA_RE.findall(text)
    if len(matches) != 1:
        raise FlowError(f"{source} must contain exactly one docs-architect-meta object")
    try:
        value = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise FlowError(f"Invalid metadata JSON in {source}: {exc}") from exc
    if not isinstance(value, dict):
        raise FlowError(f"Metadata in {source} must be a JSON object")
    return value


def read_metadata(path: Path) -> tuple[str, dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise FlowError(f"Cannot read {path}: {exc}") from exc
    return text, metadata_from_text(text, path.as_posix())


def metadata_comment(metadata: dict[str, Any]) -> str:
    encoded = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    return f"<!-- docs-architect-meta {encoded} -->"


def replace_metadata(text: str, metadata: dict[str, Any]) -> str:
    matches = list(METADATA_RE.finditer(text))
    if len(matches) != 1:
        raise FlowError("Managed Markdown must contain exactly one metadata object")
    match = matches[0]
    return text[: match.start()] + metadata_comment(metadata) + text[match.end() :]


def _line_without_newline(line: str) -> str:
    return line.rstrip("\r\n")


def _fence_flags(lines: Sequence[str]) -> list[bool]:
    """Mark lines inside Markdown fenced code blocks.

    Lifecycle bullets are machine-maintained prose, so code examples and nested
    snippets must never be mistaken for fields.  A small CommonMark-compatible
    fence tracker is sufficient here because only ````` `` and ``~~~`` fences
    are relevant to the generated artifacts.
    """
    flags: list[bool] = []
    fence: tuple[str, int] | None = None
    marker_re = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
    for line in lines:
        flags.append(fence is not None)
        marker = marker_re.match(_line_without_newline(line))
        if marker is None:
            continue
        token = marker.group(1)
        if fence is None:
            fence = (token[0], len(token))
        elif token[0] == fence[0] and len(token) >= fence[1]:
            fence = None
    return flags


def _top_level_section_bounds(lines: Sequence[str]) -> list[tuple[str, int, int]]:
    """Return top-level ``##`` section ranges, excluding fenced examples."""
    flags = _fence_flags(lines)
    starts: list[tuple[str, int]] = []
    for index, line in enumerate(lines):
        if flags[index]:
            continue
        value = _line_without_newline(line)
        if value.startswith("## ") and not value.startswith("### "):
            starts.append((value[3:].strip(), index))
    return [
        (heading, start, starts[pos + 1][1] if pos + 1 < len(starts) else len(lines))
        for pos, (heading, start) in enumerate(starts)
    ]


def _insert_section(
    lines: list[str], heading: str, entries: Sequence[tuple[str, str]], newline: str,
    before_heading: str | None = None,
) -> list[str]:
    """Insert a generated lifecycle section in canonical document order."""
    bounds = _top_level_section_bounds(lines)
    insertion = len(lines)
    if before_heading is not None:
        candidates = [start for value, start, _ in bounds if value == before_heading]
        if candidates:
            insertion = candidates[0]
    prefix = lines[:insertion]
    suffix = lines[insertion:]
    if prefix and _line_without_newline(prefix[-1]).strip():
        prefix.append(newline)
    block = [f"## {heading}{newline}", newline]
    block.extend(f"- {label}: {value}{newline}" for label, value in entries)
    if suffix and _line_without_newline(suffix[0]).strip():
        block.append(newline)
    return prefix + block + suffix


def _upsert_lifecycle_section(
    lines: list[str],
    heading: str,
    entries: Sequence[tuple[str, str]],
    newline: str,
    *,
    aliases: dict[str, Sequence[str]] | None = None,
    legacy_rules: Sequence[tuple[re.Pattern[str], Sequence[tuple[str, str]]]] = (),
    before_heading: str | None = None,
) -> list[str]:
    """Update only top-level lifecycle bullets and reject ambiguous structure."""
    aliases = aliases or {}
    bounds = _top_level_section_bounds(lines)
    matches = [(start, end) for value, start, end in bounds if value == heading]
    if len(matches) > 1:
        raise FlowError(f"Markdown contains duplicate lifecycle sections: {heading}")
    if not matches:
        return _insert_section(lines, heading, entries, newline, before_heading)

    start, end = matches[0]
    section = list(lines[start + 1:end])
    flags = _fence_flags(section)
    expanded: list[str] = []
    for index, line in enumerate(section):
        value = _line_without_newline(line)
        if not flags[index] and value.startswith("- "):
            matched_rule = next((rule for rule in legacy_rules if rule[0].match(value)), None)
            if matched_rule is not None:
                replacements = matched_rule[1]
                if replacements:
                    expanded.extend(f"- {label}: {item}{newline}" for label, item in replacements)
                continue
        expanded.append(line)
    section = expanded

    # Re-scan after legacy expansion.  Duplicate fields are rejected rather
    # than silently deleting human-authored content.
    flags = _fence_flags(section)
    for label, value in entries:
        accepted_labels = {label, *aliases.get(label, ())}
        field_indices = [
            index for index, line in enumerate(section)
            if not flags[index]
            and _line_without_newline(line).startswith("- ")
            and any(
                re.match(rf"^- {re.escape(candidate)}:[ \t]*", _line_without_newline(line))
                for candidate in accepted_labels
            )
        ]
        if len(field_indices) > 1:
            raise FlowError(f"Markdown contains duplicate lifecycle field: {label}")
        replacement = f"- {label}: {value}{newline}"
        if field_indices:
            section[field_indices[0]] = replacement
        else:
            insert_at = len(section)
            while insert_at > 0 and not _line_without_newline(section[insert_at - 1]).strip():
                insert_at -= 1
            section.insert(insert_at, replacement)
            flags = _fence_flags(section)
    lines[start + 1:end] = section
    return lines


def sync_proposal_prose(
    text: str,
    acceptance: list[dict[str, Any]],
    timestamp: str,
    documentation_disposition: Any = None,
    affected_docs: Sequence[str] = (),
) -> str:
    text = render_acceptance(text, acceptance)
    statuses = {
        item.get("id"): item.get("status")
        for item in acceptance
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    seen: set[str] = set()
    checklist = re.compile(
        r"^(?P<prefix>\s*-\s*)\[[ xX]\](?P<body>\s*`(?P<id>AC-[A-Za-z0-9-]+)`\s*-\s*.*)$",
        re.MULTILINE,
    )

    def replace_check(match: re.Match[str]) -> str:
        identifier = match.group("id")
        if identifier not in statuses:
            return match.group(0)
        seen.add(identifier)
        checked = statuses[identifier] in {"passed", "not_applicable"}
        return f"{match.group('prefix')}[{'x' if checked else ' '}]{match.group('body')}"

    result = checklist.sub(replace_check, text)
    missing = set(statuses) - seen
    if missing:
        raise FlowError(
            "proposal prose is missing acceptance checklist entries: "
            + ", ".join(sorted(missing))
        )

    if documentation_disposition is not None:
        if (
            not isinstance(documentation_disposition, str)
            or documentation_disposition not in {"updated", "no_change_required"}
        ):
            raise FlowError(
                "Close requires documentation_disposition to be updated or no_change_required"
            )
        docs = ", ".join(f"`{path}`" for path in affected_docs) or "not applicable"
        lines = result.splitlines(keepends=True)
        newline = "\r\n" if "\r\n" in result else "\n"
        lines = _upsert_lifecycle_section(
            lines,
            "Documentation Disposition",
            [("Result", documentation_disposition.replace("_", " ")), ("Affected docs", docs)],
            newline,
            legacy_rules=((re.compile(r"^- Pending impact analysis\.[ \t]*$"), ()),),
            before_heading="History",
        )
        result = "".join(lines).rstrip("\r\n") + newline

    history = re.search(r"^## History\s*$", result, re.MULTILINE)
    if history is None:
        raise FlowError("proposal prose is missing a History section")
    newline = "\r\n" if "\r\n" in result else "\n"
    next_section = re.search(r"^## \S.*$", result[history.end() :], re.MULTILINE)
    section_end = (
        history.end() + next_section.start() if next_section is not None else len(result)
    )
    entry = f"- {timestamp} - Close completed; requirement archived."
    section = result[history.end() : section_end].rstrip()
    if entry not in section:
        section = f"{section}{newline}{newline}{entry}" if section else f"{newline}{newline}{entry}"
    suffix = result[section_end:]
    while suffix.startswith("\r\n") or suffix.startswith("\n"):
        suffix = suffix[2:] if suffix.startswith("\r\n") else suffix[1:]
    return result[: history.end()] + section + newline + suffix


def sync_verification_prose(
    text: str,
    timestamp: str,
    verified_at: Any,
    verified_against: Any,
    current_spec_paths: Sequence[str],
    archive_path: str,
    documentation_disposition: Any,
    affected_docs: Sequence[str] = (),
    docs_architect_enabled: bool = False,
) -> str:
    """Keep human-readable completion fields aligned with close metadata.

    The metadata comment remains authoritative, but these bullets are useful to
    people reading an archived change.  Update only the known lifecycle fields;
    acceptance, review, and evidence prose remains human-owned.
    """
    if (
        not isinstance(documentation_disposition, str)
        or documentation_disposition not in {"updated", "no_change_required"}
    ):
        raise FlowError(
            "Close requires documentation_disposition to be updated or no_change_required"
        )
    newline = "\r\n" if "\r\n" in text else "\n"
    specs = ", ".join(f"`{path}`" for path in current_spec_paths) or "not applicable"
    disposition = documentation_disposition.replace("_", " ")
    docs = ", ".join(f"`{path}`" for path in affected_docs) or "not applicable"
    reviewed_docs = docs if documentation_disposition == "updated" else (
        "not applicable (docs-architect not configured)"
        if not docs_architect_enabled
        else "reviewed; no durable documentation change required"
    )
    docs_checks = (
        "captured in verification metadata"
        if docs_architect_enabled
        else "not applicable (docs-architect not configured)"
    )
    verified_revision = str(verified_against) if verified_against else "not recorded"
    verification_time = str(verified_at) if verified_at else "not recorded"
    fields = {
        "Documentation Disposition": [
            ("Result", disposition),
            ("Current specs merged", specs),
            ("Current system or product docs reviewed", reviewed_docs),
            ("docs-architect checks, when integrated", docs_checks),
        ],
        "Completion Record": [
            ("Verified revision", f"`{verified_revision}`"),
            ("Verification completed at", f"`{verification_time}`"),
            ("Close planning", "passed"),
            ("Close result", "completed"),
            ("Close completed at", f"`{timestamp}`"),
            ("Archive location", f"`{archive_path}`"),
            ("Post-close archive validation", "passed"),
        ],
    }

    lines = text.splitlines(keepends=True)
    lines = _upsert_lifecycle_section(
        lines,
        "Documentation Disposition",
        fields["Documentation Disposition"],
        newline,
        aliases={"Current system or product docs reviewed": ["Current system docs reviewed"]},
        before_heading="Completion Record",
    )
    lines = _upsert_lifecycle_section(
        lines,
        "Completion Record",
        fields["Completion Record"],
        newline,
        legacy_rules=(
            (
                re.compile(r"^- Close result and archive location:[ \t]*.*$"),
                (("Close result", "completed"), ("Close completed at", f"`{timestamp}`"), ("Archive location", f"`{archive_path}`")),
            ),
            (re.compile(r"^- Close dry-run:[ \t]*.*$"), (("Close planning", "passed"),)),
            (re.compile(r"^- Idempotent Close re-check:[ \t]*.*$"), (("Post-close archive validation", "passed"),)),
        ),
    )
    return "".join(lines).rstrip("\r\n") + newline


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def apply_file_transaction(writes: dict[Path, bytes], deletes: Iterable[Path] = ()) -> None:
    delete_paths = list(dict.fromkeys(deletes))
    all_paths = list(dict.fromkeys([*writes, *delete_paths]))
    originals: dict[Path, bytes | None] = {}
    for path in all_paths:
        if path.exists() and not path.is_file():
            raise FlowError(f"Transaction target is not a regular file: {path}")
        originals[path] = path.read_bytes() if path.exists() else None
    changed: list[Path] = []
    try:
        for path, content in writes.items():
            if originals[path] == content:
                continue
            atomic_write(path, content)
            changed.append(path)
        for path in delete_paths:
            if path.exists():
                path.unlink()
                changed.append(path)
    except BaseException:
        for path in reversed(changed):
            original = originals[path]
            if original is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, original)
        raise


def changes_root(root: Path) -> Path:
    return root / "openspec" / "changes"


def current_spec_path(root: Path, domain: str) -> Path:
    """Resolve a current-spec path without accepting redirected filesystem nodes."""
    relative = f"openspec/specs/{normalize_relative(domain)}/spec.md"
    if not safe_relative(relative):
        raise FlowError(f"Unsafe current spec path: {relative}")
    root = root.resolve()
    current = root
    parts = PurePosixPath(normalize_relative(relative)).parts
    for index, part in enumerate(parts):
        current = current / part
        if path_is_linklike(current):
            raise FlowError(f"Current spec path cannot traverse a symlink or junction: {relative}")
        if not current.exists():
            break
        if index < len(parts) - 1 and not current.is_dir():
            raise FlowError(f"Current spec parent is not a directory: {current}")
    target = root / normalize_relative(relative)
    resolved = target.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise FlowError(f"Current spec path escapes repository root: {relative}") from exc
    if target.exists() and not target.is_file():
        raise FlowError(f"Current spec target is not a regular file: {target}")
    return target


def validated_archive_root(root: Path) -> Path:
    """Return the archive root after rejecting redirection and non-directories."""
    archive = changes_root(root) / "archive"
    if path_is_linklike(archive):
        raise FlowError(f"Archive root cannot be a symlink or junction: {archive}")
    if archive.exists() and not archive.is_dir():
        raise FlowError(f"Archive root is not a directory: {archive}")
    return archive


def scan_changes(root: Path, include_archive: bool = True, *,
                 debt: list[dict[str, str]] | None = None) -> list[Change]:
    base = changes_root(root)
    if path_is_linklike(base.parent) or path_is_linklike(base):
        raise FlowError("Changes root cannot traverse a symlink or junction")
    if not base.is_dir():
        return []
    require_real_directory(base.parent, "OpenSpec root")
    require_real_directory(base, "Changes root")
    validated_archive_root(root)
    proposals: list[Path] = []
    for path in base.iterdir():
        if path.name.startswith(".") or not path.is_dir():
            continue
        require_real_directory(path, "Change directory")
        if path.name == "archive":
            if not include_archive:
                continue
            for archived in sorted(path.iterdir()):
                if archived.name.startswith(".") or not archived.is_dir():
                    continue
                require_real_directory(archived, "Archived change directory")
                proposal = archived / "proposal.md"
                if proposal.is_file():
                    proposals.append(proposal)
                elif debt is not None:
                    debt.append({"path": proposal.relative_to(root).as_posix(), "message": f"Historical proposal missing: {archived.name}"})
                else:
                    raise FlowError(f"Historical proposal missing: {archived.name}")
            continue
        proposal = path / "proposal.md"
        if proposal.is_file():
            proposals.append(proposal)
    catalog: list[Change] = []
    for proposal in proposals:
        if path_is_linklike(proposal):
            raise FlowError(f"Refusing redirected proposal: {proposal}")
        try:
            _, metadata = read_metadata(proposal)
            if not isinstance(metadata.get("id"), str) or not REQ_ID_RE.fullmatch(metadata["id"]):
                raise FlowError(f"Missing or invalid requirement identity: {proposal}")
        except FlowError as exc:
            if debt is None or proposal.parent.parent.name != "archive":
                raise
            debt.append({"path": proposal.relative_to(root).as_posix(), "message": str(exc)})
            continue
        catalog.append(Change(proposal.parent, proposal, metadata))
    by_id: dict[str, list[Change]] = {}
    for change in catalog:
        identifier = change.metadata.get("id")
        if isinstance(identifier, str) and identifier.strip():
            by_id.setdefault(identifier, []).append(change)
    duplicates = {
        identifier: matches
        for identifier, matches in by_id.items()
        if len(matches) > 1
    }
    if duplicates:
        details = "; ".join(
            f"{identifier}: {', '.join(item.proposal.relative_to(root).as_posix() for item in matches)}"
            for identifier, matches in sorted(duplicates.items())
        )
        raise FlowError(f"Duplicate requirement IDs in change catalog: {details}")
    if include_archive:
        return catalog
    return [item for item in catalog if item.path.parent.name != "archive"]


def _archive_name_matches(name: str, identifier: str) -> bool:
    return name == identifier or name.endswith("-" + identifier) or f"-{identifier}-" in name


def find_change(root: Path, identifier: str, active_only: bool = False) -> Change | None:
    matches = []
    debt: list[dict[str, str]] = []
    for change in scan_changes(root, include_archive=not active_only, debt=debt):
        if identifier in {
            change.path.name,
            str(change.metadata.get("slug", "")),
            str(change.metadata.get("id", "")),
        }:
            matches.append(change)
    if any(_archive_name_matches(Path(row["path"]).parent.name, identifier) for row in debt):
        raise FlowError(f"Cannot resolve identity of the relevant legacy archive for {identifier}")
    if len(matches) > 1:
        raise FlowError(f"Change identifier is ambiguous: {identifier}")
    return matches[0] if matches else None


def allocate_requirement_id(root: Path, timestamp: str) -> str:
    year = dt.datetime.fromisoformat(timestamp).year
    maximum = 0
    seen: set[str] = set()
    debt: list[dict[str, str]] = []
    for change in scan_changes(root, debt=debt):
        identifier = change.metadata.get("id")
        if not isinstance(identifier, str):
            continue
        if identifier in seen:
            raise FlowError(f"Duplicate requirement ID already exists: {identifier}")
        seen.add(identifier)
        match = REQ_ID_RE.fullmatch(identifier)
        if match and match.group(2).isdigit() and int(match.group(1)) == year:
            maximum = max(maximum, int(match.group(2)))
    if debt:
        # Never guess the next sequential ID from an incomplete historical catalog.
        return f"REQ-{year}-u{uuid.uuid4().hex}"
    return f"REQ-{year}-{maximum + 1:03d}"


def lifecycle_metadata(
    requirement_id: str,
    slug: str,
    title: str,
    complexity: str,
    risk_level: str,
    risk_drivers: list[str],
    retention: str,
    timestamp: str,
    approved: bool,
    domains: list[str],
) -> dict[str, Any]:
    status = "accepted" if approved else "intake"
    approval = {"kind": "request-record", "ref": f"openspec/changes/{slug}/request.md"} if approved else None
    return {
        "schema_version": CHANGE_SCHEMA,
        "id": requirement_id,
        "type": "requirement",
        "title": title,
        "status": status,
        "owners": [],
        "origin": {"kind": "request", "ref": f"openspec/changes/{slug}/request.md"} if approved else None,
        "approval": approval,
        "sources": [],
        "update_when": ["Scope, acceptance, risk, implementation, evidence, or documentation disposition changes"],
        "relations": [],
        "dependencies": [],
        "acceptance": [{"id": "AC-1", "text": "TODO: state an observable result", "status": "pending", "evidence": []}],
        "evidence": [],
        "affected_code": [],
        "affected_docs": [],
        "open_questions": [],
        "documentation_disposition": "pending",
        "no_doc_change_scope": [],
        "no_doc_change_reason": None,
        "slug": slug,
        "complexity": complexity,
        "risk": {"level": risk_level, "drivers": risk_drivers},
        "retention": retention,
        "domains": domains,
        "spec_baselines": {},
        "ephemeral_artifacts": [],
        "created_at": timestamp,
        "updated_at": timestamp,
        "status_changed_at": timestamp,
        "completed_at": None,
        "archived_at": None,
        "status_history": [{"status": status, "at": timestamp, "reason": "Change created"}],
        "verified_at": None,
        "verified_against": None,
    }


def proposal_text(metadata: dict[str, Any]) -> str:
    identifier = metadata["id"]
    title = metadata["title"]
    text = f"""{metadata_comment(metadata)}

# {identifier}: {title}

## Need

- TODO: explain the problem, affected users, and desired outcome.

## Scope

### In scope

- TODO

### Out of scope

- TODO

## Acceptance Criteria

<!-- dev-spec-flow:acceptance -->
<!-- /dev-spec-flow:acceptance -->

## Documentation Disposition

- Result: pending
- Affected docs: not recorded

## History

- {metadata['created_at']} - Change created.
"""
    return render_acceptance(text, metadata["acceptance"])


def render_acceptance(text: str, acceptance: list[dict[str, Any]]) -> str:
    """Render only the owned block. Older proposals keep their authored text."""
    start = "<!-- dev-spec-flow:acceptance -->"
    end = "<!-- /dev-spec-flow:acceptance -->"
    lines = text.splitlines(keepends=True)
    markers = [
        (index, line.strip()) for index, (line, fenced) in enumerate(zip(lines, _fence_flags(lines)))
        if not fenced and line.strip() in (start, end)
    ]
    if not markers:
        return text
    if [marker for _, marker in markers] != [start, end]:
        raise FlowError("Invalid generated proposal acceptance block")
    newline = "\r\n" if "\r\n" in text else "\n"
    rows = []
    for item in acceptance:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise FlowError("Each acceptance criterion needs observable text")
        checked = "x" if item.get("status") in {"passed", "not_applicable"} else " "
        description = " ".join(item["text"].splitlines())
        rows.append(f"- [{checked}] `{item['id']}` - {description}{newline}")
    lines[markers[0][0] + 1:markers[1][0]] = rows
    return "".join(lines)


def tasks_text(
    requirement_id: str,
    slug: str,
    title: str,
    timestamp: str,
    domains: list[str],
    existing_behaviors: Sequence[str] = (),
    *, acceptance_ids: Sequence[str] = ("AC-1",),
) -> str:
    behavior_ids = list(existing_behaviors) or [
        f"BR-{re.sub(r'[^a-z0-9]+', '-', domain.lower()).strip('-') or 'domain'}-001"
        for domain in domains
    ]
    metadata = {
        "schema_version": 1,
        "id": f"PLAN-{requirement_id}",
        "type": "exec-plan",
        "title": f"Implement {title}",
        "status": "draft",
        "owners": [],
        "sources": [f"openspec/changes/{slug}/**"],
        "update_when": ["Implementation progress, discoveries, recovery, or verification changes"],
        "relations": [{"type": "implements", "target": requirement_id}],
        "cancellations": [],
        "evidence": [],
        "affected_docs": [],
        "verified_at": None,
        "verified_against": None,
    }
    plan_rows = "\n".join(f"| {identifier} | inspection | TODO |" for identifier in acceptance_ids)
    return f"""{metadata_comment(metadata)}

# {metadata['id']}: {metadata['title']}

Resume an `in_progress` task first. Otherwise select the highest-priority task whose dependencies are completed.

| ID | Priority | Status | Depends on | Implements | Task |
|---|---:|---|---|---|---|
| `T-001` | 1 | pending | - | {', '.join([*acceptance_ids, *behavior_ids])} | Refine the approved plan |

## Evidence plan

| Acceptance | Methods | Expected evidence |
|---|---|---|
{plan_rows}

## Progress

- {timestamp} - Plan created.

## Recovery

- Safe resume: use the task selection rule above.
"""


def verification_text(
    requirement_id: str,
    slug: str,
    title: str,
    timestamp: str,
    domains: list[str],
    risk_drivers: list[str] | None = None,
    existing_behaviors: Sequence[str] = (),
    *, acceptance_ids: Sequence[str] = ("AC-1",),
) -> str:
    validates = list(existing_behaviors)
    for domain in ([] if existing_behaviors else domains):
        prefix = re.sub(r"[^a-z0-9]+", "-", domain.lower()).strip("-") or "domain"
        validates.extend([f"BR-{prefix}-001", f"SC-{prefix}-001"])
    metadata = {
        "schema_version": 1,
        "id": f"EVID-{requirement_id}",
        "type": "evidence",
        "title": f"Verification for {title}",
        "status": "active",
        "owners": [],
        "sources": [f"openspec/changes/{slug}/**"],
        "update_when": ["Acceptance evidence or unresolved findings change"],
        "relations": [{"type": "validates", "target": requirement_id}],
        "acceptance": [{
            "id": identifier, "status": "pending", "validates": [identifier, *validates] if index == 0 else [identifier],
            "methods": [], "evidence": [], "reason": None, "authority": None,
        } for index, identifier in enumerate(acceptance_ids)],
        "evidence": [],
        "documentation_checks": [],
        "reviews": [
            {"charter": "integrated", "status": "pending", "evidence": []},
            *[
                {"charter": REQUIRED_RISK_REVIEWS[driver], "status": "pending", "evidence": []}
                for driver in dict.fromkeys(risk_drivers or [])
                if driver in REQUIRED_RISK_REVIEWS
            ],
        ],
        "unresolved_findings": [],
        "verified_at": None,
        "verified_against": None,
        "created_at": timestamp,
        "updated_at": timestamp,
        "completed_at": None,
    }
    return f"""{metadata_comment(metadata)}

# {metadata['id']}: {metadata['title']}

## Acceptance Evidence

Mirror every proposal acceptance ID in metadata. Use `passed`, `failed`, `waived`, `deferred`, or `pending` as `status`.

## Commands And Observations

- None recorded.

## Review Summary

- Unresolved findings: none recorded.

## Documentation Disposition

- Result: pending
- Current specs merged: no
- Current system or product docs reviewed: not recorded
- docs-architect checks, when integrated: not recorded

## Completion Record

- Verified revision: not recorded
- Verification completed at: not recorded
- Close planning: not run
- Close result: pending
- Close completed at: not recorded
- Archive location: pending
- Post-close archive validation: not run
"""


def delta_template(domain: str) -> str:
    prefix = re.sub(r"[^a-z0-9]+", "-", domain.lower()).strip("-") or "domain"
    return f"""# Delta Spec: {domain}

## ADDED Requirements

### Requirement `BR-{prefix}-001`: TODO behavior
The system SHALL describe an observable behavior.

#### Scenario `SC-{prefix}-001`: TODO example
- **WHEN** an observable event occurs
- **THEN** the specified result occurs
"""


def current_clauses(root: Path, domain: str) -> dict[str, Clause]:
    path = current_spec_path(root, domain)
    if not path.is_file():
        raise FlowError(f"Missing current spec for domain {domain}")
    clauses, _ = parse_clauses(path.read_text(encoding="utf-8"), str(path))
    return {clause.clause_id: clause for clause in clauses}


def clause_body_digest(clause: Clause) -> str:
    # The heading has a separately validated ID/title and may be renamed later.
    return sha256_bytes(clause.text.partition("\n")[2].encode())


def capture_existing_behaviors(
    root: Path, domains: Sequence[str], identifiers: Sequence[str]
) -> dict[str, dict[str, str]]:
    references: dict[str, dict[str, str]] = {}
    for domain in domains:
        clauses = current_clauses(root, domain)
        for identifier in identifiers:
            if identifier not in clauses:
                continue
            if identifier in references:
                raise FlowError(f"Ambiguous existing behavior across domains: {identifier}")
            clause = clauses[identifier]
            references[identifier] = {
                "domain": domain, "title": clause.title, "body_sha256": clause_body_digest(clause),
            }
    missing = set(identifiers) - set(references)
    if missing:
        raise FlowError(f"Unknown existing behavior in declared domains: {', '.join(sorted(missing))}")
    return references


def run_new(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with lifecycle_write_lock(root):
        return create_change(root, args)


def create_change(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    slug = args.slug
    if not SLUG_RE.fullmatch(slug) or slug == "archive" or not safe_relative(slug):
        raise FlowError("slug must be lower-case kebab-case")
    if find_change(root, slug) is not None:
        raise FlowError(f"Change already exists: {slug}")
    domains = list(dict.fromkeys(args.domain or []))
    if not domains or any(not SLUG_RE.fullmatch(domain) for domain in domains):
        raise FlowError("At least one lower-case kebab-case --domain is required")
    timestamp = now_iso()
    identifier = allocate_requirement_id(root, timestamp)
    metadata = lifecycle_metadata(
        identifier, slug, args.title, args.complexity, args.risk_level,
        list(dict.fromkeys(args.risk_driver or [])), args.retention, timestamp,
        args.approved, domains,
    )
    descriptions = getattr(args, "acceptance", None)
    if descriptions:
        if any(not value.strip() or len(value.strip().splitlines()) != 1 for value in descriptions):
            raise FlowError("--acceptance requires one non-empty line per criterion")
        metadata["acceptance"] = [
            {"id": f"AC-{index}", "text": value.strip(), "status": "pending", "evidence": []}
            for index, value in enumerate(descriptions, 1)
        ]
    acceptance_ids = [item["id"] for item in metadata["acceptance"]]
    existing_ids = list(dict.fromkeys(getattr(args, "existing_behavior", None) or []))
    if existing_ids:
        metadata["existing_behaviors"] = capture_existing_behaviors(root, domains, existing_ids)
    if getattr(args, "no_tasks", False):
        metadata["task_plan"] = "omitted"
    for domain in ([] if existing_ids else domains):
        current = current_spec_path(root, domain)
        metadata["spec_baselines"][domain] = sha256_file(current) if current.is_file() else None
    target = changes_root(root) / slug
    if target.exists():
        raise FlowError(f"Target path already exists: {target}")
    writes: dict[Path, bytes] = {
        target / "proposal.md": proposal_text(metadata).encode(),
        target / "verification.md": verification_text(
            identifier, slug, args.title, timestamp, domains,
            list(dict.fromkeys(args.risk_driver or [])), existing_ids, acceptance_ids=acceptance_ids,
        ).encode(),
    }
    if metadata.get("task_plan") != "omitted":
        writes[target / "tasks.md"] = tasks_text(
            identifier, slug, args.title, timestamp, domains, existing_ids, acceptance_ids=acceptance_ids,
        ).encode()
    for domain in ([] if existing_ids else domains):
        writes[target / "specs" / domain / "spec.md"] = delta_template(domain).encode()
    if args.approved:
        request = args.request or "User approved this change in the current request."
        writes[target / "request.md"] = (
            f"# Request record for {identifier}\n\n{request.strip()}\n"
        ).encode()
    try:
        apply_file_transaction(writes)
    except BaseException:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        raise
    return {
        "ok": True,
        "id": identifier,
        "slug": slug,
        "path": target.relative_to(root).as_posix(),
        "created_at": timestamp,
        "files": sorted(path.relative_to(root).as_posix() for path in writes),
    }, 0


def parse_clauses(text: str, source: str) -> tuple[list[Clause], list[str]]:
    malformed_headings = [
        line.strip() for line in text.splitlines()
        if re.match(r"^### Requirement\b", line) and not REQ_HEADING_RE.match(line)
    ]
    if malformed_headings:
        raise FlowError(f"{source} contains a requirement without a stable BR ID")
    matches = list(REQ_HEADING_RE.finditer(text))
    clauses: list[Clause] = []
    ids: set[str] = set()
    scenarios: list[str] = []
    section_boundaries = [match.start() for match in re.finditer(r"^##\s+", text, re.MULTILINE)]
    for index, match in enumerate(matches):
        candidates = [len(text)]
        if index + 1 < len(matches):
            candidates.append(matches[index + 1].start())
        candidates.extend(position for position in section_boundaries if position > match.start())
        end = min(candidates)
        block = text[match.start():end].strip()
        identifier = match.group("id")
        if identifier in ids:
            raise FlowError(f"Duplicate requirement ID {identifier} in {source}")
        ids.add(identifier)
        clauses.append(Clause(identifier, match.group("title").strip(), block))
        scenarios.extend(item.group("id") for item in SCENARIO_HEADING_RE.finditer(block))
    duplicates = sorted({item for item in scenarios if scenarios.count(item) > 1})
    if duplicates:
        raise FlowError(f"Duplicate scenario IDs in {source}: {', '.join(duplicates)}")
    return clauses, scenarios


def delta_section_for(position: int, sections: list[re.Match[str]]) -> str | None:
    current = None
    for match in sections:
        if match.start() >= position:
            break
        current = match.group(1)
    return current


def parse_delta(path: Path) -> Delta:
    text = path.read_text(encoding="utf-8")
    sections = list(DELTA_SECTION_RE.finditer(text))
    if not sections:
        raise FlowError(f"Delta has no ADDED/MODIFIED/REMOVED/RENAMED section: {path}")
    clauses, scenarios = parse_clauses(text, path.as_posix())
    grouped: dict[str, list[Clause]] = {name: [] for name in ("ADDED", "MODIFIED", "REMOVED")}
    for clause in clauses:
        position = text.find(clause.text)
        section = delta_section_for(position, sections)
        if section not in grouped:
            raise FlowError(f"Requirement {clause.clause_id} is not in a clause-bearing delta section")
        grouped[section].append(clause)
        if section in {"ADDED", "MODIFIED"} and not SCENARIO_HEADING_RE.search(clause.text):
            raise FlowError(f"{section} requirement {clause.clause_id} needs a stable SC scenario")
        if section == "REMOVED" and (
            not re.search(r"^\*\*Reason\*\*:\s*\S", clause.text, re.MULTILINE)
            or not re.search(r"^\*\*Migration\*\*:\s*\S", clause.text, re.MULTILINE)
        ):
            raise FlowError(f"REMOVED requirement {clause.clause_id} needs Reason and Migration")
    all_ids = [clause.clause_id for values in grouped.values() for clause in values]
    duplicates = sorted({item for item in all_ids if all_ids.count(item) > 1})
    if duplicates:
        raise FlowError(f"Requirement appears in multiple delta operations: {', '.join(duplicates)}")
    renamed: list[tuple[str, str, str]] = []
    for index, section in enumerate(sections):
        if section.group(1) != "RENAMED":
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        body = text[section.end():end]
        pairs = re.findall(
            r"^-\s*FROM:\s*`(BR-[A-Za-z0-9-]+)`\s+(.+?)\s*$\s*^-\s*TO:\s*`(BR-[A-Za-z0-9-]+)`\s+(.+?)\s*$",
            body,
            re.MULTILINE,
        )
        meaningful = [line for line in body.splitlines() if line.strip() and not line.lstrip().startswith(">")] 
        if meaningful and len(pairs) * 2 != len(meaningful):
            raise FlowError(f"Invalid RENAMED syntax in {path}")
        for old_id, old_title, new_id, new_title in pairs:
            if old_id != new_id:
                raise FlowError("RENAMED keeps the same stable BR ID")
            renamed.append((old_id, old_title.strip(), new_title.strip()))
    rename_ids = [item[0] for item in renamed]
    if len(rename_ids) != len(set(rename_ids)) or set(rename_ids) & set(all_ids):
        raise FlowError(f"Ambiguous rename operation in {path}")
    if not all_ids and not renamed:
        raise FlowError(f"Delta contains no requirement operation: {path}")
    return Delta(grouped["ADDED"], grouped["MODIFIED"], grouped["REMOVED"], renamed, scenarios)


def validate_proposal(change: Change) -> list[str]:
    metadata = change.metadata
    errors: list[str] = []
    for key in ("id", "type", "title", "status", "slug", "complexity", "risk", "retention", "status_history"):
        if key not in metadata:
            errors.append(f"proposal metadata is missing {key}")
    if metadata.get("type") != "requirement":
        errors.append("proposal type must be requirement")
    if metadata.get("status") not in REQUIREMENT_STATES:
        errors.append("proposal has an unsupported requirement status")
    if not isinstance(metadata.get("id"), str) or not REQ_ID_RE.fullmatch(metadata.get("id", "")):
        errors.append("proposal id must use a sequential or UUID-backed REQ identity")
    if metadata.get("slug") != change.path.name and change.path.parent.name != "archive":
        errors.append("proposal slug must match its active directory")
    if metadata.get("complexity") not in COMPLEXITIES:
        errors.append("unsupported complexity")
    if metadata.get("task_plan", "required") not in ("omitted", "required"):
        errors.append("task_plan must be required or omitted")
    if metadata.get("task_plan") == "omitted" and (change.path / "tasks.md").exists():
        errors.append("task_plan is omitted but tasks.md exists; restore required task planning to use it")
    risk = metadata.get("risk")
    if not isinstance(risk, dict) or risk.get("level") not in RISK_LEVELS or not isinstance(risk.get("drivers", []), list):
        errors.append("risk must contain an allowed level and drivers array")
    if metadata.get("retention") not in RETENTIONS:
        errors.append("retention must be minimal, summary, or compliance")
    disposition = metadata.get("documentation_disposition")
    if not isinstance(disposition, str) or disposition not in DOCUMENTATION_DISPOSITIONS:
        errors.append(
            "documentation_disposition must be pending, updated, or no_change_required"
        )
    if metadata.get("status") in APPROVED_REQUIREMENT_STATES:
        root = repository_root_for_change(change)
        if not authority_resolves(metadata.get("approval"), root):
            errors.append("accepted or later proposal status needs resolvable approval authority")
    timestamps: dict[str, dt.datetime] = {}
    for key in REQUIRED_TIMES:
        value = metadata.get(key)
        if not valid_iso(value):
            errors.append(f"{key} must be an ISO 8601 timestamp")
        else:
            timestamps[key] = parse_iso(value)
    if len(timestamps) == len(REQUIRED_TIMES) and not (
        timestamps["created_at"]
        <= timestamps["status_changed_at"]
        <= timestamps["updated_at"]
    ):
        errors.append("lifecycle timestamps must satisfy created_at <= status_changed_at <= updated_at")
    optional_times: dict[str, dt.datetime] = {}
    for key in ("completed_at", "archived_at"):
        if metadata.get(key) is not None and not valid_iso(metadata.get(key)):
            errors.append(f"{key} must be null or ISO 8601")
        elif metadata.get(key) is not None:
            optional_times[key] = parse_iso(metadata[key])
    if "archived_at" in optional_times and "completed_at" not in optional_times:
        errors.append("archived_at requires completed_at")
    if "completed_at" in optional_times and "created_at" in timestamps and (
        optional_times["completed_at"] < timestamps["created_at"]
        or optional_times["completed_at"] > timestamps.get("updated_at", optional_times["completed_at"])
    ):
        errors.append("completed_at must be between created_at and updated_at")
    if "archived_at" in optional_times and (
        optional_times["archived_at"] < optional_times["completed_at"]
        or optional_times["archived_at"] > timestamps.get("updated_at", optional_times["archived_at"])
    ):
        errors.append("archived_at must be between completed_at and updated_at")
    history = metadata.get("status_history")
    if not isinstance(history, list) or not history:
        errors.append("status_history must be a non-empty array")
    else:
        previous: dt.datetime | None = None
        for entry in history:
            if not isinstance(entry, dict) or not isinstance(entry.get("status"), str) or not valid_iso(entry.get("at")):
                errors.append("each status_history entry needs status and ISO timestamp")
                continue
            current = parse_iso(entry["at"])
            if previous and current < previous:
                errors.append("status_history must be chronological")
            if "created_at" in timestamps and current < timestamps["created_at"]:
                errors.append("status_history cannot predate created_at")
            if "updated_at" in timestamps and current > timestamps["updated_at"]:
                errors.append("status_history cannot be newer than updated_at")
            previous = current
        if history and isinstance(history[-1], dict) and history[-1].get("status") != metadata.get("status"):
            errors.append("latest status_history state must equal proposal status")
        if (
            history
            and isinstance(history[-1], dict)
            and valid_iso(history[-1].get("at"))
            and "status_changed_at" in timestamps
            and parse_iso(history[-1]["at"]) != timestamps["status_changed_at"]
        ):
            errors.append("status_changed_at must equal the latest status_history timestamp")
    acceptance = metadata.get("acceptance", [])
    if not isinstance(acceptance, list):
        errors.append("acceptance must be an array")
    elif not acceptance:
        errors.append("proposal needs at least one acceptance item")
    else:
        ids = []
        for item in acceptance:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item.get("text"):
                errors.append("each acceptance item needs id and text")
                continue
            ids.append(item["id"])
            if item.get("status") not in PROPOSAL_ACCEPTANCE_STATES:
                errors.append(f"invalid proposal acceptance status for {item['id']}")
        if len(ids) != len(set(ids)):
            errors.append("proposal acceptance IDs must be unique")
    ephemeral = metadata.get("ephemeral_artifacts", [])
    if not isinstance(ephemeral, list) or any(not isinstance(item, str) or not safe_relative(item) for item in ephemeral):
        errors.append("ephemeral_artifacts must contain safe relative paths")
    return errors


def task_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FlowError(f"Missing task plan: {path}")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    def cells_for(line: str) -> list[str] | None:
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            return None
        return [cell.strip().strip("`") for cell in stripped[1:-1].split("|")]

    expected_header = ["id", "priority", "status", "depends on", "implements", "task"]
    headers = [
        index for index, line in enumerate(lines)
        if (cells := cells_for(line)) is not None
        and [cell.lower() for cell in cells] == expected_header
    ]
    if len(headers) != 1:
        raise FlowError(f"Task plan must contain exactly one six-column task table: {path}")
    header = headers[0]
    if header + 1 >= len(lines):
        raise FlowError("Task table is missing its separator row")
    separators = cells_for(lines[header + 1])
    if (
        separators is None
        or len(separators) != len(expected_header)
        or any(re.fullmatch(r":?-{3,}:?", cell) is None for cell in separators)
    ):
        raise FlowError("Task table has an invalid separator row")

    rows = []
    index = header + 2
    while index < len(lines) and lines[index].lstrip().startswith("|"):
        cells = cells_for(lines[index])
        if cells is None or len(cells) != len(expected_header):
            raise FlowError(f"Malformed task table row at line {index + 1}")
        identifier = cells[0]
        if not TASK_ID_RE.fullmatch(identifier):
            raise FlowError(f"Task IDs must use change-local T-NNN form: {identifier}")
        dependencies = [] if cells[3] in {"", "-"} else [item.strip().strip("`") for item in cells[3].split(",")]
        implements = (
            [] if cells[4] in {"", "-"}
            else [item.strip().strip("`") for item in cells[4].split(",")]
        )
        rows.append({
            "id": identifier, "priority": cells[1], "status": cells[2].lower(),
            "dependencies": dependencies, "implements": implements,
        })
        index += 1
    if not rows:
        raise FlowError(f"No stable task rows found in {path}")
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise FlowError("Task IDs must be unique")
    invalid_states = [row for row in rows if row["status"] not in TASK_STATES]
    if invalid_states:
        raise FlowError(
            "Unsupported machine task state: "
            + ", ".join(f"{row['id']}={row['status']}" for row in invalid_states)
        )
    known = set(ids)
    for row in rows:
        missing = set(row["dependencies"]) - known
        if missing:
            raise FlowError(f"Task {row['id']} has missing dependencies: {', '.join(sorted(missing))}")
    visiting: set[str] = set()
    visited: set[str] = set()
    graph = {row["id"]: row["dependencies"] for row in rows}
    def visit(identifier: str) -> None:
        if identifier in visiting:
            raise FlowError("Task dependency graph contains a cycle")
        if identifier in visited:
            return
        visiting.add(identifier)
        for dependency in graph[identifier]:
            visit(dependency)
        visiting.remove(identifier)
        visited.add(identifier)
    for identifier in graph:
        visit(identifier)
    return rows


def verification_state(change: Change) -> tuple[dict[str, Any], list[str]]:
    path = change.path / "verification.md"
    if not path.is_file():
        raise FlowError(f"Missing verification manifest: {path}")
    _, metadata = read_metadata(path)
    root = repository_root_for_change(change)
    errors: list[str] = []
    if metadata.get("type") != "evidence":
        errors.append("verification metadata type must be evidence")
    if metadata.get("status") not in {"draft", "active", "completed"}:
        errors.append("verification status must be draft, active, or completed")
    top_evidence = metadata.get("evidence", [])
    if not isinstance(top_evidence, list):
        errors.append("verification evidence must be an array")
    elif any(not valid_evidence_item(item, root) for item in top_evidence):
        errors.append("verification has invalid or unresolved top-level evidence")
    items = metadata.get("acceptance", [])
    if not isinstance(items, list):
        errors.append("verification acceptance must be an array")
        items = []
    ids: list[str] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            errors.append("each verification acceptance item needs an id")
            continue
        identifier = item["id"]
        ids.append(identifier)
        validates = item.get("validates", [])
        if (
            not isinstance(validates, list)
            or any(not isinstance(target, str) or not target.strip() for target in validates)
        ):
            errors.append(f"acceptance {identifier} validates must be an array of stable IDs")
        result = item.get("status", item.get("result"))
        if result not in EVIDENCE_RESULTS:
            errors.append(f"invalid evidence result for {identifier}")
        evidence = item.get("evidence", [])
        if not isinstance(evidence, list):
            errors.append(f"evidence for {identifier} must be an array")
            evidence = []
        elif any(not valid_evidence_item(evidence_item, root) for evidence_item in evidence):
            errors.append(f"acceptance {identifier} has invalid or unresolved evidence")
        methods = item.get("methods", [])
        if not isinstance(methods, list) or any(method not in EVIDENCE_METHODS for method in methods):
            errors.append(f"acceptance {identifier} has invalid evidence methods")
        elif result in {"passed", "waived"} and not methods:
            errors.append(f"completed acceptance {identifier} needs an evidence method")
        if result == "passed" and not evidence:
            errors.append(f"passed acceptance {identifier} needs evidence")
        if result == "waived" and (
            not evidence
            or not isinstance(item.get("reason"), str) or not item["reason"].strip()
            or not authority_resolves(item.get("authority"), root)
        ):
            errors.append(f"waived acceptance {identifier} needs evidence, reason, and resolvable authority")
    if len(ids) != len(set(ids)):
        errors.append("verification acceptance IDs must be unique")
    if "unresolved_findings" not in metadata:
        errors.append("verification metadata must declare unresolved_findings")
    unresolved = metadata.get("unresolved_findings", [])
    if not isinstance(unresolved, list):
        errors.append("unresolved_findings must be an array")
    documentation_checks = metadata.get("documentation_checks", [])
    if not isinstance(documentation_checks, list):
        errors.append("documentation_checks must be an array")
    elif any(not valid_evidence_item(item, root) for item in documentation_checks):
        errors.append("documentation_checks has invalid or unresolved evidence")
    reviews = metadata.get("reviews", [])
    if not isinstance(reviews, list) or not reviews:
        errors.append("verification metadata must declare at least one structured review")
    else:
        charters: list[str] = []
        for review in reviews:
            if (
                not isinstance(review, dict)
                or not isinstance(review.get("charter"), str)
                or not review["charter"].strip()
            ):
                errors.append("each review needs a non-empty charter")
                continue
            charter = review["charter"].strip()
            charters.append(charter)
            if review.get("status") not in REVIEW_STATES:
                errors.append(f"review {charter} has an invalid status")
            evidence = review.get("evidence", [])
            if not isinstance(evidence, list) or any(
                not valid_evidence_item(item, root) for item in evidence
            ):
                errors.append(f"review {charter} has invalid or unresolved evidence")
            elif review.get("status") == "passed" and not evidence:
                errors.append(f"passed review {charter} needs evidence")
        if len(charters) != len(set(charters)):
            errors.append("review charters must be unique")
    state = None
    seen_receipts = set()
    for item in observation_items(metadata):
        try:
            key = (item.get("ref"), item.get("sha256"))
            if key in seen_receipts:
                continue
            seen_receipts.add(key)
            receipt = observation_receipt(item, root, change)
            if receipt.get("exit_code") != 0:
                errors.append(f"Command observation did not pass: {item['ref']}")
            if change.path.parent.name != "archive":
                if state is None:
                    state = command_input_state(root, change)
                if receipt.get("inputs") != state:
                    errors.append(f"Command observation has stale inputs: {item['ref']}")
        except (FlowError, TypeError, OSError) as exc:
            errors.append(str(exc))
    return metadata, errors


def pattern_has_match(root: Path, pattern: str) -> bool:
    if not safe_relative(pattern):
        return False
    if any(character in pattern for character in "*?["):
        try:
            return any(True for _ in root.glob(normalize_relative(pattern)))
        except (OSError, ValueError):
            return False
    try:
        return within(root, pattern).exists()
    except FlowError:
        return False


def patterns_overlap(left: str, right: str) -> bool:
    left = normalize_relative(left)
    right = normalize_relative(right)
    return (
        left == right
        or fnmatch.fnmatchcase(left, right)
        or fnmatch.fnmatchcase(right, left)
    )


def documentation_policy(root: Path) -> str:
    config = root / ".docs-architect.json"
    if not config.exists():
        return "standalone"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
        policy = data.get("change_policy", "strict") if isinstance(data, dict) else None
    except (OSError, ValueError) as exc:
        raise FlowError(f"Cannot read documentation policy: {exc}") from exc
    if policy not in ("strict", "scoped"):
        raise FlowError("Unknown docs-architect change_policy; expected strict or scoped")
    return policy


def scoped_docs_capture(item: Any, root: Path, change: Change) -> bool:
    if not isinstance(item, dict) or item.get("operation") != "assess" or item.get("kind") not in {"command", "log"}:
        return False
    data = _read_local_json_capture(item, root, change)
    if not data or data.get("kind") != "docs-architect.assessment.v1" or data.get("can_close_docs") is not True:
        return False
    if data.get("decision") not in ("continue", "continue_with_debt") or data.get("unknown") != [] or data.get("blocking") != []:
        return False
    paths = data.get("changed_files")
    base = data.get("base_revision")
    if not isinstance(paths, list) or not all(isinstance(p, str) and safe_relative(p) for p in paths):
        return False
    if not immutable_git_commit_resolves(root, base):
        return False
    # Use the same (merge-)base as assess, including committed changes on a feature branch.
    digests = data.get("file_digests")
    if not isinstance(digests, dict) or set(digests) != set(paths) or not all(
        v is None or (isinstance(v, str) and SHA256_RE.fullmatch(v)) for v in digests.values()
    ):
        return False
    # An archived receipt is a historical observation, not a claim about today's tree.
    if change.path.parent.name == "archive":
        return True
    head = git_head_oid(root)
    working = git_changed_paths(root, head) if head else None
    if working is None or subprocess.run(["git", "merge-base", "--is-ancestor", base, head], cwd=root,
                                         capture_output=True).returncode:
        return False
    delta = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"], cwd=root, capture_output=True)
    if delta.returncode:
        return False
    observed = set(working) | set(filter(None, delta.stdout.decode("utf-8").split("\0")))
    prefix = change.path.relative_to(root).as_posix()
    recording = {item["ref"], prefix + "/verification.md"}
    if not (observed - recording) <= set(paths):
        return False
    for name in set(paths) - recording:
        try:
            path = within(root, name)
            if (sha256_file(path) if path.is_file() else None) != digests[name]:
                return False
        except (FlowError, OSError):
            return False
    return True


def development_routing(root: Path, docs_policy: str) -> str:
    """Keep existing project defaults until the project selects its routing policy."""
    path = within(root, ".dev-spec-flow.json")
    if not path.exists():
        return "managed" if docs_policy == "strict" else "risk-based"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise FlowError(f"Cannot read {path.name}: {exc}") from exc
    if not isinstance(config, dict) or set(config) != {"routing"} or config["routing"] not in ("managed", "risk-based"):
        raise FlowError(f'{path.name} expects {{"routing": "risk-based"}} or {{"routing": "managed"}}')
    return config["routing"]


def run_route(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Select an evidence path without creating governance files or granting approval."""
    policy = documentation_policy(root)
    routing = development_routing(root, policy)
    active = getattr(args, "change", None)
    if active and not find_change(root, active, active_only=True):
        raise FlowError(f"Active change not found: {active}")
    if args.intent == "research":
        route = "research"
    elif (not active and routing == "risk-based" and args.intent in {"repair", "internal", "copy"}
          and args.risk_level == "low" and not args.risk_driver and args.complexity != "large"):
        handoff = getattr(args, "handoff", None)
        if handoff is None:
            handoff = args.complexity == "medium"
        route = "handoff" if handoff else "direct"
    else:
        route = "managed"
    steps = {"research": ["Investigate and report; do not start implementation."],
             "direct": ["Resume any existing change for this intent; otherwise implement the scoped fix.",
                        "Run targeted behavioral verification and report the observed result."],
             "handoff": ["Use one existing issue, PR, or note for intent, acceptance, next step and evidence.",
                         "Implement, verify and update the same record."],
             "managed": ["Resume or create a managed change; verify behavior and risk-specific boundaries before close."]}
    return {"ok": True, "route": route, "policy": policy, "routing": routing,
            "change": active, "steps": steps[route], "writes": []}, 0


def validate_documentation_readiness(
    root: Path, change: Change, verification: dict[str, Any]
) -> list[str]:
    errors: list[str] = []
    # Rechecking an archive describes what was certified then, not today's policy.
    policy = (change.metadata.get("docs_policy_at_close") if change.path.parent.name == "archive" else None)
    if policy is None:
        policy = documentation_policy(root)
    elif policy not in ("standalone", "strict", "scoped"):
        return ["Unknown documentation policy in archived change"]
    docs_architect_enabled = policy != "standalone"
    checks = verification.get("documentation_checks", [])
    if not isinstance(checks, list):
        checks = []
    risk = change.metadata.get("risk")
    if (policy == "scoped" and isinstance(risk, dict) and risk.get("level") in ("low", "medium")
            and not all(any(docs_architect_capture(item, root, change, op) for item in checks)
                        for op in DOCS_OPERATIONS)):
        if not any(scoped_docs_capture(item, root, change) for item in checks):
            errors.append("scoped integration needs a successful assess capture covering the current change")
    elif docs_architect_enabled:
        for operation in sorted(DOCS_OPERATIONS):
            if not any(docs_architect_capture(item, root, change, operation) for item in checks):
                errors.append(f"docs-architect integration needs a successful captured {operation} result")
    disposition = change.metadata.get("documentation_disposition")
    affected_docs = change.metadata.get("affected_docs", [])
    if disposition == "updated":
        if not isinstance(affected_docs, list) or not affected_docs:
            errors.append("updated documentation disposition needs affected_docs")
            affected_docs = []
        governed: list[dict[str, Any]] = []
        for relative in affected_docs:
            if not isinstance(relative, str) or not safe_relative(relative):
                errors.append(f"unsafe affected documentation path: {relative!r}")
                continue
            try:
                path = within(root, relative)
            except FlowError as exc:
                errors.append(str(exc))
                continue
            if not path.is_file():
                errors.append(f"affected documentation does not exist: {relative}")
                continue
            try:
                _, metadata = read_metadata(path)
            except FlowError:
                continue
            if metadata.get("status") == "active" and (metadata.get("type") == "system-doc" or (
                policy == "scoped" and metadata.get("type") == "product-spec"
            )):
                governed.append(metadata)
        requirement_id = change.metadata.get("id")
        affected_code = change.metadata.get("affected_code", [])
        qualifying = False
        for metadata in governed:
            relations = metadata.get("relations", [])
            sources = metadata.get("sources", [])
            documents_requirement = isinstance(relations, list) and any(
                isinstance(relation, dict)
                and relation.get("type") == "documents"
                and relation.get("target") == requirement_id
                for relation in relations
            )
            source_overlap = (
                isinstance(sources, list)
                and isinstance(affected_code, list)
                and any(
                    isinstance(source, str) and isinstance(code, str)
                    and patterns_overlap(source, code)
                    for source in sources for code in affected_code
                )
            )
            qualifying = qualifying or documents_requirement or source_overlap
        if docs_architect_enabled and not qualifying:
            errors.append(
                "updated documentation disposition needs an active governed system-doc "
                "(or scoped product-spec) that documents the requirement or overlaps affected code"
            )
    elif disposition == "no_change_required":
        if affected_docs:
            errors.append("no_change_required documentation disposition needs empty affected_docs")
        scopes = change.metadata.get("no_doc_change_scope", [])
        if (
            not isinstance(scopes, list) or not scopes
            or any(not isinstance(scope, str) or not pattern_has_match(root, scope) for scope in scopes)
        ):
            errors.append("no_change_required needs a non-empty existing reviewed scope")
        reason = change.metadata.get("no_doc_change_reason")
        if (
            not isinstance(reason, str) or len(reason.strip()) < 12
            or reason.strip().lower() in {"none", "n/a", "not applicable", "todo"}
        ):
            errors.append("no_change_required needs a concrete reason")
        top = verification.get("evidence", [])
        if not isinstance(top, list) or not any(
            isinstance(item, dict)
            and item.get("kind") in {"command", "log", "document"}
            and valid_evidence_item(item, root)
            for item in top
        ):
            errors.append("no_change_required needs captured review evidence")
    else:
        errors.append(
            "documentation disposition must be updated or no_change_required before close"
        )
    return errors


def delta_files(change: Change) -> list[Path]:
    base = change.path / "specs"
    return sorted(base.glob("**/spec.md")) if base.is_dir() else []


def validate_existing_behaviors(root: Path, change: Change, *, archived: bool = False) -> set[str]:
    """Validate read-only links to the product contract, including later archived evolution."""
    if "existing_behaviors" not in change.metadata:
        return set()
    refs = change.metadata["existing_behaviors"]
    domains = change.metadata.get("domains")
    if not isinstance(refs, dict) or not refs or not isinstance(domains, list):
        raise FlowError("existing_behaviors needs one or more references in declared domains")
    if delta_files(change):
        raise FlowError("An existing-behavior repair cannot also contain a delta; update the proposal if the contract changed")
    by_domain: dict[str, dict[str, Clause]] = {}
    for identifier, ref in refs.items():
        if not re.fullmatch(r"BR-[A-Za-z0-9][A-Za-z0-9-]*", identifier) or not isinstance(ref, dict):
            raise FlowError(f"Invalid existing behavior: {identifier}")
        domain, title, digest = ref.get("domain"), ref.get("title"), ref.get("body_sha256")
        if (not isinstance(domain, str) or not SLUG_RE.fullmatch(domain) or domain not in domains
                or not isinstance(title, str) or not title or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest)):
            raise FlowError(f"Invalid existing behavior baseline: {identifier}")
        if domain not in by_domain:
            by_domain[domain] = current_clauses(root, domain)
        actual = by_domain[domain].get(identifier)
        if archived:
            errors = archived_clause_errors(root, change, domain, identifier, actual, title, digest)
            if errors:
                raise FlowError("; ".join(errors))
        elif actual is None or actual.title != title or clause_body_digest(actual) != digest:
            raise FlowError(f"Existing behavior changed since intake: {domain}/{identifier}; recheck the contract and evidence")
    return set(refs)


def validate_change(change: Change, readiness: bool = False) -> dict[str, Any]:
    # Re-read the proposal so callers cannot validate stale metadata after an
    # external edit (the CLI always scans fresh, but library callers may not).
    _, current_metadata = read_metadata(change.proposal)
    change = Change(change.path, change.proposal, current_metadata)
    errors = validate_proposal(change)
    warnings: list[str] = []
    deltas: dict[str, Delta] = {}
    seen_br: set[str] = set()
    seen_sc: set[str] = set()
    files = delta_files(change)
    root = repository_root_for_change(change)
    try:
        existing_behaviors = validate_existing_behaviors(root, change)
    except FlowError as exc:
        errors.append(str(exc))
        existing_behaviors = set()
    if not files and not existing_behaviors:
        errors.append("change has no delta spec files")
    for path in files:
        domain = path.relative_to(change.path / "specs").parent.as_posix()
        try:
            delta = parse_delta(path)
            deltas[domain] = delta
            identifiers = [clause.clause_id for group in (delta.added, delta.modified, delta.removed) for clause in group] + [item[0] for item in delta.renamed]
            overlap = seen_br & set(identifiers)
            if overlap:
                errors.append(f"BR IDs occur in multiple delta files: {', '.join(sorted(overlap))}")
            seen_br.update(identifiers)
            overlap_sc = seen_sc & set(delta.scenario_ids)
            if overlap_sc:
                errors.append(f"SC IDs occur in multiple delta files: {', '.join(sorted(overlap_sc))}")
            seen_sc.update(delta.scenario_ids)
        except (FlowError, OSError, UnicodeError) as exc:
            errors.append(str(exc))
    needs_tasks = change.metadata.get("task_plan") != "omitted"
    tasks = []
    tasks_metadata: dict[str, Any] = {}
    if needs_tasks:
        try:
            tasks = task_rows(change.path / "tasks.md")
            _, tasks_metadata = read_metadata(change.path / "tasks.md")
        except FlowError as exc:
            errors.append(str(exc))
    try:
        verification, verification_errors = verification_state(change)
        errors.extend(verification_errors)
    except FlowError as exc:
        errors.append(str(exc))
        verification = {}
    baselines = change.metadata.get("spec_baselines")
    if not isinstance(baselines, dict):
        warnings.append("spec_baselines is absent; concurrent spec changes cannot be detected")
        baselines = {}
    for domain in deltas:
        if domain not in baselines:
            warnings.append(f"no baseline hash recorded for domain {domain}")
            continue
        try:
            current = current_spec_path(root, domain)
        except FlowError as exc:
            errors.append(str(exc))
            continue
        actual = sha256_file(current) if current.is_file() else None
        if baselines[domain] != actual:
            errors.append(f"current spec changed since intake for domain {domain}")
    if readiness:
        for required_path in (change.proposal, change.path / "tasks.md", change.path / "verification.md"):
            if not required_path.is_file():
                continue
            required_text = required_path.read_text(encoding="utf-8")
            if required_path == change.proposal:
                required_text = render_acceptance(required_text, change.metadata.get("acceptance", []))
            if re.search(r"(?i)(?:<TODO|\bTODO\b)", required_text):
                errors.append(f"required artifact still contains TODO placeholders: {required_path.name}")
        if change.metadata.get("status") not in {"accepted", "planned", "in_progress", "verifying", "documented"}:
            errors.append("proposal is not in a closable working state")
        if change.metadata.get("open_questions"):
            errors.append("proposal has unresolved open questions")
        if any(row["status"] not in FINAL_TASK_STATES for row in tasks):
            errors.append("all task rows must be completed before close")
        cancellations = tasks_metadata.get("cancellations", [])
        if not isinstance(cancellations, list):
            errors.append("task cancellations must be an array")
            cancellations = []
        cancellation_by_id = {
            item.get("id"): item for item in cancellations
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        for row in tasks:
            if row["status"] != "cancelled":
                continue
            disposition = cancellation_by_id.get(row["id"])
            if (
                not isinstance(disposition, dict)
                or not isinstance(disposition.get("reason"), str)
                or not disposition["reason"].strip()
                or not authority_resolves(disposition.get("authority"), root)
            ):
                errors.append(
                    f"cancelled task {row['id']} needs a reason and resolvable authority"
                )
        proposal_acceptance = change.metadata.get("acceptance", [])
        expected = {item.get("id") for item in proposal_acceptance if isinstance(item, dict)}
        evidence_items = {
            item.get("id"): item for item in verification.get("acceptance", []) if isinstance(item, dict)
        }
        missing = expected - set(evidence_items)
        extra = set(evidence_items) - expected
        if missing:
            errors.append(f"acceptance IDs missing verification: {', '.join(sorted(str(item) for item in missing))}")
        if extra:
            errors.append(f"verification has unknown acceptance IDs: {', '.join(sorted(str(item) for item in extra))}")
        for identifier in sorted(expected & set(evidence_items)):
            if evidence_items[identifier].get("status", evidence_items[identifier].get("result")) not in {"passed", "waived"}:
                errors.append(f"acceptance {identifier} is not passed or waived")
            elif evidence_items[identifier].get("status", evidence_items[identifier].get("result")) == "passed":
                observations = evidence_items[identifier].get("evidence", [])
                if not any(captured_observation(item, root, change) for item in observations):
                    errors.append(f"acceptance {identifier} needs a captured observation under the change evidence directory")
        changed_behavior_ids = {
            clause.clause_id
            for delta in deltas.values()
            for clause in [*delta.added, *delta.modified, *delta.removed]
        }
        changed_behavior_ids.update(
            clause_id for delta in deltas.values() for clause_id, _, _ in delta.renamed
        )
        changed_scenario_ids = {
            scenario.group("id")
            for delta in deltas.values()
            for clause in [*delta.added, *delta.modified, *delta.removed]
            for scenario in SCENARIO_HEADING_RE.finditer(clause.text)
        }
        evidence_coverage: set[str] = set()
        for item in evidence_items.values():
            if item.get("status", item.get("result")) in {"passed", "waived"}:
                validates = item.get("validates", [])
                if isinstance(validates, list):
                    evidence_coverage.update(
                        target for target in validates if isinstance(target, str)
                    )
        missing_evidence_coverage = (
            expected | changed_behavior_ids | changed_scenario_ids | existing_behaviors
        ) - evidence_coverage
        if missing_evidence_coverage:
            errors.append(
                "acceptance evidence does not cover: "
                + ", ".join(sorted(str(item) for item in missing_evidence_coverage))
            )
        task_coverage = {
            target
            for row in tasks
            if row["status"] != "cancelled"
            for target in row.get("implements", [])
        }
        missing_task_coverage = (expected | changed_behavior_ids | existing_behaviors) - task_coverage
        if needs_tasks and missing_task_coverage:
            errors.append(
                "non-cancelled tasks do not implement: "
                + ", ".join(sorted(str(item) for item in missing_task_coverage))
            )
        if verification.get("unresolved_findings"):
            errors.append("verification has unresolved findings")
        reviews = verification.get("reviews", [])
        if not isinstance(reviews, list) or not any(
            isinstance(review, dict)
            and review.get("charter") == "integrated"
            and review.get("status") == "passed"
            for review in reviews
        ):
            errors.append("verification needs a passed integrated review")
        elif any(
            not isinstance(review, dict) or review.get("status") != "passed"
            for review in reviews
        ):
            errors.append("all registered reviews must be passed before close")
        for review in reviews:
            if isinstance(review, dict) and review.get("status") == "passed" and not any(
                captured_observation(item, root, change) for item in review.get("evidence", [])
            ):
                errors.append(f"passed {review.get('charter', '<unknown>')} review needs a captured observation")
        required_reviews = {
            REQUIRED_RISK_REVIEWS[driver]
            for driver in change.metadata.get("risk", {}).get("drivers", [])
            if driver in REQUIRED_RISK_REVIEWS
        }
        review_by_charter = {
            review.get("charter"): review
            for review in reviews
            if isinstance(review, dict)
        }
        for charter in sorted(required_reviews):
            review = review_by_charter.get(charter)
            if not isinstance(review, dict) or review.get("status") != "passed":
                errors.append(f"risk driver requires a passed {charter} review")
            elif not any(captured_observation(item, root, change) for item in review.get("evidence", [])):
                errors.append(f"passed {charter} review needs a captured observation")
        if not valid_iso(verification.get("verified_at")) or not revision_resolves(
            verification.get("verified_against"), root, change
        ):
            errors.append("verification needs resolvable verified_at and verified_against completion anchors")
        aggregate_evidence = verification.get("evidence", [])
        if not isinstance(aggregate_evidence, list) or not any(
            isinstance(item, dict) and item.get("kind") in {"command", "log"}
            and captured_observation(item, root, change)
            for item in aggregate_evidence
        ):
            errors.append("verification needs captured command or log aggregate evidence")
        errors.extend(validate_documentation_readiness(root, change, verification))
        for warning in list(warnings):
            if warning.startswith("spec_baselines is absent") or warning.startswith("no baseline hash recorded"):
                errors.append(warning)
        errors.extend(validate_ephemeral(change))
    return {
        "ok": not errors,
        "id": change.metadata.get("id"),
        "slug": change.metadata.get("slug", change.path.name),
        "readiness": readiness,
        "errors": errors,
        "warnings": warnings,
        "domains": sorted(set(deltas) | {change.metadata["existing_behaviors"][key]["domain"] for key in existing_behaviors}),
        "tasks": tasks,
    }


def validate_ephemeral(change: Change) -> list[str]:
    errors: list[str] = []
    durable = {"proposal.md", "tasks.md", "design.md", "verification.md", "request.md"}
    root = repository_root_for_change(change)
    active_prefix = change.path.relative_to(root).as_posix()
    referenced_paths: set[str] = set()

    def collect(value: Any, key: str | None = None) -> None:
        if key == "ephemeral_artifacts":
            return
        if isinstance(value, dict):
            for child_key, child in value.items():
                collect(child, child_key)
        elif isinstance(value, list):
            for child in value:
                collect(child, key)
        elif isinstance(value, str) and not https_reference(value):
            revision = re.fullmatch(r"sha256:[0-9a-fA-F]{64}@(.+)", value)
            reference = revision.group(1) if revision else value
            reference = repository_reference_path(reference)
            if safe_relative(reference):
                referenced_paths.add(normalize_relative(reference))

    for path in (change.proposal, change.path / "tasks.md", change.path / "verification.md"):
        if path.is_file():
            try:
                collect(read_metadata(path)[1])
            except FlowError as exc:
                errors.append(str(exc))
    for relative in change.metadata.get("ephemeral_artifacts", []):
        if not isinstance(relative, str) or not safe_relative(relative):
            errors.append(f"unsafe ephemeral artifact: {relative!r}")
            continue
        normalized = normalize_relative(relative)
        if normalized in durable or normalized.startswith("specs/") or normalized == JOURNAL:
            errors.append(f"durable artifact cannot be ephemeral: {normalized}")
            continue
        target = within(change.path, normalized)
        if target.exists() and not target.is_file():
            errors.append(f"ephemeral artifact is not a regular file: {normalized}")
        repository_path = f"{active_prefix}/{normalized}"
        if change.metadata.get("retention") in {"minimal", "summary"} and repository_path in referenced_paths:
            errors.append(f"referenced artifact cannot be ephemeral: {normalized}")
    if change.metadata.get("retention") in {"minimal", "summary"}:
        registered = {
            normalize_relative(item)
            for item in change.metadata.get("ephemeral_artifacts", [])
            if isinstance(item, str) and safe_relative(item)
        }
        deleted_paths = {
            f"{active_prefix}/{relative}" for relative in registered
        }
        for source in sorted(change.path.rglob("*.md")):
            relative = source.relative_to(change.path).as_posix()
            if relative in registered or path_is_linklike(source):
                continue
            try:
                text = source.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            for target in markdown_link_targets(text):
                resolved = change_local_link_path(source, target, root, change.path)
                if resolved in deleted_paths:
                    errors.append(
                        f"referenced artifact cannot be ephemeral: {resolved} (linked from {relative})"
                    )
    return errors


def markdown_link_targets(text: str) -> list[str]:
    """Extract Markdown destinations while ignoring fenced code and metadata."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"(?ms)^\s*```.*?^\s*```\s*$", "", text)
    targets: list[str] = []
    link_re = re.compile(r"!?\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))")
    definition_re = re.compile(r"^\s*\[[^\]]+\]:\s*(?:<([^>]+)>|(\S+))", re.MULTILINE)
    for match in (*link_re.finditer(text), *definition_re.finditer(text)):
        target = match.group(1) or match.group(2)
        if target:
            targets.append(target.strip())
    return targets


def change_local_link_path(source: Path, target: str, root: Path, change_path: Path) -> str | None:
    target = target.strip()
    if not target or re.match(r"(?:[a-z][a-z0-9+.-]*:|//|#)", target, re.IGNORECASE):
        return None
    target = target.split("#", 1)[0].split("?", 1)[0].strip()
    if not target:
        return None
    source_relative = source.relative_to(root).as_posix()
    if normalize_relative(target).startswith("openspec/"):
        candidate = PurePosixPath(normalize_relative(target))
    else:
        candidate = PurePosixPath(source_relative).parent / normalize_relative(target)
    normalized_parts: list[str] = []
    for part in candidate.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not normalized_parts:
                return None
            normalized_parts.pop()
        else:
            normalized_parts.append(part)
    candidate_relative = "/".join(normalized_parts)
    try:
        candidate_path = within(root, candidate_relative)
        candidate_path.relative_to(change_path.resolve())
    except (FlowError, ValueError):
        return None
    return candidate_relative


def run_status(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    rows = []
    errors = []
    debt: list[dict[str, str]] = []
    for change in scan_changes(root, debt=debt):
        metadata = change.metadata
        archived = change.path.parent.name == "archive"
        created = metadata.get("created_at")
        if not valid_iso(created):
            relative = change.proposal.relative_to(root).as_posix()
            if archived:
                debt.append({"path": relative, "message": f"{relative}: invalid created_at"})
            else:
                errors.append(f"{relative}: invalid created_at")
        rows.append({
            "id": metadata.get("id"), "slug": metadata.get("slug", change.path.name),
            "status": metadata.get("status"), "created_at": created,
            "completed_at": metadata.get("completed_at"), "archived_at": metadata.get("archived_at"),
            "archived": archived, "path": change.path.relative_to(root).as_posix(),
        })
    def chronology(item: dict[str, Any]) -> tuple[dt.datetime, str, str]:
        value = item.get("created_at")
        parsed = (
            dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
            if valid_iso(value)
            else dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        )
        return parsed, item.get("id") or "", item["path"]
    rows.sort(key=chronology)
    if getattr(args, "strict", False):
        errors.extend(row["message"] for row in debt)
    return {"ok": not errors, "changes": rows, "errors": errors, "archive_debt": debt,
            "catalog_complete": not debt and not errors}, int(bool(errors))


@contextlib.contextmanager
def lifecycle_write_lock(root: Path):
    """Serialize manifest updates and archive moves, but not check execution."""
    key = sha256_bytes(os.fsencode(os.path.normcase(str(root.resolve()))))
    lock_path = Path(tempfile.gettempdir()) / f"dev-spec-flow-{key}.lock"
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Closing the handle releases this lock, including after a process crash.
        yield


def run_record_docs(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with lifecycle_write_lock(root):
        return record_docs(root, args)


def record_docs(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Register one observed docs receipt; do not mark behavior or readiness as passed."""
    change = find_change(root, args.change, active_only=True)
    if change is None:
        raise FlowError(f"Active change not found: {args.change}")
    operation = args.operation
    item = {"operation": operation, "kind": "command", "ref": args.ref,
            "description": f"Captured docs-architect {operation} result"}
    if operation == "assess":
        ok = (documentation_policy(root) == "scoped" and
              change.metadata.get("risk", {}).get("level") in ("low", "medium") and
              scoped_docs_capture(item, root, change))
    else:
        ok = docs_architect_capture(item, root, change, operation)
    if not ok:
        raise FlowError(f"Receipt not applicable, stale or unsuccessful for {operation}: {args.ref}")
    relative = (change.path / "verification.md").relative_to(root).as_posix()
    path = within(root, relative)
    text, metadata = read_metadata(path)
    checks = metadata.get("documentation_checks", [])
    if metadata.get("type") != "evidence" or not isinstance(checks, list):
        raise FlowError("Expected an evidence manifest with a documentation_checks list")
    recorded = not any(isinstance(c, dict) and all(c.get(k) == item[k] for k in ("ref", "operation", "kind")) for c in checks)
    if recorded:
        metadata["documentation_checks"] = [*checks, item]
        atomic_write(path, replace_metadata(text, metadata).encode("utf-8"))
    return {"ok": True, "path": relative, "operation": operation, "recorded": recorded}, 0


def observation_targets(manifest: dict[str, Any], selected: set[str]) -> list[dict[str, Any]]:
    checks = [ac for ac in manifest["acceptance"] if ac["id"] in selected]
    if {ac["id"] for ac in checks} != selected:
        raise FlowError("Unknown acceptance ID for this change")
    return checks


def register_observation(root: Path, change: Change, selected: set[str], aggregate: bool,
                         receipt: dict[str, Any], reused: bool) -> tuple[dict[str, Any], int]:
    argv = receipt["command"]
    manifest_path = within(change.path, "verification.md")
    encoded = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode()
    digest = sha256_bytes(encoded)
    capture = within(change.path, f"evidence/command-observation-{digest}.json")
    ref = capture.relative_to(root).as_posix()
    item = {
        "kind": "command", "ref": ref, "description": f"Observed command, exit {receipt['exit_code']}: {argv[0]}",
        "observation": OBSERVATION_KIND, "sha256": digest,
        "command_sha256": sha256_bytes(json.dumps(argv).encode()),
    }
    # Re-read after the command so unrelated edits made during a long check survive.
    text, manifest = read_metadata(manifest_path)
    checks = observation_targets(manifest, selected)
    proposal_text, proposal = read_metadata(change.proposal)
    for group in [*checks, *([manifest, proposal] if aggregate else [])]:
        previous = group.get("evidence", [])
        group["evidence"] = [
            value for value in previous
            if value.get("command_sha256") != item["command_sha256"]
        ] + [item]
    passed = receipt["exit_code"] == 0
    for check in checks:
        check["status"] = "passed" if passed else "failed"
        check["methods"] = list(dict.fromkeys([*check.get("methods", []), "command"]))
    writes = {capture: encoded}
    if aggregate:
        manifest["verified_at"] = receipt["observed_at"] if passed else None
        manifest["verified_against"] = f"sha256:{digest}@{ref}" if passed else None
        writes[change.proposal] = replace_metadata(proposal_text, proposal).encode()
    manifest["updated_at"] = now_iso()
    writes[manifest_path] = replace_metadata(text, manifest).encode()
    apply_file_transaction(writes)
    return {
        "ok": passed, "path": ref, "exit_code": receipt["exit_code"], "reused": reused,
        "acceptance": sorted(selected), "aggregate": aggregate,
        "errors": [] if passed else [f"Command exited {receipt['exit_code']}: {receipt['output_tail']}"],
    }, 0 if passed else 1


def run_observe(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    change = find_change(root, args.change, active_only=True)
    if change is None:
        raise FlowError(f"Active change not found: {args.change}")
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    selected = set(args.acceptance or [])
    if not argv or not (selected or args.aggregate):
        raise FlowError("observe needs --acceptance or --aggregate and a command after --")
    with lifecycle_write_lock(root):
        _, manifest = read_metadata(within(change.path, "verification.md"))
        observation_targets(manifest, selected)
        inputs = command_input_state(root, change)
        if args.reuse:
            latest = None
            for item in observation_items(manifest):
                prior = observation_receipt(item, root, change)
                if prior["command"] == argv and prior["inputs"] == inputs:
                    if prior["exit_code"] != 0:
                        latest = None
                        break
                    latest = prior
            if latest:
                return register_observation(root, change, selected, args.aggregate, latest, reused=True)
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(argv, cwd=root, stdout=output, stderr=subprocess.STDOUT, check=False)
            code = result.returncode
        except OSError as exc:
            code = 1
            output.write(str(exc).encode())
        size = output.tell()
        output.seek(max(0, size - 16384))
        excerpt = output.read().decode("utf-8", errors="replace")
    receipt = {
        "kind": OBSERVATION_KIND, "requirement": change.metadata["id"], "command": argv,
        "observed_at": now_iso(), "inputs": inputs, "exit_code": code,
        "output_tail": excerpt, "output_bytes": size,
    }
    with lifecycle_write_lock(root):
        if command_input_state(root, change) != inputs:
            raise FlowError("Command inputs changed during observation; settle the working tree and run again")
        return register_observation(root, change, selected, args.aggregate, receipt, reused=False)


def run_verify(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.change:
        change = find_change(root, args.change, active_only=True)
        if change is None:
            raise FlowError(f"Active change not found: {args.change}")
        payload = validate_change(change, args.readiness)
        return payload, 0 if payload["ok"] else 1
    results = [validate_change(change, args.readiness) for change in scan_changes(root, include_archive=False)]
    return {"ok": all(item["ok"] for item in results), "changes": results}, 0 if all(item["ok"] for item in results) else 1


def product_spec_header(domain: str) -> str:
    title = domain.replace("/", " / ").replace("-", " ").title()
    metadata = {
        "schema_version": 1, "id": f"SPEC-{domain.replace('/', '-')}",
        "type": "product-spec", "title": f"{title} product specification",
        "status": "active", "owners": [], "sources": [],
        "update_when": [f"Observable {domain} behavior changes"], "relations": [],
        "evidence": [], "affected_docs": [], "verified_at": None, "verified_against": None,
    }
    return f"{metadata_comment(metadata)}\n\n# {title} Product Specification\n\n## Requirements\n"


def merge_delta(current_text: str | None, delta: Delta, domain: str) -> str:
    if current_text is None:
        prefix = product_spec_header(domain).rstrip()
        suffix = ""
        existing: list[Clause] = []
    else:
        existing, _ = parse_clauses(current_text, f"openspec/specs/{domain}/spec.md")
        first = REQ_HEADING_RE.search(current_text)
        prefix = current_text[:first.start()].rstrip() if first else current_text.rstrip()
        suffix = ""
        if existing:
            last = existing[-1]
            last_start = current_text.find(last.text)
            last_end = last_start + len(last.text)
            suffix = current_text[last_end:].strip()
        if not existing and re.search(r"^### Requirement", current_text, re.MULTILINE):
            raise FlowError(f"Current spec {domain} contains legacy requirements without BR IDs")
    by_id = {item.clause_id: item for item in existing}
    order = [item.clause_id for item in existing]
    for item in delta.added:
        if item.clause_id in by_id:
            raise FlowError(f"ADDED target already exists in {domain}: {item.clause_id}")
        by_id[item.clause_id] = item
        order.append(item.clause_id)
    for item in delta.modified:
        if item.clause_id not in by_id:
            raise FlowError(f"MODIFIED target does not exist in {domain}: {item.clause_id}")
        by_id[item.clause_id] = item
    for item in delta.removed:
        if item.clause_id not in by_id:
            raise FlowError(f"REMOVED target does not exist in {domain}: {item.clause_id}")
        del by_id[item.clause_id]
        order.remove(item.clause_id)
    for identifier, old_title, new_title in delta.renamed:
        if identifier not in by_id:
            raise FlowError(f"RENAMED target does not exist in {domain}: {identifier}")
        old = by_id[identifier]
        if old.title != old_title:
            raise FlowError(f"RENAMED old title does not match {identifier} in {domain}")
        heading = f"### Requirement `{identifier}`: {new_title}"
        text = REQ_HEADING_RE.sub(heading, old.text, count=1)
        by_id[identifier] = Clause(identifier, new_title, text)
    blocks = [by_id[identifier].text.strip() for identifier in order]
    result = prefix + ("\n\n" + "\n\n".join(blocks) if blocks else "")
    if suffix:
        result += "\n\n" + suffix
    result += "\n"
    parsed, scenarios = parse_clauses(result, f"merged {domain}")
    if len(parsed) != len(order) or len(scenarios) != len(set(scenarios)):
        raise FlowError(f"Merged spec validation failed for {domain}")
    return result


def archived_match(root: Path, identifier: str) -> Change | None:
    debt: list[dict[str, str]] = []
    matches = [c for c in scan_changes(root, debt=debt) if c.path.parent.name == "archive"
               and identifier in {c.metadata.get("id"), c.metadata.get("slug"), c.path.name}]
    if any(_archive_name_matches(Path(row["path"]).parent.name, identifier) for row in debt):
        raise FlowError(f"Cannot certify legacy archive matching {identifier}")
    if len(matches) > 1:
        raise FlowError(f"Archived identifier is ambiguous: {identifier}")
    return matches[0] if matches else None


def delta_operations(delta: Delta) -> dict[str, tuple[str, Any]]:
    operations: dict[str, tuple[str, Any]] = {}
    for operation, clauses in (
        ("ADDED", delta.added), ("MODIFIED", delta.modified), ("REMOVED", delta.removed)
    ):
        for clause in clauses:
            operations[clause.clause_id] = (operation, clause)
    for identifier, old_title, new_title in delta.renamed:
        operations[identifier] = ("RENAMED", (old_title, new_title))
    return operations


def archived_lineage_events(
    root: Path, target: Change, domain: str, clause_id: str
) -> list[tuple[dt.datetime, Change, str, Any]]:
    """Return later archived operations touching one stable BR, chronologically."""
    target_time = parse_iso(target.metadata["archived_at"])
    events: list[tuple[dt.datetime, Change, str, Any]] = []
    debt: list[dict[str, str]] = []
    catalog = scan_changes(root, debt=debt)
    for row in debt:
        if (root / row["path"]).parent.joinpath("specs", domain, "spec.md").exists():
            raise FlowError(f"Unverified archived lineage for {domain}: {row['path']}")
    for candidate in catalog:
        if candidate.path == target.path or candidate.path.parent.name != "archive":
            continue
        for path in delta_files(candidate):
            candidate_domain = path.relative_to(candidate.path / "specs").parent.as_posix()
            if candidate_domain != domain:
                continue
            delta = parse_delta(path)
            operation = delta_operations(delta).get(clause_id)
            if operation is not None:
                archived_at = candidate.metadata.get("archived_at")
                if not valid_iso(archived_at):
                    raise FlowError(f"Archived lineage change has invalid archived_at: {candidate.path}")
                event_time = parse_iso(archived_at)
                if event_time == target_time:
                    raise FlowError(
                        f"Archived lineage is ambiguous for {domain}/{clause_id}: "
                        f"a later change shares archived_at {event_time.isoformat()}"
                    )
                if event_time > target_time:
                    events.append((event_time, candidate, operation[0], operation[1]))
    events.sort(key=lambda item: (item[0], item[1].metadata.get("id", ""), item[1].path.as_posix()))
    for index, event in enumerate(events):
        if index and event[0] == events[index - 1][0]:
            raise FlowError(
                f"Archived lineage is ambiguous for {domain}/{clause_id}: "
                f"multiple later changes share archived_at {event[0].isoformat()}"
            )
    return events


def validate_archived_delta_state(
    root: Path, target: Change, delta_path: Path, domain: str
) -> list[str]:
    """Validate a completed delta against the current spec after later lineage."""
    errors: list[str] = []
    delta = parse_delta(delta_path)
    current_path = current_spec_path(root, domain)
    if not current_path.is_file():
        return [f"archived delta is not reflected in current spec for {domain}"]
    current_by_id = current_clauses(root, domain)
    operations = delta_operations(delta)
    for clause_id, (operation, payload) in operations.items():
        if operation in ("ADDED", "MODIFIED"):
            title, digest = payload.title, clause_body_digest(payload)
        elif operation == "RENAMED":
            title, digest = payload[1], None
        else:
            title, digest = None, None
        errors.extend(archived_clause_errors(root, target, domain, clause_id, current_by_id.get(clause_id), title, digest))
    return errors


def archived_clause_errors(
    root: Path, target: Change, domain: str, clause_id: str,
    actual: Clause | None, title: str | None, digest: str | None,
) -> list[str]:
    errors: list[str] = []
    for _at, later_change, operation, payload in archived_lineage_events(root, target, domain, clause_id):
        if operation == "ADDED":
            errors.append(f"archived lineage reuses stable ID {clause_id} in {later_change.path}")
        elif title is None:
            errors.append(f"archived lineage operates on removed ID {clause_id} in {later_change.path}")
        elif operation == "MODIFIED":
            title, digest = payload.title, clause_body_digest(payload)
        elif operation == "REMOVED":
            title, digest = None, None
        else:
            title = payload[1]
    if title is None:
        if actual is not None:
            errors.append(f"archived removed clause is present in current spec: {clause_id}")
    elif actual is None or actual.title != title or (digest is not None and clause_body_digest(actual) != digest):
        errors.append(f"archived delta clause is not current after lineage: {clause_id}")
    return errors


def validate_archived_result(root: Path, change: Change) -> list[str]:
    errors: list[str] = validate_proposal(change)
    metadata = change.metadata
    if metadata.get("status") != "done":
        errors.append("archived requirement is not done")
    if not valid_iso(metadata.get("completed_at")) or not valid_iso(metadata.get("archived_at")):
        errors.append("archived requirement lacks completion timestamps")
    archived_verification: dict[str, Any] = {}
    for relative, artifact_type in (("tasks.md", "exec-plan"), ("verification.md", "evidence")):
        if relative == "tasks.md" and metadata.get("task_plan") == "omitted":
            continue
        path = change.path / relative
        if not path.is_file():
            errors.append(f"archived change is missing {relative}")
            continue
        try:
            _, artifact = read_metadata(path)
        except FlowError as exc:
            errors.append(str(exc))
            continue
        if artifact.get("type") != artifact_type or artifact.get("status") != "completed":
            errors.append(f"archived {relative} is not completed")
        if relative == "verification.md":
            archived_verification = artifact
    if archived_verification:
        _, verification_errors = verification_state(change)
        errors.extend(verification_errors)
        if archived_verification.get("unresolved_findings"):
            errors.append("archived verification has unresolved findings")
        reviews = archived_verification.get("reviews", [])
        if not isinstance(reviews, list) or not any(
            isinstance(review, dict)
            and review.get("charter") == "integrated"
            and review.get("status") == "passed"
            for review in reviews
        ):
            errors.append("archived verification lacks a passed integrated review")
        elif any(
            not isinstance(review, dict) or review.get("status") != "passed"
            for review in reviews
        ):
            errors.append("archived verification contains an incomplete review")
    for item in metadata.get("acceptance", []):
        if not isinstance(item, dict) or item.get("status") not in {"passed", "not_applicable"}:
            errors.append("archived proposal contains incomplete acceptance")
            continue
        evidence = item.get("evidence", [])
        if not isinstance(evidence, list) or not evidence or any(
            not valid_evidence_item(evidence_item, root) for evidence_item in evidence
        ):
            errors.append(f"archived acceptance {item.get('id', '<unknown>')} lacks valid evidence")
        elif item.get("status") == "passed" and not any(
            captured_observation(evidence_item, root, change) for evidence_item in evidence
        ):
            errors.append(
                f"archived acceptance {item.get('id', '<unknown>')} lacks captured observation"
            )
    if archived_verification:
        aggregate = archived_verification.get("evidence", [])
        if not isinstance(aggregate, list) or not any(
            isinstance(item, dict)
            and item.get("kind") in {"command", "log"}
            and captured_observation(item, root, change)
            for item in aggregate
        ):
            errors.append("archived verification lacks captured command or log aggregate evidence")
        reviews = archived_verification.get("reviews", [])
        if isinstance(reviews, list):
            for review in reviews:
                if isinstance(review, dict) and review.get("status") == "passed" and not any(
                    captured_observation(item, root, change)
                    for item in review.get("evidence", [])
                ):
                    errors.append(
                        f"archived review {review.get('charter', '<unknown>')} lacks captured observation"
                    )
            required_reviews = {
                REQUIRED_RISK_REVIEWS[driver]
                for driver in metadata.get("risk", {}).get("drivers", [])
                if driver in REQUIRED_RISK_REVIEWS
            }
            review_by_charter = {
                review.get("charter"): review
                for review in reviews
                if isinstance(review, dict)
            }
            for charter in sorted(required_reviews):
                review = review_by_charter.get(charter)
                if not isinstance(review, dict) or review.get("status") != "passed":
                    errors.append(f"archived requirement lacks passed {charter} review")
        errors.extend(validate_documentation_readiness(root, change, archived_verification))
    files = delta_files(change)
    if not files and "existing_behaviors" not in metadata:
        errors.append("archived change has no delta spec or existing behavior references")
    if "existing_behaviors" in metadata and valid_iso(metadata.get("archived_at")):
        try:
            references = validate_existing_behaviors(root, change, archived=True)
            covered = {
                ref for item in archived_verification.get("acceptance", [])
                if isinstance(item, dict) and item.get("status") in {"passed", "waived"}
                for ref in item.get("validates", []) if isinstance(ref, str)
            }
            if references - covered:
                errors.append("archived verification does not cover the existing behaviors")
        except FlowError as exc:
            errors.append(str(exc))
    for path in files:
        domain = path.relative_to(change.path / "specs").parent.as_posix()
        try:
            errors.extend(validate_archived_delta_state(root, change, path, domain))
        except FlowError as exc:
            errors.append(str(exc))
    errors.extend(validate_ephemeral(change))
    for relative in ("proposal.md", "tasks.md", "verification.md"):
        path = change.path / relative
        if not path.is_file():
            continue
        try:
            _, artifact = read_metadata(path)
        except FlowError:
            continue
        values: list[Any] = [artifact]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str) and not https_reference(value):
                revision = re.fullmatch(r"sha256:[0-9a-fA-F]{64}@(.+)", value)
                candidate = revision.group(1) if revision else repository_reference_path(value)
                if candidate.startswith(change.path.relative_to(root).as_posix() + "/"):
                    exists = (
                        pattern_has_match(root, candidate)
                        if any(character in candidate for character in "*?[")
                        else within(root, candidate).exists()
                    )
                    if not exists:
                        errors.append(f"archived metadata reference is missing: {candidate}")
    return list(dict.fromkeys(errors))


def rewrite_archived_references(value: Any, active_prefix: str, archive_prefix: str) -> Any:
    """Rewrite only repository paths owned by this archived change."""
    if isinstance(value, str):
        revision = re.fullmatch(r"(sha256:[0-9a-fA-F]{64}@)(.+)", value)
        if revision:
            rewritten_path = rewrite_archived_references(
                revision.group(2), active_prefix, archive_prefix
            )
            return revision.group(1) + rewritten_path
        normalized = normalize_relative(value)
        if normalized == active_prefix or normalized.startswith(active_prefix + "/"):
            return archive_prefix + normalized[len(active_prefix):]
        return value
    if isinstance(value, list):
        return [rewrite_archived_references(item, active_prefix, archive_prefix) for item in value]
    if isinstance(value, dict):
        return {
            key: rewrite_archived_references(item, active_prefix, archive_prefix)
            for key, item in value.items()
        }
    return value


def close_plan(root: Path, change: Change, timestamp: str) -> tuple[dict[Path, bytes], list[Path], Path, dict[str, Any]]:
    archive_root = validated_archive_root(root)
    check = validate_change(change, readiness=True)
    if not check["ok"]:
        raise FlowError("Close readiness failed: " + "; ".join(check["errors"]))
    writes: dict[Path, bytes] = {}
    for path in delta_files(change):
        domain = path.relative_to(change.path / "specs").parent.as_posix()
        target = current_spec_path(root, domain)
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        writes[target] = merge_delta(current, parse_delta(path), domain).encode()
    proposal_text_value, proposal = read_metadata(change.proposal)
    date = dt.datetime.fromisoformat(timestamp).date().isoformat()
    archive = archive_root / f"{date}-{proposal['id']}-{proposal['slug']}"
    if archive.exists():
        raise FlowError(f"Archive target already exists: {archive}")
    active_prefix = change.path.relative_to(root).as_posix()
    archive_prefix = archive.relative_to(root).as_posix()
    verification_path = change.path / "verification.md"
    verification_text_value, verification = read_metadata(verification_path)
    tasks_path = change.path / "tasks.md"
    proposal_affected_docs = proposal.get("affected_docs", [])
    if not isinstance(proposal_affected_docs, list):
        proposal_affected_docs = []
    evidence_by_id = {
        item["id"]: item for item in verification.get("acceptance", []) if isinstance(item, dict) and "id" in item
    }
    for item in proposal.get("acceptance", []):
        evidence = evidence_by_id[item["id"]]
        evidence_result = evidence.get("status", evidence.get("result"))
        item["status"] = "passed" if evidence_result == "passed" else "not_applicable"
        item["evidence"] = evidence.get("evidence", [])
    proposal["docs_policy_at_close"] = documentation_policy(root)
    proposal["status"] = "done"
    proposal["updated_at"] = timestamp
    proposal["status_changed_at"] = timestamp
    proposal["completed_at"] = timestamp
    proposal["archived_at"] = timestamp
    proposal["verified_at"] = verification.get("verified_at")
    proposal["verified_against"] = verification.get("verified_against")
    proposal["evidence"] = verification.get("evidence", [])
    proposal.setdefault("status_history", []).append({"status": "done", "at": timestamp, "reason": "Close completed"})
    proposal = rewrite_archived_references(proposal, active_prefix, archive_prefix)
    verification["status"] = "completed"
    verification["updated_at"] = timestamp
    verification["completed_at"] = timestamp
    verification = rewrite_archived_references(verification, active_prefix, archive_prefix)
    if proposal.get("task_plan") != "omitted":
        tasks_text_value, tasks_metadata = read_metadata(tasks_path)
        tasks_metadata["status"] = "completed"
        tasks_metadata["verified_at"] = verification.get("verified_at")
        tasks_metadata["verified_against"] = verification.get("verified_against")
        tasks_metadata = rewrite_archived_references(tasks_metadata, active_prefix, archive_prefix)
        writes[tasks_path] = replace_metadata(tasks_text_value, tasks_metadata).encode()
    current_spec_paths = [
        current_spec_path(root, path.relative_to(change.path / "specs").parent.as_posix())
        .relative_to(root)
        .as_posix()
        for path in delta_files(change)
    ]
    verification_text_value = sync_verification_prose(
        verification_text_value,
        timestamp,
        verification.get("verified_at"),
        verification.get("verified_against"),
        current_spec_paths,
        archive.relative_to(root).as_posix(),
        proposal.get("documentation_disposition"),
        proposal_affected_docs,
        (root / ".docs-architect.json").is_file(),
    )
    proposal_text_value = sync_proposal_prose(
        proposal_text_value,
        proposal.get("acceptance", []),
        timestamp,
        proposal.get("documentation_disposition"),
        proposal_affected_docs,
    )
    writes[change.proposal] = replace_metadata(proposal_text_value, proposal).encode()
    writes[verification_path] = replace_metadata(verification_text_value, verification).encode()
    deletes: list[Path] = []
    if proposal.get("retention") in {"minimal", "summary"}:
        for relative in proposal.get("ephemeral_artifacts", []):
            target = within(change.path, relative)
            if target.is_file():
                deletes.append(target)
    return writes, deletes, archive, {"check": check, "proposal": proposal}


def run_close(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    with lifecycle_write_lock(root):
        return close_change(root, args)


def close_change(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    change = find_change(root, args.identifier, active_only=True)
    if change is None:
        archived = archived_match(root, args.identifier)
        if archived:
            archived_errors = validate_archived_result(root, archived)
            if archived_errors:
                raise FlowError("Archived change is incomplete: " + "; ".join(archived_errors))
            return {"ok": True, "idempotent": True, "archive": archived.path.relative_to(root).as_posix()}, 0
        raise FlowError(f"Active change not found: {args.identifier}")
    # A write must also reject a known active/archive identity collision. Read-only
    # active verification intentionally need not parse unrelated historical proposals.
    archived_match(root, change.metadata["id"])
    if (change.path / JOURNAL).is_file():
        if args.dry_run:
            raise FlowError("Close recovery journal exists; dry-run will not mutate it. Run close without --dry-run to recover")
        recover_close(change.path / JOURNAL, root)
        refreshed = find_change(root, args.identifier, active_only=True)
        if refreshed is None:
            raise FlowError("Change disappeared while recovering its close journal")
        change = refreshed
    timestamp = now_iso()
    writes, deletes, archive, details = close_plan(root, change, timestamp)
    planned = {
        "ok": True, "dry_run": args.dry_run, "idempotent": False,
        "change": change.path.relative_to(root).as_posix(),
        "archive": archive.relative_to(root).as_posix(),
        "writes": sorted(path.relative_to(root).as_posix() for path in writes),
        "removes": sorted(path.relative_to(root).as_posix() for path in deletes),
        "completed_at": timestamp,
        "warnings": details["check"]["warnings"],
    }
    if args.dry_run:
        return planned, 0
    originals = {path: path.read_bytes() if path.exists() else None for path in {*writes, *deletes}}
    journal_path = change.path / JOURNAL
    backups = {
        path.relative_to(root).as_posix(): (
            None if content is None else base64.b64encode(content).decode("ascii")
        )
        for path, content in originals.items()
    }
    journal = json.dumps(
        {"schema_version": 1, **planned, "backups": backups},
        ensure_ascii=False, indent=2, sort_keys=True,
    ).encode() + b"\n"
    moved = False
    try:
        validated_archive_root(root)
        atomic_write(journal_path, journal)
        specs_root = (root / "openspec" / "specs").resolve()
        for path in writes:
            if path.name != "spec.md":
                continue
            try:
                relative = path.relative_to(specs_root)
            except ValueError:
                continue
            current_spec_path(root, relative.parent.as_posix())
        apply_file_transaction(writes, deletes)
        archive.parent.mkdir(parents=True, exist_ok=True)
        validated_archive_root(root)
        os.replace(change.path, archive)
        moved = True
        archived_proposal = archive / "proposal.md"
        if not archived_proposal.is_file():
            raise FlowError("Post-close validation failed: archived proposal is missing")
        _, archived_metadata = read_metadata(archived_proposal)
        archived_change = Change(archive, archived_proposal, archived_metadata)
        archived_errors = validate_archived_result(root, archived_change)
        if archived_errors:
            raise FlowError(
                "Post-close validation failed: " + "; ".join(archived_errors)
            )
        (archive / JOURNAL).unlink(missing_ok=True)
    except BaseException:
        if moved:
            os.replace(archive, change.path)
            moved = False
        restore_writes = {path: content for path, content in originals.items() if content is not None}
        restore_deletes = [path for path, content in originals.items() if content is None]
        apply_file_transaction(restore_writes, restore_deletes)
        journal_path.unlink(missing_ok=True)
        raise
    return planned, 0


def recover_close(journal_path: Path, root: Path) -> None:
    """Restore the pre-close bytes captured by an interrupted active close."""
    try:
        payload = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FlowError(f"Cannot recover invalid close journal {journal_path}: {exc}") from exc
    backups = payload.get("backups")
    if payload.get("schema_version") != 1 or not isinstance(backups, dict):
        raise FlowError(f"Unsupported close journal: {journal_path}")
    writes: dict[Path, bytes] = {}
    deletes: list[Path] = []
    for relative, encoded in backups.items():
        path = within(root, relative)
        if encoded is None:
            deletes.append(path)
        elif isinstance(encoded, str):
            try:
                writes[path] = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise FlowError(f"Invalid backup in close journal: {relative}") from exc
        else:
            raise FlowError(f"Invalid backup in close journal: {relative}")
    apply_file_transaction(writes, deletes)
    journal_path.unlink(missing_ok=True)


def canonical_package_files(skill_root: Path) -> list[str]:
    candidates: list[Path] = []
    for relative in ("SKILL.md",):
        path = skill_root / relative
        if path.is_file():
            candidates.append(path)
    for directory in ("references", "templates", "adapters", "agents"):
        base = skill_root / directory
        if base.is_dir():
            candidates.extend(path for path in base.rglob("*") if path.is_file())
    script = skill_root / "scripts" / "dev_spec_flow.py"
    if script.is_file():
        candidates.append(script)
    return sorted(path.relative_to(skill_root).as_posix() for path in candidates)


def parse_package_manifest(skill_root: Path) -> dict[str, Any]:
    path = skill_root / PACKAGE_MANIFEST
    if not path.is_file():
        raise FlowError("manifest.json is missing; run validate --refresh-manifest")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FlowError(f"Invalid package manifest: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != PACKAGE_SCHEMA:
        raise FlowError("Unsupported package manifest schema")
    if manifest.get("package") != "dev-spec-flow":
        raise FlowError("Package manifest package must be dev-spec-flow")
    if not isinstance(manifest.get("version"), str) or not manifest["version"].strip():
        raise FlowError("Package manifest version must be a non-empty string")
    files = manifest.get("files")
    normalized: dict[str, str] = {}
    if isinstance(files, dict):
        normalized = files
    elif isinstance(files, list):
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("sha256"), str):
                raise FlowError("Invalid file entry in package manifest")
            normalized[item["path"]] = item["sha256"]
    else:
        raise FlowError("Package manifest files must be an object or array")
    if any(not safe_relative(path) or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest) for path, digest in normalized.items()):
        raise FlowError("Package manifest contains an unsafe path or invalid hash")
    manifest = dict(manifest)
    manifest["files"] = normalized
    return manifest


def package_validation(skill_root: Path) -> tuple[list[str], list[str], dict[str, Any] | None]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        manifest = parse_package_manifest(skill_root)
    except FlowError as exc:
        return [str(exc)], warnings, None
    actual = set(canonical_package_files(skill_root))
    declared = set(manifest["files"])
    if actual != declared:
        missing = declared - actual
        undeclared = actual - declared
        if missing:
            errors.append(f"manifest files missing from package: {', '.join(sorted(missing))}")
        if undeclared:
            errors.append(f"runtime files missing from manifest: {', '.join(sorted(undeclared))}")
    for relative, digest in manifest["files"].items():
        path = within(skill_root, relative)
        if path.is_file() and sha256_file(path) != digest:
            errors.append(f"manifest hash mismatch: {relative}")
    return errors, warnings, manifest


def run_validate(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    skill_root = Path(__file__).resolve().parent.parent
    if args.refresh_manifest:
        files = {relative: sha256_file(skill_root / relative) for relative in canonical_package_files(skill_root)}
        existing: dict[str, Any] = {}
        manifest_path = skill_root / PACKAGE_MANIFEST
        if manifest_path.is_file():
            try:
                existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                existing = {}
        manifest = {
            "schema_version": PACKAGE_SCHEMA,
            "package": "dev-spec-flow",
            "version": existing.get("version", "2.0.0"),
            "files": files,
        }
        atomic_write(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())
    errors, warnings, manifest = package_validation(skill_root)
    return {
        "ok": not errors, "manifest": PACKAGE_MANIFEST,
        "version": manifest.get("version") if manifest else None,
        "files": len(manifest.get("files", {})) if manifest else 0,
        "errors": errors, "warnings": warnings, "refreshed": args.refresh_manifest,
    }, 1 if errors else 0


def installation_destination(root: Path, target: str, scope: str, explicit: str | None) -> Path:
    def lexical_absolute(path: Path) -> Path:
        # resolve() would hide a destination symlink/junction before the
        # installer has a chance to reject it.
        return Path(os.path.abspath(os.fspath(path.expanduser())))

    if explicit:
        return lexical_absolute(Path(explicit))
    if target == "grok":
        raise FlowError("Grok installation requires an explicit --dest")
    if scope == "user":
        bases = {"codex": ".codex", "claude": ".claude", "cursor": ".cursor"}
        return lexical_absolute(Path.home() / bases[target] / "skills" / "dev-spec-flow")
    bases = {"codex": ".agents", "claude": ".claude", "cursor": ".cursor"}
    return lexical_absolute(root / bases[target] / "skills" / "dev-spec-flow")


def source_install_files(skill_root: Path, manifest: dict[str, Any]) -> dict[str, bytes]:
    result = {relative: within(skill_root, relative).read_bytes() for relative in manifest["files"]}
    result[PACKAGE_MANIFEST] = (skill_root / PACKAGE_MANIFEST).read_bytes()
    return result


def install_record(
    version: str,
    target: str,
    scope: str,
    destination: Path,
    contents: dict[str, bytes],
) -> bytes:
    payload = {
        "schema_version": 1, "package": "dev-spec-flow", "version": version,
        "target": target, "scope": scope,
        "destination": str(destination.resolve()),
        "files": {relative: sha256_bytes(content) for relative, content in sorted(contents.items())},
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def install_path_owned(relative: Any) -> bool:
    if not isinstance(relative, str) or not safe_relative(relative):
        return False
    normalized = normalize_relative(relative)
    if normalized == PACKAGE_MANIFEST or normalized == "SKILL.md":
        return True
    first = normalized.split("/", 1)[0]
    return first in {"scripts", "references", "templates", "adapters", "agents"}


def read_install_record(destination: Path) -> dict[str, Any]:
    path = destination / INSTALL_RECORD
    if not path.is_file():
        raise FlowError(f"Managed installation record is missing: {path}")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FlowError(f"Invalid installation record: {exc}") from exc
    if not isinstance(record, dict) or not isinstance(record.get("files"), dict):
        raise FlowError("Invalid installation record shape")
    if record.get("schema_version") != 1 or record.get("package") != "dev-spec-flow":
        raise FlowError("Invalid managed installation identity")
    if record.get("target") not in {"codex", "claude", "cursor", "grok"}:
        raise FlowError("Invalid managed installation target")
    if record.get("scope") not in {"user", "project"}:
        raise FlowError("Invalid managed installation scope")
    if not isinstance(record.get("version"), str) or not record["version"].strip():
        raise FlowError("Invalid managed installation version")
    recorded_destination = record.get("destination")
    if not isinstance(recorded_destination, str) or not recorded_destination.strip():
        raise FlowError("Managed installation record has no destination ownership")
    try:
        if Path(recorded_destination).expanduser().resolve() != destination.resolve():
            raise FlowError("Managed installation record destination does not match its directory")
    except OSError as exc:
        raise FlowError(f"Invalid managed installation destination: {exc}") from exc
    for relative, digest in record["files"].items():
        if not install_path_owned(relative) or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise FlowError(f"Installation record contains an unowned or invalid file: {relative!r}")
    return record


def validate_install_history(destination: Path, record: dict[str, Any]) -> set[str]:
    """Validate the immutable-on-update boundary recorded by a prior install.

    The install record is intentionally kept in the destination so that an
    installation can be moved or inspected without a separate state database.
    It is therefore not sufficient as the sole authority for deletion: a
    modified record could name any otherwise-looking path under an owned root.
    The package manifest copied by the install is the historical file-set
    receipt.  Require the record and that receipt to agree before update (or
    health checks) can trust any path for replacement/deletion.
    """
    # Resolve the receipt through the same link/junction guard used for all
    # managed paths before opening it.
    manifest_path = within(destination, PACKAGE_MANIFEST)
    try:
        historical_manifest = parse_package_manifest(destination)
    except FlowError as exc:
        raise FlowError("Installed package manifest validation failed: " + str(exc)) from exc

    recorded_files = record["files"]
    recorded_manifest_digest = recorded_files.get(PACKAGE_MANIFEST)
    if recorded_manifest_digest is None:
        raise FlowError("Managed installation record does not own package manifest")
    if sha256_file(manifest_path) != recorded_manifest_digest:
        raise FlowError("Installed package manifest does not match installation record")
    if record.get("version") != historical_manifest.get("version"):
        raise FlowError("Managed installation version does not match historical package manifest")

    historical_files = set(historical_manifest["files"])
    if PACKAGE_MANIFEST in historical_files:
        raise FlowError("Historical package manifest cannot list itself as a package file")
    unowned = sorted(relative for relative in historical_files if not install_path_owned(relative))
    if unowned:
        raise FlowError(
            "Historical package manifest contains an unowned file: " + ", ".join(unowned)
        )
    for relative in sorted(historical_files):
        path = within(destination, relative)
        if path.exists() and not path.is_file():
            raise FlowError(f"Historical package manifest names a non-file path: {relative}")
    expected_files = historical_files | {PACKAGE_MANIFEST}
    recorded_paths = set(recorded_files)
    if recorded_paths != expected_files:
        missing = sorted(expected_files - recorded_paths)
        extra = sorted(recorded_paths - expected_files)
        details: list[str] = []
        if missing:
            details.append("missing=" + ", ".join(missing))
        if extra:
            details.append("extra=" + ", ".join(extra))
        raise FlowError(
            "Managed installation record does not match historical package manifest"
            + (" (" + "; ".join(details) + ")" if details else "")
        )

    mismatched = sorted(
        relative
        for relative, digest in historical_manifest["files"].items()
        if recorded_files.get(relative) != digest
    )
    if mismatched:
        raise FlowError(
            "Managed installation record hashes do not match historical package manifest: "
            + ", ".join(mismatched)
        )
    return expected_files


def check_destination_not_source(destination: Path, skill_root: Path) -> None:
    if (
        destination == skill_root
        or skill_root in destination.parents
        or destination in skill_root.parents
    ):
        raise FlowError("Installation destination cannot contain or be inside the source Skill")


def require_real_install_destination(destination: Path) -> None:
    """Reject a destination whose lexical path traverses a linklike directory."""
    for candidate in (destination, *destination.parents):
        if path_is_linklike(candidate):
            raise FlowError(
                "Installation destination cannot be or traverse a symlink or junction: "
                + str(candidate)
            )


def run_install(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    skill_root = Path(__file__).resolve().parent.parent
    errors, _, manifest = package_validation(skill_root)
    if errors or manifest is None:
        raise FlowError("Source package validation failed: " + "; ".join(errors))
    destination = installation_destination(root, args.target, args.scope, args.dest)
    require_real_install_destination(destination)
    check_destination_not_source(destination, skill_root)
    if destination.exists() and any(destination.iterdir()):
        raise FlowError("Destination is not empty; use update only for a managed installation")
    contents = source_install_files(skill_root, manifest)
    writes = {within(destination, relative): content for relative, content in contents.items()}
    writes[destination / INSTALL_RECORD] = install_record(
        manifest["version"], args.target, args.scope, destination, contents
    )
    apply_file_transaction(writes)
    return {"ok": True, "destination": str(destination), "files": len(contents), "version": manifest["version"]}, 0


def run_update(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    skill_root = Path(__file__).resolve().parent.parent
    errors, _, manifest = package_validation(skill_root)
    if errors or manifest is None:
        raise FlowError("Source package validation failed: " + "; ".join(errors))
    destination = installation_destination(root, args.target, args.scope, args.dest)
    require_real_install_destination(destination)
    check_destination_not_source(destination, skill_root)
    record = read_install_record(destination)
    if record.get("target") != args.target or record.get("scope") != args.scope:
        raise FlowError("Managed installation record target/scope does not match update request")
    historical_files = validate_install_history(destination, record)
    old = record["files"]
    contents = source_install_files(skill_root, manifest)
    conflicts: list[str] = []
    for relative, old_digest in old.items():
        if not safe_relative(relative):
            conflicts.append(relative)
            continue
        path = within(destination, relative)
        actual = sha256_file(path) if path.is_file() else None
        if actual != old_digest:
            conflicts.append(relative)
    for relative in set(contents) - set(old):
        if within(destination, relative).exists():
            conflicts.append(relative)
    if conflicts:
        return {"ok": False, "destination": str(destination), "conflicts": sorted(set(conflicts)), "errors": ["Local modifications or unmanaged collisions were preserved"]}, 1
    writes = {within(destination, relative): content for relative, content in contents.items()}
    writes[destination / INSTALL_RECORD] = install_record(
        manifest["version"], args.target, args.scope, destination, contents
    )
    # Keep the historical receipt as a second, independent deletion boundary.
    # This remains defensive if record handling changes later.
    deletes = [
        within(destination, relative)
        for relative in (set(old) - set(contents)) & historical_files
    ]
    apply_file_transaction(writes, deletes)
    return {"ok": True, "destination": str(destination), "updated": len(contents), "removed": len(deletes), "version": manifest["version"]}, 0


def installation_health(destination: Path, target: str | None = None, scope: str | None = None) -> dict[str, Any]:
    try:
        require_real_install_destination(destination)
        record = read_install_record(destination)
        validate_install_history(destination, record)
    except FlowError as exc:
        return {"ok": False, "destination": str(destination), "errors": [str(exc)], "modified": [], "missing": []}
    errors: list[str] = []
    if target is not None and record.get("target") != target:
        errors.append("Managed installation target does not match requested target")
    if scope is not None and record.get("scope") != scope:
        errors.append("Managed installation scope does not match requested scope")
    modified: list[str] = []
    missing: list[str] = []
    for relative, digest in record["files"].items():
        if not install_path_owned(relative):
            modified.append(relative)
            continue
        path = within(destination, relative)
        if not path.is_file():
            missing.append(relative)
        elif sha256_file(path) != digest:
            modified.append(relative)
    return {"ok": not modified and not missing and not errors, "destination": str(destination), "modified": sorted(modified), "missing": sorted(missing), "version": record.get("version"), "errors": errors}


def run_doctor(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    skill_root = Path(__file__).resolve().parent.parent
    package_errors, package_warnings, manifest = package_validation(skill_root)
    change_results = []
    project_errors: list[str] = []
    try:
        development_routing(root, documentation_policy(root))
        change_results = [validate_change(change, False) for change in scan_changes(root, include_archive=False)]
    except FlowError as exc:
        project_errors.append(str(exc))
    installation = None
    if args.target:
        shared_default = (args.target == "grok" and args.scope == "user" and not args.dest)
        destination = ((Path.home() / ".agents" / "skills" / "dev-spec-flow") if shared_default else
                       installation_destination(root, args.target, args.scope, args.dest))
        # Diagnose this checkout's *own* shared entry, not an arbitrary symlink.
        shared = Path.home() / ".agents" / "skills" / "dev-spec-flow"
        allowed = {shared, Path.home() / ".claude" / "skills" / "dev-spec-flow"}
        if (args.scope == "user" and not args.dest and not destination.exists()
                and args.target in {"codex", "cursor"} and shared.exists()):
            destination = shared
        if (args.scope == "user" and destination in allowed and path_is_linklike(destination)
                and destination.resolve() == skill_root == Path.home() / ".agents" / "repos" / "dev-spec-flow"):
            installation = {"ok": not package_errors, "mode": "shared-checkout", "read_only": True,
                            "destination": str(destination), "source": str(skill_root)}
        else:
            installation = installation_health(destination, args.target, args.scope)
    errors = [*package_errors, *project_errors]
    if any(not item["ok"] for item in change_results):
        errors.append("One or more active changes failed structural validation")
    if installation is not None and not installation["ok"]:
        errors.append("Managed installation is missing or modified")
    payload = {
        "ok": not errors, "python": sys.version.split()[0],
        "python_supported": sys.version_info >= (3, 10),
        "package": {"version": manifest.get("version") if manifest else None, "errors": package_errors, "warnings": package_warnings},
        "project_errors": project_errors, "changes": change_results, "installation": installation, "errors": errors,
    }
    if not payload["python_supported"]:
        payload["ok"] = False
        payload["errors"].append("Python 3.10 or newer is required")
    return payload, 0 if payload["ok"] else 1


def add_root_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", type=Path, default=argparse.SUPPRESS, help="Target repository root")


def add_json_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_root_argument(parser)
    add_json_argument(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    route = subparsers.add_parser("route", help="Read-only workflow selection; no artifacts written")
    add_root_argument(route); add_json_argument(route)
    route.add_argument("--intent", choices=("repair", "internal", "copy", "feature", "contract", "research", "permissions", "migration", "money"), required=True)
    route.add_argument("--complexity", choices=sorted(COMPLEXITIES), required=True)
    route.add_argument("--risk-level", choices=sorted(RISK_LEVELS), required=True)
    route.add_argument("--risk-driver", action="append", default=[])
    route.add_argument("--change", help="Resume the matching active change by slug or requirement ID")
    route.add_argument("--handoff", action=argparse.BooleanOptionalAction, default=None,
                       help="Override the complexity-based handoff suggestion for routine work")

    new = subparsers.add_parser("new", help="Create a timestamped change skeleton")
    add_root_argument(new); add_json_argument(new)
    new.add_argument("slug"); new.add_argument("--title", required=True)
    new.add_argument("--complexity", choices=sorted(COMPLEXITIES), default="medium")
    new.add_argument("--risk-level", choices=sorted(RISK_LEVELS), default="medium")
    new.add_argument("--risk-driver", action="append", default=[])
    new.add_argument("--retention", choices=sorted(RETENTIONS), default="summary")
    new.add_argument("--domain", action="append", required=True)
    new.add_argument("--existing-behavior", action="append", metavar="BR-ID",
                     help="Verify this current behavior without changing the product spec (repeatable)")
    new.add_argument("--no-tasks", action="store_true", help="Omit the plan for work that needs no separate coordination or recovery")
    new.add_argument("--approved", action="store_true")
    new.add_argument("--request")
    new.add_argument("--acceptance", action="append", help="One observable outcome; repeat for more")

    status = subparsers.add_parser("status", help="List changes in lifecycle order")
    add_root_argument(status); add_json_argument(status)
    status.add_argument("--strict", action="store_true", help="Fail if historical proposals cannot be indexed")

    verify = subparsers.add_parser("verify", help="Validate change structure or close readiness")
    add_root_argument(verify); add_json_argument(verify)
    verify.add_argument("--change"); verify.add_argument("--readiness", action="store_true")

    observe = subparsers.add_parser("observe", help="Run a check and register its revision-bound result")
    add_root_argument(observe); add_json_argument(observe)
    observe.add_argument("--change", required=True)
    observe.add_argument("--acceptance", action="append", metavar="ID")
    observe.add_argument("--aggregate", action="store_true")
    observe.add_argument("--reuse", action="store_true", help="Reuse a matching successful deterministic check")
    observe.add_argument("argv", nargs=argparse.REMAINDER)

    record = subparsers.add_parser("record-docs", help="Register one observed change-local docs receipt")
    add_root_argument(record); add_json_argument(record)
    record.add_argument("--change", required=True)
    record.add_argument("--operation", choices=sorted(DOCS_OPERATIONS | {"assess"}), required=True)
    record.add_argument("--ref", required=True, help="Repository-relative path to captured JSON in this change's evidence/")

    close = subparsers.add_parser("close", help="Merge, retain, and archive a ready change")
    add_root_argument(close); add_json_argument(close)
    close.add_argument("identifier"); close.add_argument("--dry-run", action="store_true")

    validate = subparsers.add_parser("validate", help="Validate this canonical Skill package")
    add_root_argument(validate); add_json_argument(validate)
    validate.add_argument("--refresh-manifest", action="store_true")

    for name, help_text in (("install", "Install a managed canonical Skill"), ("update", "Safely update a managed installation")):
        command = subparsers.add_parser(name, help=help_text)
        add_root_argument(command); add_json_argument(command)
        command.add_argument("--target", choices=("codex", "claude", "cursor", "grok"), required=True)
        command.add_argument("--scope", choices=("user", "project"), default="user")
        command.add_argument("--dest")

    doctor = subparsers.add_parser("doctor", help="Diagnose package, project, and installation drift")
    add_root_argument(doctor); add_json_argument(doctor)
    doctor.add_argument("--target", choices=("codex", "claude", "cursor", "grok"))
    doctor.add_argument("--scope", choices=("user", "project"), default="user")
    doctor.add_argument("--dest")
    return parser


def print_text(command: str, payload: dict[str, Any]) -> None:
    if command == "route" and "route" in payload:
        print(payload["route"] + ": " + " ".join(payload["steps"]))
    elif command == "status":
        for row in payload.get("archive_debt", []):
            print(f"Archive debt: {row['message']}")
        for error in payload.get("errors", []): print(f"ERROR: {error}")
        for item in payload.get("changes", []):
            marker = "archive" if item["archived"] else item.get("status")
            print(f"{item.get('created_at') or 'unknown'}  {item.get('id') or '?'}  {marker}  {item.get('slug')}")
    elif command == "verify":
        targets = payload.get("changes", [payload])
        for item in targets:
            print(f"{item.get('id')}: {'ready' if item.get('ok') else 'not ready'}")
            for error in item.get("errors", []): print(f"ERROR: {error}")
            for warning in item.get("warnings", []): print(f"WARNING: {warning}")
    else:
        print(f"{command}: {'ok' if payload.get('ok') else 'failed'}")
        for key in ("id", "path", "destination", "archive", "version"):
            if payload.get(key) is not None: print(f"{key}: {payload[key]}")
        for error in payload.get("errors", []): print(f"ERROR: {error}")
        for warning in payload.get("warnings", []): print(f"WARNING: {warning}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(getattr(args, "root", Path.cwd())).resolve()
    json_output = bool(getattr(args, "json", False))
    handlers = {
        "route": run_route, "new": run_new, "status": run_status, "verify": run_verify,
        "observe": run_observe, "record-docs": run_record_docs, "close": run_close, "validate": run_validate, "install": run_install,
        "update": run_update, "doctor": run_doctor,
    }
    try:
        payload, exit_code = handlers[args.command](root, args)
    except (FlowError, OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        payload, exit_code = {"ok": False, "errors": [str(exc)]}, 1
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print_text(args.command, payload)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
