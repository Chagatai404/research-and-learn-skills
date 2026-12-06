"""Frozen v1 contracts shared by the frontier, knowledge, documents and workspace modules.

Change this file only through the integrator. Every consumer imports these names instead of
re-declaring them, so a change here is visible in one diff. See
``docs/architecture.md`` for the reasoning behind each decision.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping, Optional, TypedDict

CONTRACT_VERSION = "rl-workspace/1"
# Additive tables live beside the legacy profile tables; PRAGMA user_version stays 2 so
# installed 1.3.x hosts keep opening the same profile (ADR-0001 D2).
LEGACY_PROFILE_VERSION = 2
WORKSPACE_SCHEMA = 1

# ---------------------------------------------------------------------------
# Learner state (ADR-0001 D4)
# ---------------------------------------------------------------------------
# Ordinal states per capability. "Unknown" is not "incorrect": UNOBSERVED never equals failure.
STATES = ("unobserved", "partial", "demonstrated", "transfer", "retained")
STATE_RANK = {name: rank for rank, name in enumerate(STATES)}

# A goal declares the level it needs. The minimum state that satisfies each level:
REQUIRED_LEVELS = {
    "recognition": "partial",      # correct recognition-mode evidence, possibly assisted
    "routine": "demonstrated",     # independent correct routine work
    "transfer": "transfer",        # independent correct work in a new context
    "delayed": "retained",         # independent success again after a delay
}

VERDICTS = ("correct", "partial", "incorrect")
ASSISTANCE = ("none", "hinted", "revealed", "unknown")
MODES = ("recognition", "routine", "transfer", "delayed")

# Edge kinds. Hard prerequisite / task dependency edges must be acyclic; evidence/citation
# edges may cycle. Direction for prerequisites: target -> prerequisite (legacy semantics).
ACYCLIC_EDGE_KINDS = frozenset({"requires", "depends_on"})
EDGE_KINDS = ACYCLIC_EDGE_KINDS | {"optional", "supports", "refutes", "cites", "derived_from"}

# Candidate action kinds ranked by the frontier (spec section 5).
ACTION_KINDS = (
    "resume", "diagnose", "teach", "practice", "transfer", "retrieve", "retrieve_source",
    "clarify", "research_task", "audit", "approve", "defer", "finish",
)

# Workflow states for one learning attempt and for one research task (spec section 6).
ATTEMPT_STATES = ("planned", "presented", "draft", "submitted", "assessment_proposed",
                  "needs_clarification", "committed", "projected", "closed")
RESEARCH_TASK_STATES = ("proposed", "approved", "running", "artifact_recorded", "audited",
                        "decided", "closed", "failed", "cancelled")


# ---------------------------------------------------------------------------
# Graph planning input (ADR-0001 D3). Pure data; the knowledge store produces it.
# ---------------------------------------------------------------------------
class NodeSpec(TypedDict, total=False):
    id: str                 # stable ID (capability IDs keep legacy profile IDs)
    kind: str               # "capability" | "concept" | "task"
    title: str
    est_minutes: float      # estimated active learner minutes to close this gap (default 10)
    friction_minutes: float # setup/context switch (default 0)
    cost_minutes: float     # normalised compute/model budget expressed in minutes (default 0)
    reuse: int              # number of other active goals that also need this node


class RequirementGroupSpec(TypedDict, total=False):
    target: str             # node or goal ID that needs the members
    group: str              # group ID, unique per target. Groups of one target are OR alternatives
    members: list           # jointly necessary (AND) prerequisite IDs
    optional: bool          # optional background: never blocks, never counted as required
    source: str             # locator / reason; admission requires one


class GoalSpec(TypedDict, total=False):
    id: str
    title: str
    targets: list           # all targets are required (AND)
    level: str              # key of REQUIRED_LEVELS
    recency_days: Optional[int]       # older success is stale -> retrieval, not re-teaching
    budget_minutes: Optional[float]
    scope: str


class EvidenceSummary(TypedDict, total=False):
    """Per-attempt input to state derivation; latest grade revision only."""
    attempt_id: str
    capability: str
    answered: str           # ISO 8601 UTC
    verdict: str
    assistance: str
    mode: str


# ---------------------------------------------------------------------------
# Evidence commit (ADR-0001 D5). Shared by the learning and research loops.
# ---------------------------------------------------------------------------
class CriterionResult(TypedDict):
    id: str                 # rubric criterion ID
    verdict: str            # one of VERDICTS
    note: str               # learner-visible feedback for this criterion


class AssessmentProposal(TypedDict, total=False):
    attempt_id: str
    scope: str
    capability: str
    rubric_revision: str    # sha256 of the private rubric text used
    snapshot_hash: str      # sha256 of the immutable submission manifest, "" for typed answers
    response: str           # exact learner response or faithful transcription
    transcription_confidence: str  # "verified" | "uncertain" | "not_applicable"
    verdict: str
    assistance: str
    mode: str
    rationale: str
    criteria: list          # list[CriterionResult]
    assessor: str           # "model" | "human" | "import"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def idempotency_key(scope: str, attempt_id: str, rubric_revision: str, snapshot_hash: str) -> str:
    """Key for one assessment of one immutable submission under one rubric revision.

    Retrying the same proposal returns the earlier commit; a different payload under the same
    key is rejected; a corrected grade uses the legacy revision mechanism, never a new key.
    """
    return sha256_text(canonical_json(["assess", scope, attempt_id, rubric_revision, snapshot_hash]))


def payload_hash(payload: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(payload))


class CommitResult(TypedDict):
    status: str             # "committed" | "duplicate" | "conflict"
    graph_revision: int     # revision after the commit (or the current one on conflict)
    event_id: Optional[str]


# ---------------------------------------------------------------------------
# Projection model (ADR-0001 D6): what the runtime hands to the Obsidian renderer.
# Renderers never read SQLite; they render this JSON-serialisable dict.
# ---------------------------------------------------------------------------
class ProjectionNode(TypedDict, total=False):
    id: str
    kind: str               # one of NOTE_KINDS
    title: str
    state: str              # kind-specific enumeration, human readable
    summary: str            # one-line reason / next action
    goal: list              # goal IDs this node serves
    requires: list          # node IDs (rendered as quoted wiki links)
    source: list            # source locators
    frontier: bool
    graph_visible: bool
    priority: Optional[float]  # heuristic rank, never mastery
    due: Optional[str]      # YYYY-MM-DD, computed by the runtime
    updated: str            # ISO datetime
    revision: int
    path: Optional[str]     # existing vault note to link/adopt instead of generating one
    links: list             # extra vault-relative links (worksheet PDF, notebook, assessment)


# ProjectionModel keys (a plain dict so "continue" can be a key):
#   contract: CONTRACT_VERSION        generated_at: ISO datetime    graph_revision: int
#   continue: {title, link, reason, kind} | None
#   goals, nodes, sessions, reviews, research: list[ProjectionNode]
#   routes: list[{goal, layers: [[node ids]], edges: [[from, to, label]],
#                 alternatives: [{group, members, selected}], approximate: bool}]
#   sync: {observed_at, state: "unknown"|"current"|"stale", detail}
PROJECTION_KEYS = ("contract", "generated_at", "graph_revision", "continue", "goals", "nodes",
                   "sessions", "reviews", "research", "routes", "sync")

# Obsidian property schema (spec 7B). Flat native types only; no nested maps.
NOTE_KINDS = ("goal", "concept", "capability", "session", "review", "research_project",
              "research_task", "evidence")
PROPERTY_TYPES = {
    "rl_id": "text", "rl_kind": "text", "rl_state": "text", "rl_goal": "multitext",
    "rl_priority": "number", "rl_due": "date", "rl_updated": "datetime", "rl_revision": "number",
    "rl_frontier": "checkbox", "rl_graph_visible": "checkbox", "rl_requires": "multitext",
    "rl_source": "multitext", "rl_managed": "checkbox", "rl_summary": "text",
}
GENERATED_ROOT = "Research and Learn"
STATE_DIR_NAME = ".research-and-learn"   # under the user's home; never inside a synced vault


def require_known(value: str, allowed: Iterable[str], field: str) -> str:
    allowed = tuple(allowed)
    if value not in allowed:
        raise ValueError(f"{field} must be one of {sorted(allowed)}; got {value!r}")
    return value
