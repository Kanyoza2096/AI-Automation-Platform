"""Stigmergic work coordination: the environment recruits, the scheduler does not.

A colony of agents that is *allocated* work is a work queue. A colony that
*chooses* work from traces its peers left in the shared medium is stigmergic.
This module is the second thing, and it is deliberately a pure function of the
traces already on the board - no model, no store, no clock of its own.

The mechanism is a trace grammar. Each artifact kind left on the board recruits
exactly one next kind of work, and nothing else:

    source -> draft -> critique -> revision -> verdict (terminal)

Evidence pulls a writer. A draft pulls a critic. A critique pulls a revision. A
verdict pulls nothing, so the task goes quiet. That single table is the whole
coordination policy: no Director decides who does what, because the *kind of
trace present* decides what work exists.

The recruited verb is always an existing artifact kind, so the medium can only
ask for something the board can record. There is no invented vocabulary here.

Three forces shape how strongly a trace pulls:

* **decay** - pull halves every ``half_life_seconds``, so abandoned threads
  stop competing with live ones;
* **consumption** - once the recruited kind exists later on the same task, the
  source trace stops pulling entirely (a used pheromone trail evaporates);
* **reinforcement** - pull is summed per (task, recruited verb), so two
  unresolved critiques pull a revision twice as hard as one.

Where this stops being self-organizing on purpose:

Coordination self-organizes. Authority does not. A frontier item is a
*suggestion that work exists*, never a task transition, never a capability
grant, never a verification, never a publish. ``execution_authority_granted``,
``publish_authority_granted`` and ``verification_granted`` are always False.
WP-04 still requires canonical evidence plus an independent signed verifier, and
self-organization cannot stand in for either.

Positive feedback needs a governor or it self-amplifies. Every unbounded pull is
therefore clamped: a trace can only recruit while its chain is shorter than
``max_chain_length``, the frontier is capped at ``max_frontier_items``, and work
whose prior attempt was ``outcome_unknown`` is quarantined out of the frontier
rather than silently re-offered. A stalled colony is recoverable; a colony that
retries uncertainty forever is not.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

STIGMERGY_SCHEMA = "kdo.director.stigmergy.v1"

#: The trace grammar. A kind recruits these verbs and nothing else. Every
#: recruited verb is itself a recordable artifact kind, so the medium cannot ask
#: for work whose result could not be written back down.
TRACE_TRANSITIONS: Mapping[str, tuple[str, ...]] = {
    "source": ("draft",),
    "draft": ("critique",),
    "critique": ("revision",),
    "revision": ("verdict",),
    "verdict": (),
    "finding": (),
}

#: Verbs that may only be performed by a role distinct from the one that produced
#: the trace. A writer may not be the theologian who reviews the writer.
DISTINCT_AUTHOR_VERBS = frozenset({"critique", "verdict"})

REASON_IDLE_NO_STIMULUS = "stigmergy_idle_no_stimulus"
REASON_BELOW_THRESHOLD = "stigmergy_below_threshold"
REASON_CHAIN_DEPTH_EXHAUSTED = "stigmergy_chain_depth_exhausted"
REASON_UPSTREAM_BLOCKER = "stigmergy_upstream_blocker"
REASON_BUDGET_EXHAUSTED = "stigmergy_budget_exhausted"
REASON_QUARANTINED = "stigmergy_work_quarantined_outcome_unknown"
REASON_UNBOUND_VERB = "stigmergy_verb_unbound"
REASON_NO_DISTINCT_AUTHOR = "stigmergy_no_distinct_author"
REASON_FRONTIER_TRUNCATED = "stigmergy_frontier_truncated"

_CHAIN_ORDER = ("source", "draft", "critique", "revision", "verdict")


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class StigmergyPolicy:
    """Governor settings for the medium. Never a budget increase."""

    half_life_seconds: float = 900.0
    threshold: float = 0.25
    base_stimulus: float = 1.0
    max_frontier_items: int = 8
    max_chain_length: int = 5
    min_item_seconds: int = 30

    def __post_init__(self) -> None:
        if not (0 < self.half_life_seconds <= 86400):
            raise ValueError("stigmergy_half_life_invalid")
        if not (0 <= self.threshold <= 100):
            raise ValueError("stigmergy_threshold_invalid")
        if not (0 < self.base_stimulus <= 100):
            raise ValueError("stigmergy_base_stimulus_invalid")
        if not (1 <= self.max_frontier_items <= 64):
            raise ValueError("stigmergy_frontier_limit_invalid")
        if not (1 <= self.max_chain_length <= 32):
            raise ValueError("stigmergy_chain_limit_invalid")


@dataclass(frozen=True)
class Trace:
    """One artifact already on the board, seen as a stimulus source."""

    artifact_id: str
    task_id: str
    kind: str
    author_role: str = ""
    version: int = 1
    created_at: Any = ""

    def __post_init__(self) -> None:
        kind = str(self.kind or "").strip().lower()
        if kind not in TRACE_TRANSITIONS:
            raise ValueError(f"stigmergy_trace_kind_unsupported:{kind}")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "artifact_id", str(self.artifact_id or "").strip()[:128])
        object.__setattr__(self, "task_id", str(self.task_id or "").strip()[:128])
        object.__setattr__(self, "author_role", str(self.author_role or "").strip()[:128])

    @property
    def moment(self) -> datetime | None:
        return _parse_timestamp(self.created_at)


@dataclass(frozen=True)
class FrontierItem:
    """Work the medium is recruiting for. Advisory; it is not a task change."""

    work_key: str
    task_id: str
    role_verb: str
    stimulus: float
    source_artifact_ids: tuple[str, ...] = ()
    excluded_author_roles: tuple[str, ...] = ()
    chain_depth: int = 0
    reason_codes: tuple[str, ...] = ()
    dispatchable: bool = True

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "work_key": self.work_key,
            "task_id": self.task_id,
            "role_verb": self.role_verb,
            "stimulus": round(self.stimulus, 6),
            "source_artifact_ids": list(self.source_artifact_ids),
            "excluded_author_roles": list(self.excluded_author_roles),
            "chain_depth": self.chain_depth,
            "reason_codes": list(self.reason_codes),
            "dispatchable": self.dispatchable,
        }


@dataclass(frozen=True)
class RecruitmentRequest:
    """The medium is pulling for a verb no agent can perform.

    This is a *gap report*, not a spawn instruction. Whether an engine exists for
    it is the existing workforce/registry question, answered elsewhere.
    """

    task_id: str
    role_verb: str
    stimulus: float
    reason_code: str = REASON_UNBOUND_VERB

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "role_verb": self.role_verb,
            "stimulus": round(self.stimulus, 6),
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class WorkFrontier:
    schema_version: str = STIGMERGY_SCHEMA
    items: tuple[FrontierItem, ...] = ()
    blocked: tuple[FrontierItem, ...] = ()
    quarantined_work_keys: tuple[str, ...] = ()
    recruitment_requests: tuple[RecruitmentRequest, ...] = ()
    reason_codes: tuple[str, ...] = ()
    execution_authority_granted: bool = False
    publish_authority_granted: bool = False
    verification_granted: bool = False
    automatic_retry_permitted: bool = False

    @property
    def idle(self) -> bool:
        return not self.items and not self.recruitment_requests

    @property
    def dispatchable(self) -> tuple[FrontierItem, ...]:
        return tuple(item for item in self.items if item.dispatchable)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "idle": self.idle,
            "items": [item.to_operator_view() for item in self.items],
            "blocked": [item.to_operator_view() for item in self.blocked],
            "quarantined_work_keys": list(self.quarantined_work_keys),
            "recruitment_requests": [
                request.to_operator_view() for request in self.recruitment_requests
            ],
            "reason_codes": list(self.reason_codes),
            "execution_authority_granted": self.execution_authority_granted,
            "publish_authority_granted": self.publish_authority_granted,
            "verification_granted": self.verification_granted,
            "automatic_retry_permitted": self.automatic_retry_permitted,
        }


def work_key(task_id: str, role_verb: str) -> str:
    return f"{str(task_id).strip()[:128]}:{str(role_verb).strip()[:32]}"


def stimulus_for(trace: Trace, *, now: datetime, policy: StigmergyPolicy) -> float:
    """Exponential decay. A trace with no timestamp is treated as fresh-but-unproven."""
    moment = trace.moment
    if moment is None:
        return policy.base_stimulus
    age = (now - moment).total_seconds()
    if age <= 0:
        return policy.base_stimulus
    return policy.base_stimulus * math.exp(-math.log(2) * age / policy.half_life_seconds)


def _chain_depth(traces: Sequence[Trace]) -> int:
    """How far along the grammar this task already is."""
    highest = 0
    for trace in traces:
        try:
            highest = max(highest, _CHAIN_ORDER.index(trace.kind) + 1)
        except ValueError:
            continue
    return highest


def _answered(trace: Trace, *, recruited: Sequence[str], peers: Sequence[Trace]) -> bool:
    """A trace stops pulling once a peer left the recruited kind afterwards.

    A peer written at the same instant counts as an answer: the two cannot be
    ordered, and resolving the tie towards *less* work keeps the medium from
    spinning on a thread that is already served.
    """
    if not recruited:
        return True
    moment = trace.moment
    for peer in peers:
        if peer.task_id != trace.task_id or peer.kind not in recruited:
            continue
        peer_moment = peer.moment
        if moment is None or peer_moment is None:
            return True
        if peer_moment >= moment and peer is not trace:
            return True
    return False


def build_work_frontier(
    traces: Sequence[Trace],
    *,
    now: datetime | None = None,
    policy: StigmergyPolicy | None = None,
    bound_verbs: Iterable[str] | None = None,
    role_by_verb: Mapping[str, Sequence[str]] | None = None,
    blocked_task_ids: Iterable[str] = (),
    quarantined_work_keys: Iterable[str] = (),
    budget_remaining_seconds: int | None = None,
) -> WorkFrontier:
    """Derive what work the medium is recruiting for.

    ``bound_verbs`` is the set of verbs some agent in the colony can perform.
    Anything the medium pulls for that is not bound surfaces as a
    ``RecruitmentRequest`` instead of dispatchable work, so a self-organizing
    colony can report a missing specialist without inventing one.
    """
    policy = policy or StigmergyPolicy()
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    quarantined = tuple(sorted({str(key).strip() for key in quarantined_work_keys if str(key).strip()}))
    quarantined_set = set(quarantined)
    blocked_tasks = {str(task).strip() for task in blocked_task_ids if str(task).strip()}
    verb_roles = {str(verb): tuple(role_by_verb.get(verb, ())) if role_by_verb else ()
                  for verb in (bound_verbs or ())}
    verbs_known = bound_verbs is not None

    by_task: dict[str, list[Trace]] = {}
    for trace in traces:
        if not trace.task_id:
            continue
        by_task.setdefault(trace.task_id, []).append(trace)

    # (task_id, verb) -> accumulated stimulus and contributing traces
    pull: dict[tuple[str, str], float] = {}
    sources: dict[tuple[str, str], list[str]] = {}
    excluded: dict[tuple[str, str], set[str]] = {}
    depth: dict[str, int] = {}

    for task_id, task_traces in by_task.items():
        depth[task_id] = _chain_depth(task_traces)
        for trace in task_traces:
            recruited = TRACE_TRANSITIONS.get(trace.kind, ())
            if _answered(trace, recruited=recruited, peers=task_traces):
                continue
            weight = stimulus_for(trace, now=moment, policy=policy)
            if weight <= 0:
                continue
            for verb in recruited:
                pull_key = (task_id, verb)
                pull[pull_key] = pull.get(pull_key, 0.0) + weight
                sources.setdefault(pull_key, []).append(trace.artifact_id)
                if verb in DISTINCT_AUTHOR_VERBS and trace.author_role:
                    excluded.setdefault(pull_key, set()).add(trace.author_role)

    items: list[FrontierItem] = []
    blocked: list[FrontierItem] = []
    requests: list[RecruitmentRequest] = []
    reasons: set[str] = set()

    for (task_id, verb), weight in pull.items():
        key = work_key(task_id, verb)
        source_ids = tuple(sorted(set(sources.get((task_id, verb), ()))))
        excluded_roles = tuple(sorted(excluded.get((task_id, verb), set())))
        chain = depth.get(task_id, 0)

        if key in quarantined_set:
            reasons.add(REASON_QUARANTINED)
            blocked.append(
                FrontierItem(
                    work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                    source_artifact_ids=source_ids, chain_depth=chain,
                    reason_codes=(REASON_QUARANTINED,), dispatchable=False,
                )
            )
            continue

        if chain >= policy.max_chain_length:
            reasons.add(REASON_CHAIN_DEPTH_EXHAUSTED)
            blocked.append(
                FrontierItem(
                    work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                    source_artifact_ids=source_ids, chain_depth=chain,
                    reason_codes=(REASON_CHAIN_DEPTH_EXHAUSTED,), dispatchable=False,
                )
            )
            continue

        if verbs_known and verb not in verb_roles:
            reasons.add(REASON_UNBOUND_VERB)
            requests.append(
                RecruitmentRequest(task_id=task_id, role_verb=verb, stimulus=weight)
            )
            continue

        if weight < policy.threshold:
            reasons.add(REASON_BELOW_THRESHOLD)
            blocked.append(
                FrontierItem(
                    work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                    source_artifact_ids=source_ids, excluded_author_roles=excluded_roles,
                    chain_depth=chain, reason_codes=(REASON_BELOW_THRESHOLD,),
                    dispatchable=False,
                )
            )
            continue

        if task_id in blocked_tasks:
            reasons.add(REASON_UPSTREAM_BLOCKER)
            blocked.append(
                FrontierItem(
                    work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                    source_artifact_ids=source_ids, excluded_author_roles=excluded_roles,
                    chain_depth=chain, reason_codes=(REASON_UPSTREAM_BLOCKER,),
                    dispatchable=False,
                )
            )
            continue

        if budget_remaining_seconds is not None and budget_remaining_seconds < policy.min_item_seconds:
            reasons.add(REASON_BUDGET_EXHAUSTED)
            blocked.append(
                FrontierItem(
                    work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                    source_artifact_ids=source_ids, excluded_author_roles=excluded_roles,
                    chain_depth=chain, reason_codes=(REASON_BUDGET_EXHAUSTED,),
                    dispatchable=False,
                )
            )
            continue

        if verb in DISTINCT_AUTHOR_VERBS and verbs_known:
            roles = verb_roles.get(verb, ())
            if roles and not [role for role in roles if role not in excluded_roles]:
                reasons.add(REASON_NO_DISTINCT_AUTHOR)
                blocked.append(
                    FrontierItem(
                        work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                        source_artifact_ids=source_ids, excluded_author_roles=excluded_roles,
                        chain_depth=chain, reason_codes=(REASON_NO_DISTINCT_AUTHOR,),
                        dispatchable=False,
                    )
                )
                continue

        items.append(
            FrontierItem(
                work_key=key, task_id=task_id, role_verb=verb, stimulus=weight,
                source_artifact_ids=source_ids, excluded_author_roles=excluded_roles,
                chain_depth=chain,
            )
        )

    items.sort(key=lambda item: (-item.stimulus, item.work_key))
    blocked.sort(key=lambda item: (-item.stimulus, item.work_key))
    requests.sort(key=lambda request: (-request.stimulus, request.task_id, request.role_verb))

    if len(items) > policy.max_frontier_items:
        reasons.add(REASON_FRONTIER_TRUNCATED)
        items = items[: policy.max_frontier_items]

    if not items and not requests and not blocked:
        reasons.add(REASON_IDLE_NO_STIMULUS)

    return WorkFrontier(
        items=tuple(items),
        blocked=tuple(blocked),
        quarantined_work_keys=quarantined,
        recruitment_requests=tuple(requests),
        reason_codes=tuple(sorted(reasons)),
    )


def select_work(
    frontier: WorkFrontier,
    *,
    agent_verbs: Iterable[str],
    agent_role: str = "",
    prefer: Iterable[str] = (),
) -> FrontierItem | None:
    """An agent picks its own next task from the medium.

    Deterministic: highest stimulus first, then the agent's own preference order,
    then work key. No Director call, no random draw, so a replay over the same
    board state reproduces the same choice.
    """
    verbs = {str(verb) for verb in agent_verbs}
    if not verbs:
        return None
    preference = [str(verb) for verb in prefer]
    candidates = [
        item
        for item in frontier.dispatchable
        if item.role_verb in verbs and agent_role not in item.excluded_author_roles
    ]
    if not candidates:
        return None

    def rank(item: FrontierItem) -> tuple[float, int, str]:
        try:
            index = preference.index(item.role_verb)
        except ValueError:
            index = len(preference)
        return (-item.stimulus, index, item.work_key)

    return sorted(candidates, key=rank)[0]


def reinforcement_ratio(
    frontier: WorkFrontier, *, task_id: str, role_verb: str
) -> float:
    """How hard the medium is pulling for one verb versus the colony median.

    Read-only diagnostic: a ratio well above 1 means a task is under-served and
    a specialist there would do the most good. It never changes the frontier.
    """
    key = work_key(task_id, role_verb)
    target = next((item.stimulus for item in frontier.items if item.work_key == key), 0.0)
    values = sorted(item.stimulus for item in frontier.items)
    if not values:
        return 0.0
    median = values[len(values) // 2]
    if median <= 0:
        return 0.0
    return target / median
