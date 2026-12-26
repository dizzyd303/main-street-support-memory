"""Main Street Call Support Memory: ContextCon first slice.

Deterministic agent shell over a governed ContextStore. Live mode uses Meko
MCP over HTTP and fails loud. Local dev mode is explicit and labeled NOT MEKO.
No LLM is wired in this slice; agent decisions are mechanical rules so the
memory, provenance, trace, and owner gate can be proven without model cost.
"""
from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Protocol

APP_DIR = Path(__file__).resolve().parent
DEFAULT_MEKO_URL = "https://mcp.mekodata.ai/mcp"


class ContextStoreError(RuntimeError):
    pass


@dataclass
class Record:
    text: str
    source: str = "unknown"
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trace:
    trace_id: str
    proposed_by: str
    proposal: str
    evidence: list[str]
    authority: str
    action: str
    outcome: str


class ContractError(ValueError):
    """A typed contract or seed schema violation. Fail loud, never guess."""


KNOWN_EQUIPMENT = frozenset({
    "washer", "dryer", "refrigerator", "dishwasher", "oven",
    "water_heater", "furnace", "air_conditioner",
})
KNOWN_AGENTS = frozenset({"support-agent", "owner-agent", "receptionist-agent"})


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{field_name} must be a non-empty string")
    return value


def _require_exact_keys(raw: dict[str, Any], expected: set[str], where: str) -> None:
    keys = set(raw)
    if keys != expected:
        missing = sorted(expected - keys)
        extra = sorted(keys - expected)
        raise ContractError(
            f"{where} schema keys mismatch: missing={missing} extra={extra}")


@dataclass(frozen=True)
class EvidenceSpan:
    """An excerpt of the original customer text. Synthetic spans and
    offset-free evidence are contract violations."""

    text: str
    start: int
    end: int

    def __post_init__(self) -> None:
        _require_str(self.text, "evidence.text")
        if (not isinstance(self.start, int) or isinstance(self.start, bool)
                or not isinstance(self.end, int) or isinstance(self.end, bool)):
            raise ContractError("evidence.start and evidence.end must be integers")
        if not (0 <= self.start < self.end):
            raise ContractError("evidence span must satisfy 0 <= start < end")
        if self.end - self.start != len(self.text):
            raise ContractError("evidence span length must match excerpt length")


@dataclass(frozen=True)
class SafetyClassification:
    classification: str  # hazard | safe | unknown
    hazard_type: str
    appliance: str | None
    polarity: str  # affirmed | negated | unknown
    evidence: tuple[EvidenceSpan, ...]
    action: str  # escalate | proceed
    basis: str  # hazard_evidence | explicit_negation | validated_benign |
    #             known_symptom | uncertainty | unrecognized_residual

    def __post_init__(self) -> None:
        if self.classification not in ("hazard", "safe", "unknown"):
            raise ContractError(f"safety.classification invalid: {self.classification!r}")
        _require_str(self.hazard_type, "safety.hazard_type")
        if self.appliance is not None and self.appliance not in KNOWN_EQUIPMENT:
            raise ContractError(f"safety.appliance invalid: {self.appliance!r}")
        if self.polarity not in ("affirmed", "negated", "unknown"):
            raise ContractError(f"safety.polarity invalid: {self.polarity!r}")
        if self.action not in ("escalate", "proceed"):
            raise ContractError(f"safety.action invalid: {self.action!r}")
        if not isinstance(self.evidence, tuple) or any(
                not isinstance(span, EvidenceSpan) for span in self.evidence):
            raise ContractError("safety.evidence must contain original-text spans")
        if self.classification in ("hazard", "safe") and not self.evidence:
            raise ContractError("hazard/safe safety classification requires evidence")
        allowed_basis = {
            "hazard": {"hazard_evidence"},
            "safe": {"explicit_negation", "validated_benign", "known_symptom"},
            "unknown": {"uncertainty", "unrecognized_residual"},
        }
        if self.basis not in allowed_basis[self.classification]:
            raise ContractError(
                f"safety.basis {self.basis!r} cannot justify {self.classification!r}")
        if self.classification in ("hazard", "unknown") and self.action != "escalate":
            raise ContractError("hazard/unknown safety classification must escalate")
        if self.classification == "safe" and self.action != "proceed":
            raise ContractError("safe safety classification must proceed")
        if self.classification == "hazard" and self.polarity != "affirmed":
            raise ContractError("hazard safety classification must be affirmed")
        if self.classification == "unknown" and self.polarity != "unknown":
            raise ContractError("unknown safety classification polarity must be unknown")


@dataclass(frozen=True)
class SymptomObservation:
    """One observed symptom proposition, with polarity preserved."""

    symptom: str
    polarity: str  # affirmed | negated
    equipment: str
    evidence: EvidenceSpan

    def __post_init__(self) -> None:
        _require_str(self.symptom, "symptom.symptom")
        if not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", self.symptom):
            raise ContractError(f"symptom.symptom invalid: {self.symptom!r}")
        if self.polarity not in ("affirmed", "negated"):
            raise ContractError(f"symptom.polarity invalid: {self.polarity!r}")
        if self.equipment not in KNOWN_EQUIPMENT:
            raise ContractError(f"symptom.equipment invalid: {self.equipment!r}")
        if not isinstance(self.evidence, EvidenceSpan):
            raise ContractError("symptom.evidence must be an EvidenceSpan")


@dataclass(frozen=True)
class SymptomAlternative:
    symptom: str
    polarity: str
    aliases: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_str(self.symptom, "symptom_alternative.symptom")
        if not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", self.symptom):
            raise ContractError(
                f"symptom_alternative.symptom invalid: {self.symptom!r}")
        if self.polarity not in ("affirmed", "negated"):
            raise ContractError(
                f"symptom_alternative.polarity invalid: {self.polarity!r}")
        if (not isinstance(self.aliases, tuple) or not self.aliases
                or any(not isinstance(alias, str) or not alias.strip()
                       for alias in self.aliases)):
            raise ContractError(
                "symptom_alternative.aliases must be non-empty strings")


@dataclass(frozen=True)
class SymptomGroup:
    role: str  # primary | context
    alternatives: tuple[SymptomAlternative, ...]

    def __post_init__(self) -> None:
        if self.role not in ("primary", "context"):
            raise ContractError(f"symptom_group.role invalid: {self.role!r}")
        if (not isinstance(self.alternatives, tuple) or not self.alternatives
                or any(not isinstance(alt, SymptomAlternative)
                       for alt in self.alternatives)):
            raise ContractError(
                "symptom_group.alternatives must be SymptomAlternative values")


@dataclass(frozen=True)
class IntentEntities:
    equipment: str | None = None
    equipments: tuple[str, ...] = ()
    date: str | None = None
    time: str | None = None
    issue_key: str | None = None
    symptom_observations: tuple[SymptomObservation, ...] = ()
    support_basis: str | None = None
    unknown_reason: str | None = None
    hazard_type: str | None = None

    def __post_init__(self) -> None:
        if self.equipment is not None and self.equipment not in KNOWN_EQUIPMENT:
            raise ContractError(f"intent.entities.equipment invalid: {self.equipment!r}")
        if (not isinstance(self.equipments, tuple)
                or any(item not in KNOWN_EQUIPMENT for item in self.equipments)
                or len(set(self.equipments)) != len(self.equipments)):
            raise ContractError("intent.entities.equipments must be unique known equipment")
        if self.equipment is not None and self.equipments != (self.equipment,):
            raise ContractError("intent.entities.equipment must match equipments")
        if self.date is not None and self.date not in (
                "monday", "tuesday", "wednesday", "thursday", "friday",
                "saturday", "sunday", "tomorrow", "today"):
            raise ContractError(f"intent.entities.date invalid: {self.date!r}")
        if self.time is not None and not re.fullmatch(
                r"(?:\d{1,2}(?::\d{2})?\s*(?:am|pm)|morning|afternoon|evening)",
                self.time):
            raise ContractError(f"intent.entities.time invalid: {self.time!r}")
        if self.issue_key is not None:
            _require_str(self.issue_key, "intent.entities.issue_key")
            if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.issue_key):
                raise ContractError("intent.entities.issue_key invalid")
        if (not isinstance(self.symptom_observations, tuple)
                or any(not isinstance(obs, SymptomObservation)
                       for obs in self.symptom_observations)):
            raise ContractError(
                "intent.entities.symptom_observations must be SymptomObservation values")
        if self.support_basis is not None and self.support_basis not in (
                "playbook_match", "known_condition"):
            raise ContractError("intent.entities.support_basis invalid")
        if self.unknown_reason is not None:
            _require_str(self.unknown_reason, "intent.entities.unknown_reason")
        if self.hazard_type is not None:
            _require_str(self.hazard_type, "intent.entities.hazard_type")


INTENT_OPERATIONS = {
    "safety": {"escalate"},
    "refund": {"issue_refund"},
    "price": {"quote"},
    "booking": {"create"},
    "price_booking": {"quote_and_book"},
    "support": {"diagnose"},
    "unknown": {"clarify"},
}
INTENT_REQUIRES_OWNER = {
    "safety": True, "refund": True, "price": True, "booking": True,
    "price_booking": True, "support": False, "unknown": True,
}


@dataclass(frozen=True)
class Intent:
    kind: str
    operation: str
    entities: IntentEntities = field(default_factory=IntentEntities)
    requires_owner: bool | None = None

    def __post_init__(self) -> None:
        if self.kind not in INTENT_OPERATIONS:
            raise ContractError(f"intent.kind invalid: {self.kind!r}")
        if self.operation not in INTENT_OPERATIONS[self.kind]:
            raise ContractError(
                f"intent.operation {self.operation!r} invalid for kind {self.kind!r}")
        if not isinstance(self.entities, IntentEntities):
            raise ContractError("intent.entities must be IntentEntities")
        derived = INTENT_REQUIRES_OWNER[self.kind]
        if self.requires_owner is None:
            object.__setattr__(self, "requires_owner", derived)
        elif not isinstance(self.requires_owner, bool) or self.requires_owner != derived:
            raise ContractError(
                f"intent.requires_owner must be derived value {derived} for {self.kind}")
        if self.kind == "support":
            if self.entities.support_basis is None:
                raise ContractError("support intent requires positive support evidence")
            if self.entities.support_basis == "playbook_match" and not (
                    self.entities.issue_key
                    and self.entities.symptom_observations):
                raise ContractError(
                    "playbook support intent requires issue_key and observations")
            if self.entities.support_basis == "known_condition" and not (
                    self.entities.equipment
                    and self.entities.symptom_observations):
                raise ContractError(
                    "known-condition support intent requires equipment and observations")
        if self.kind == "unknown" and not self.entities.unknown_reason:
            raise ContractError("unknown intent requires unknown_reason")
        if self.kind == "safety" and not self.entities.hazard_type:
            raise ContractError("safety intent requires hazard_type")


@dataclass(frozen=True)
class Issue:
    issue_key: str
    equipment: str
    canonical_issue: str
    fix: str
    safety: str
    symptom_groups: tuple[SymptomGroup, ...]
    required_symptom_groups: int
    source_agent: str | None = None

    def __post_init__(self) -> None:
        _require_str(self.issue_key, "issue.issue_key")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.issue_key):
            raise ContractError(f"issue.issue_key invalid: {self.issue_key!r}")
        if self.equipment not in KNOWN_EQUIPMENT:
            raise ContractError(f"issue.equipment invalid: {self.equipment!r}")
        _require_str(self.canonical_issue, "issue.canonical_issue")
        _require_str(self.fix, "issue.fix")
        _require_str(self.safety, "issue.safety")
        if (not isinstance(self.symptom_groups, tuple) or not self.symptom_groups
                or any(not isinstance(group, SymptomGroup)
                       for group in self.symptom_groups)):
            raise ContractError("issue.symptom_groups must be SymptomGroup values")
        primary = sum(1 for group in self.symptom_groups if group.role == "primary")
        if primary < 1:
            raise ContractError("issue.symptom_groups requires a primary group")
        if not isinstance(self.required_symptom_groups, int) or isinstance(
                self.required_symptom_groups, bool) or not (
                1 <= self.required_symptom_groups <= primary):
            raise ContractError("issue.required_symptom_groups out of range")
        if self.source_agent is not None and self.source_agent not in KNOWN_AGENTS:
            raise ContractError(f"issue.source_agent invalid: {self.source_agent!r}")


@dataclass(frozen=True)
class Authorization:
    required_role: str
    approval_required: bool

    def __post_init__(self) -> None:
        if self.required_role not in ("owner", "support-agent"):
            raise ContractError(
                f"policy.authorization.required_role invalid: {self.required_role!r}")
        if not isinstance(self.approval_required, bool):
            raise ContractError("policy.authorization.approval_required must be boolean")


POLICY_CONTRACTS = {
    "refund": ("issue_refund", "owner", True),
    "price_booking": ("quote_or_book", "owner", True),
    "support_process": ("solve_issue", "support-agent", False),
    "memory": ("write_fix", "support-agent", False),
    "escalation": ("escalate_consequential", "owner", True),
}


@dataclass(frozen=True)
class Policy:
    policy_id: str
    policy_type: str
    action: str
    text: str
    authorization: Authorization
    status: str
    version: int

    def __post_init__(self) -> None:
        for name in ("policy_id", "policy_type", "action", "text"):
            _require_str(getattr(self, name), f"policy.{name}")
        if not isinstance(self.authorization, Authorization):
            raise ContractError("policy.authorization must be an Authorization")
        expected = POLICY_CONTRACTS.get(self.policy_type)
        if expected is None:
            raise ContractError(f"policy.policy_type invalid: {self.policy_type!r}")
        if (self.action, self.authorization.required_role,
                self.authorization.approval_required) != expected:
            raise ContractError(
                f"policy {self.policy_type} action/authorization contract mismatch")
        if self.status not in ("active", "inactive", "draft"):
            raise ContractError(f"policy.status invalid: {self.status!r}")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ContractError("policy.version must be a positive integer")

    @classmethod
    def from_dict(cls, raw: Any, where: str = "policy") -> "Policy":
        if not isinstance(raw, dict):
            raise ContractError(f"{where} must be an object")
        _require_exact_keys(raw, {"policy_id", "policy_type", "action", "text",
                                  "authorization", "status", "version"}, where)
        auth = raw["authorization"]
        if not isinstance(auth, dict):
            raise ContractError(f"{where}.authorization must be an object")
        _require_exact_keys(auth, {"required_role", "approval_required"},
                            f"{where}.authorization")
        try:
            return cls(raw["policy_id"], raw["policy_type"], raw["action"],
                       raw["text"],
                       Authorization(auth["required_role"],
                                     auth["approval_required"]),
                       raw["status"], raw["version"])
        except ContractError as exc:
            raise ContractError(f"{where}: {exc}") from exc


@dataclass(frozen=True)
class MemoryIdentity:
    record_type: str
    issue_key: str
    source_agent: str
    synthetic: bool

    def __post_init__(self) -> None:
        if self.record_type not in ("solved_fix", "prior_fix",
                                    "taught_fix_confirmation"):
            raise ContractError(f"memory.record_type invalid: {self.record_type!r}")
        _require_str(self.issue_key, "memory.issue_key")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.issue_key):
            raise ContractError("memory.issue_key invalid")
        if self.source_agent not in ("support-agent", "owner-agent"):
            raise ContractError(f"memory.source_agent invalid: {self.source_agent!r}")
        if self.synthetic is not True:
            raise ContractError("memory.synthetic must be true")

# Typed owner action contract: acknowledgement is not approval, and
# teaching is its own explicit action. Validated inside Shop so no
# caller (HTTP included) can collapse actions into one boolean.
OWNER_ITEM_ACTIONS: dict[str, frozenset[str]] = {
    "safety": frozenset({"acknowledge", "reject"}),
    "unknown_issue": frozenset({"acknowledge", "teach_and_resolve", "reject"}),
    "clarification": frozenset({"acknowledge", "teach_and_resolve", "reject"}),
    "unknown_intent": frozenset({"acknowledge", "teach_and_resolve", "reject"}),
    "price": frozenset({"approve", "reject"}),
    "booking": frozenset({"approve", "reject"}),
    "policy": frozenset({"approve", "reject"}),
    "price_or_booking": frozenset({"approve", "reject"}),
}
OWNER_ACTIONS = frozenset(
    {"approve", "acknowledge", "teach_and_resolve", "reject"})


@dataclass(frozen=True)
class OwnerAction:
    """One owner decision, discriminated by item kind."""

    item_kind: str
    action: str

    def __post_init__(self) -> None:
        allowed = OWNER_ITEM_ACTIONS.get(self.item_kind)
        if allowed is None:
            raise ContractError(f"owner item kind invalid: {self.item_kind!r}")
        if self.action not in OWNER_ACTIONS:
            raise ContractError(f"owner action invalid: {self.action!r}")
        if self.action not in allowed:
            raise ContractError(
                f"owner action {self.action!r} not permitted for "
                f"{self.item_kind!r} item; permitted: {sorted(allowed)}")


# Context authority gate: every memory/knowledge read passes one typed
# gate. Level is explicit; text never supplies authority.
AUTHORITY_LEVELS = {"refused": 0, "evidence_only": 1,
                    "trusted_fix": 2, "owner_confirmed": 3}


@dataclass(frozen=True)
class AuthorityGateDecision:
    level: str
    allowed_use: str
    reason: str
    purpose: str
    issue_key: str | None = None
    source_agent: str | None = None
    record_type: str | None = None

    def __post_init__(self) -> None:
        if self.level not in AUTHORITY_LEVELS:
            raise ContractError(f"authority level invalid: {self.level!r}")
        expected = {"refused": "none", "evidence_only": "evidence",
                    "trusted_fix": "reuse_fix",
                    "owner_confirmed": "reuse_fix"}[self.level]
        if self.allowed_use != expected:
            raise ContractError(
                f"authority level {self.level!r} allows {expected!r}, "
                f"not {self.allowed_use!r}")
        _require_str(self.reason, "authority.reason")
        _require_str(self.purpose, "authority.purpose")

    @property
    def rank(self) -> int:
        return AUTHORITY_LEVELS[self.level]


# Fulfillment ledger: closure only when all five criteria receipted.
FULFILLMENT_CRITERIA = ("captured", "authority_checked", "action_taken",
                        "receipt_recorded", "customer_outcome_confirmed")


@dataclass
class FulfillmentEntry:
    fulfillment_id: str
    kind: str
    customer_id: str = ""
    receipts: dict[str, str] = field(default_factory=dict)
    receipt_history: list[dict[str, str]] = field(default_factory=list)
    status: str = "open"
    # How closure was earned: a real customer confirmation, or an
    # administrative closure of a customerless entry. The two are
    # never conflated; administrative closure receipts no customer
    # criterion.
    closure_basis: str = ""

    def __post_init__(self) -> None:
        _require_str(self.fulfillment_id, "fulfillment.id")
        _require_str(self.kind, "fulfillment.kind")
        if self.status not in ("open", "closed", "closed_administrative"):
            raise ContractError(f"fulfillment status invalid: {self.status!r}")
        unknown = set(self.receipts) - set(FULFILLMENT_CRITERIA)
        if unknown:
            raise ContractError(f"fulfillment criteria unknown: {sorted(unknown)}")

    @property
    def missing(self) -> list[str]:
        return [c for c in FULFILLMENT_CRITERIA if c not in self.receipts]

    def receipt(self, criterion: str, receipt: str) -> None:
        if criterion not in FULFILLMENT_CRITERIA:
            raise ContractError(f"fulfillment criterion invalid: {criterion!r}")
        _require_str(receipt, "fulfillment.receipt")
        if self.status != "open":
            raise ContractError("fulfillment already closed; receipts are final")
        # Ledger appends: a later receipt (retry success) supersedes
        # the current value, history keeps every receipt in order.
        self.receipt_history.append({"criterion": criterion,
                                     "receipt": receipt})
        self.receipts[criterion] = receipt

    def close(self) -> None:
        if self.missing:
            raise ContractError(
                "fulfillment cannot close; missing criteria: "
                + ", ".join(self.missing))
        self.status = "closed"
        self.closure_basis = "customer_confirmed"

    def as_dict(self) -> dict[str, Any]:
        return {"fulfillment_id": self.fulfillment_id, "kind": self.kind,
                "customer_id": self.customer_id, "status": self.status,
                "receipts": dict(self.receipts),
                "receipt_history": list(self.receipt_history),
                "missing": self.missing,
                "closure_basis": self.closure_basis,
                "closed": self.status != "open"}


# Attention queue / panel manifest: typed panel contracts, queue ordered
# by attention need (safety first), then arrival sequence.
ATTENTION_PRIORITY = {"safety": 0, "policy": 1, "price_or_booking": 2,
                      "price": 2, "booking": 2, "unknown_issue": 3,
                      "unknown_intent": 3, "clarification": 4}


@dataclass(frozen=True)
class PanelManifestEntry:
    panel: str
    owner: str
    inputs: tuple[str, ...]
    action: str
    gate: str

    def __post_init__(self) -> None:
        for name in ("panel", "owner", "action", "gate"):
            _require_str(getattr(self, name), f"panel.{name}")
        if not self.inputs or not all(
                isinstance(i, str) and i.strip() for i in self.inputs):
            raise ContractError("panel.inputs must be non-empty strings")


# Declared decision rules over typed fields. Extraction (regex) fills the
# contract at the edge; these tables, not raw text, decide the route.
SAFETY_DECISION_RULES = (
    {"classification": "hazard", "action": "escalate"},
    {"classification": "unknown", "action": "escalate"},
    {"classification": "safe", "action": "proceed"},
)
INTENT_DECISION_RULES = (
    {"kind": "safety", "route": "owner_emergency", "requires_owner": True},
    {"kind": "refund", "route": "policy_gate", "requires_owner": True},
    {"kind": "price", "route": "owner_queue", "requires_owner": True},
    {"kind": "booking", "route": "owner_queue", "requires_owner": True},
    {"kind": "price_booking", "route": "owner_queue", "requires_owner": True},
    {"kind": "unknown", "route": "owner_queue", "requires_owner": True},
    {"kind": "support", "route": "support", "requires_owner": False},
)
POLICY_DECISION_RULES = (
    {"policy_type": "refund", "status": "active", "approval_required": True,
     "decision": "hold_for_owner"},
    {"policy_type": "refund", "status": "active", "approval_required": False,
     "decision": "hold_for_owner"},  # consequential money move; schema/text conflict fails safe
)


def safety_action(classification: SafetyClassification) -> str:
    for rule in SAFETY_DECISION_RULES:
        if rule["classification"] == classification.classification:
            return rule["action"]
    raise ContractError(f"no safety rule for {classification.classification!r}")


def intent_route(intent: Intent) -> str:
    for rule in INTENT_DECISION_RULES:
        if rule["kind"] == intent.kind:
            return rule["route"]
    raise ContractError(f"no intent rule for {intent.kind!r}")


def evaluate_policy(policy: Policy | None, intent: Intent) -> str:
    """Structured policy decision. Retrieved prose is evidence only."""
    if intent.kind != "refund":
        return "not_applicable"
    if policy is None or policy.status != "active" or policy.policy_type != "refund":
        return "escalate_no_active_policy"
    for rule in POLICY_DECISION_RULES:
        if (rule["policy_type"] == policy.policy_type
                and rule["status"] == policy.status
                and rule["approval_required"] == policy.authorization.approval_required):
            return rule["decision"]
    return "escalate_no_active_policy"


class ContextStore(Protocol):
    label: str

    def search(self, query: str, agent_id: str) -> list[Record]: ...

    def search_issue_key(self, issue_key: str, agent_id: str) -> list[Record]: ...
    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]: ...
    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any], reasoning: str = "",
                         plan: list[str] | None = None) -> dict[str, Any]: ...
    def promote_memory(self, memory_id: str, agent_id: str) -> dict[str, Any]: ...
    def upload_knowledge(self, filename: str, content: bytes, agent_id: str) -> dict[str, Any]: ...
    def search_knowledge(self, query: str, agent_id: str) -> list[Record]: ...
    def put_artifact(self, filename: str, content: bytes, content_type: str,
                     agent_id: str) -> dict[str, Any]: ...
    def get_artifact(self, content_hash: str, agent_id: str) -> bytes: ...


STOPWORDS = {
    "a", "an", "and", "are", "at", "be", "but", "by", "can", "do", "does",
    "for", "from", "has", "have", "i", "in", "is", "it", "its", "me", "my",
    "no", "not", "of", "on", "or", "our", "please", "so", "still", "that",
    "the", "there", "this", "to", "try", "tries", "trying", "was", "we",
    "when", "will", "with", "you", "your",
}
SYNONYMS = {
    "hums": "hum", "humming": "hum", "hummed": "hum",
    "empty": "drain", "empties": "drain", "emptying": "drain",
    "drains": "drain", "draining": "drain", "drained": "drain",
    "laundry": "washer", "washing": "washer",
    "fridge": "refrigerator", "freezer": "refrigerator",
    "leaking": "leak", "leaks": "leak", "leaked": "leak",
    "sitting": "standing", "sits": "standing", "sit": "standing",
    "clogged": "drain", "clog": "drain", "clogs": "drain", "pooling": "standing", "pooled": "standing",
    "droning": "hum", "drone": "hum", "buzzing": "hum", "buzzes": "hum",
    "buzz": "hum", "tub": "washer", "full": "standing", "stays": "standing",
    "stay": "standing", "remains": "standing", "won": "will",
}
EQUIPMENT = {
    "washer": ("washer", "laundry machine", "washing machine", "tub"),
    "dryer": ("dryer",),
    "refrigerator": ("refrigerator", "fridge", "freezer"),
    "dishwasher": ("dishwasher",),
    "oven": ("oven", "stove", "range"),
    "water_heater": ("water heater",),
    "furnace": ("furnace",),
    "air_conditioner": ("air conditioner", "air conditioning", "ac unit"),
}
SAFETY_PATTERNS = [
    r"\bsmoke\b", r"\bfire\b", r"\bflames?\b",
    r"\bspark(?:s|ed|ing)?\b", r"\bburning\b", r"burnt smell",
    r"\bflood(?:ing|ed)?\b", r"\belectrical\b", r"\belectric\b",
    r"\bshock\b", r"\bzap(?:ped)?\b", r"carbon monoxide", r"\bco alarm\b",
    r"\bpropane\b", r"smell (?:of )?(?:gas|propane|rubber|burning)",
    r"gas (?:smell|leak)", r"leaking gas",
    r"water[^.?!]{0,40}\boutlet\b", r"\boutlet\b[^.?!]{0,40}water",
    r"(?:clogged vent|vent[^.?!]{0,20}clogged)[^.?!]{0,60}\bhot\b", r"\bhot\b[^.?!]{0,60}(?:clogged vent|vent[^.?!]{0,20}clogged)",
    r"rubber[^.?!]{0,40}\bhot\b", r"\bco detector\b", r"carbon monoxide detector",
    r"\boverheat(?:ing|ed|s)?\b", r"\bscorch(?:ed|ing)?\b", r"burn mark",
    r"water[^.?!]{0,40}(?:power cord|plug|cord)", r"(?:power cord|plug)[^.?!]{0,40}water",
    # Hazard phrasings customers actually use.
    r"rotten eggs?", r"smell[^.?!]{0,30}\b(?:sulfur|sulphur)\b",
    r"\b(?:sulfur|sulphur)\b[^.?!]{0,30}smell",
    r"\bflash(?:es|ed)?\b[^.?!]{0,40}\b(?:socket|outlet|plug)\b",
    r"\b(?:socket|outlet|plug)\b[^.?!]{0,40}\bflash(?:es|ed)?\b",
    r"\barc(?:ing|ed|s)?\b[^.?!]{0,30}\b(?:socket|outlet|plug|wire)\b",
    r"\bwet\b[^.?!]{0,30}\b(?:plug|outlet|socket|power cord|cord)\b",
    r"\b(?:plug|outlet|socket|power cord|cord)\b[^.?!]{0,30}\bwet\b",
    r"\b(?:tripped|trips|tripping|keeps tripping)\b[^.?!]{0,30}\bbreaker\b",
    r"\bbreaker\b[^.?!]{0,30}\b(?:tripped|trips|tripping)\b",
    r"(?:blocked|clogged)\s+(?:dryer\s+)?vent[^.?!]{0,60}\bhot\b",
    r"vent[^.?!]{0,20}(?:blocked|clogged)[^.?!]{0,60}\bhot\b",
    r"\bhot\b[^.?!]{0,60}(?:blocked|clogged)\s+(?:dryer\s+)?vent",
    r"\bhot\b[^.?!]{0,60}vent[^.?!]{0,20}(?:blocked|clogged)",
    # Jolt needs electric context (spin-up jolting is mechanical), faint
    # needs smell/odor, headache needs gas/furnace/leak context.
    r"\bjolt(?:ed|s)?\b[^.?!]{0,30}\b(?:outlet|socket|plug|wire|cord|breaker)\b",
    r"\b(?:outlet|socket|plug|wire|cord|breaker)\b[^.?!]{0,30}\bjolt(?:ed|s)?\b",
    r"\bjolted me\b", r"\b(?:got|gave me|felt) (?:a )?jolt\b",
    r"\bfaint\b[^.?!]{0,20}\b(?:smell|odor|odour)\b",
    r"\b(?:smell|odor|odour)\b[^.?!]{0,20}\bfaint\b",
    r"\b(?:dizzy|dizziness|lightheaded|light-headed|nauseous|nausea)\b[^.?!]{0,60}\b(?:furnace|gas|carbon monoxide|leak\w*|dryer|water heater|oven|stove|range)\b",
    r"\b(?:furnace|gas|carbon monoxide|leak\w*|dryer|water heater|oven|stove|range)\b[^.?!]{0,60}\b(?:dizzy|dizziness|lightheaded|light-headed|nauseous|nausea)\b",
    r"\bheadache\b[^.?!]{0,60}\b(?:furnace|gas|carbon monoxide|leak\w*|oven|stove|range)\b",
    r"\b(?:furnace|gas|carbon monoxide|leak\w*|oven|stove|range)\b[^.?!]{0,60}\bheadache\b",
    r"\b(?:fainted|fainting|passed out|blacked out)\b[^.?!]{0,60}\b(?:furnace|gas|carbon monoxide|oven|stove|range|dryer|water heater)\b",
    r"\b(?:furnace|gas|carbon monoxide|oven|stove|range|dryer|water heater)\b[^.?!]{0,60}\b(?:fainted|fainting|passed out|blacked out)\b",
    r"\b(?:furnace|water heater|gas dryer)\b[^.?!]{0,30}\bleak\w*\b",
    r"\bleak\w*\b[^.?!]{0,30}\b(?:furnace|water heater|gas dryer)\b",
]
PRICE_PATTERNS = [
    r"\bprice\b", r"\bcost\b", r"\bcharges?\b", r"how much", r"\bquote\b",
    r"\bfees?\b", r"\brates?\b", r"\$\s*\d", r"what'?s the damage",
    r"what would (?:that|it) run", r"\bestimates?\b", r"\bballpark\b",
    r"what(?:'ll| will| would| does| did)?\s+(?:it|that|this)\s+run\b",
    r"\brun me\b", r"what(?:'s| is) it gonna (?:cost|run)",
    r"is (?:the )?(?:service|it|repair) free", r"\bfree of charge\b", r"\brefunds?\b",
    r"money back",
]
BOOKING_PATTERNS = [
    r"\bbook(?:ing|ed)?\b", r"\bappointment\b", r"\bschedul\w*\b",
    r"come out", r"come by", r"\bvisit\b", r"fit me in",
    r"when can (?:someone|you|anyone) come", r"\breserve\b", r"\bslot\b",
    r"are you free", r"free next week", r"set something up",
    r"send someone", r"someone out on", r"\bon the \d{1,2}(?:st|nd|rd|th)\b",
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b[^.?!]{0,24}\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b",
    r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b[^.?!]{0,24}\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b",
    r"\b(?:tomorrow|today)\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b",
    r"\b(?:tomorrow|thursday|friday|monday|tuesday|wednesday|saturday|sunday)\s+(?:morning|afternoon|evening)\b",
    r"how soon can you (?:get here|come|fix)", r"house calls?", r"tech(?:nician)? (?:is )?available",
    r"how long until", r"need someone (?:today|tomorrow|now)", r"\bavailability\b",
    r"on the calendar", r"pencil me in", r"swing by", r"someone (?:today|tomorrow)",
    r"\bopenings?\b", r"squeeze me in", r"bring it in", r"drop it off",
    # Plain booking asks without the word booking.
    r"\bneed (?:a |an )?(?:technician|tech|repairman|serviceman)\b",
    r"\b(?:can|could|will) someone come\b",
    r"\bcome (?:on )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b",
    r"\bcome this (?:morning|afternoon|evening)\b",
    r"put me down for", r"\bservice calls?\b",
    r"\b(?:technician|tech) this (?:morning|afternoon|evening)\b",
    r"get me in (?:on )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b",
]


def _stem(word: str) -> str:
    for suffix in ("ing", "edly", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _terms(text: str) -> set[str]:
    terms = set()
    for raw in re.findall(r"[a-z0-9]+", text.lower()):
        term = SYNONYMS.get(raw, raw)
        term = SYNONYMS.get(term, _stem(term))
        if term not in STOPWORDS and len(term) > 2:
            terms.add(term)
    return terms


def _equipments(text: str) -> set[str]:
    lowered = text.lower()
    found = set()
    for name, aliases in EQUIPMENT.items():
        if any(re.search(rf"\b{re.escape(a)}\b", lowered) for a in aliases):
            found.add(name)
    # "washer dryer combo" is one unit type for our purposes, not mixed.
    if "washer dryer" in lowered or "washer-dryer" in lowered:
        found.discard("dryer")
    return found


def _equipment(text: str) -> str | None:
    found = _equipments(text)
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True)
class _Token:
    text: str
    normalized: str
    start: int
    end: int


_NEGATION_CUES = {
    "no", "not", "never", "without", "isn't", "aren't", "wasn't", "weren't",
    "doesn't", "don't", "didn't", "won't", "can't", "cannot", "isnt",
    "doesnt", "dont", "wont", "cant",
}
_ANOMALY_TERMS = {
    "vapor", "vapour", "fume", "fumes", "chemical", "tingling", "tingle",
    "numb", "numbness", "residue", "hissing", "melting", "melted",
    "discolored", "discoloured", "swollen", "odor", "odour", "smell",
    "strange", "weird", "mysterious", "unexplained", "unknown",
    "unsure", "uncertain",
}
_CONDITION_TERMS = {
    "noise", "loud", "rattling", "rattle", "fan", "light", "leak",
    "leaking", "stopped", "broken", "error", "vibration", "spin",
    "spinning", "humming", "buzzing", "droning", "cold", "heat",
    "heating", "drain", "draining", "clogged", "blocked", "hot",
}


def _tokens(text: str) -> list[_Token]:
    tokens = []
    for match in re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?|\d+", text):
        raw = match.group(0).lower()
        normalized = SYNONYMS.get(raw, raw)
        normalized = SYNONYMS.get(normalized, _stem(normalized))
        tokens.append(_Token(raw, normalized, match.start(), match.end()))
    return tokens


def _content_tokens(text: str) -> list[_Token]:
    return [tok for tok in _tokens(text)
            if tok.text in _NEGATION_CUES or tok.normalized not in STOPWORDS]


def _alias_tokens(alias: str) -> tuple[str, ...]:
    return tuple(tok.normalized for tok in _content_tokens(alias)
                 if tok.text not in _NEGATION_CUES)


def _clause_break_between(text: str, left: _Token, right: _Token) -> bool:
    return any(mark in text[left.end:right.start] for mark in ",.;:!? " if mark in ",.;:!?") \
        or " but " in text[left.end:right.start].lower()


def _negation_in_scope(text: str, tokens: list[_Token], start_idx: int,
                       end_idx: int) -> bool:
    """Negation cue scoping the matched tokens, clause-local."""
    matched = tokens[start_idx:end_idx]
    if any(tok.text in _NEGATION_CUES for tok in matched):
        return True
    for idx in range(start_idx - 1, max(-1, start_idx - 6), -1):
        if _clause_break_between(text, tokens[idx], tokens[idx + 1]):
            break
        if tokens[idx].text in _NEGATION_CUES:
            return True
        # A cue scopes its own proposition only. Crossing another
        # content token means the cue belonged to that proposition:
        # "won't drain with standing water" negates drain, and the
        # standing water after it stays affirmed. Only auxiliaries
        # and intensifiers may intervene ("not really cold").
        if tokens[idx].text not in ("really", "actually", "very", "so",
                                    "seem", "seems", "appear", "appears",
                                    "feel", "feels", "get", "gets"):
            break
    # Forward negation scopes a single-token symptom only through a
    # copula ("heat is not working") and only when the cue does not
    # introduce its own condition proposition. A conjunction or a
    # following condition verb owns the cue: "buzzing and not
    # draining" and "hums won't drain" negate drain, never the hum.
    if end_idx - start_idx == 1 and end_idx < len(tokens):
        cue = tokens[end_idx]
        if cue.text in _NEGATION_CUES and not _clause_break_between(
                text, tokens[end_idx - 1], cue):
            between = re.findall(r"[a-z']+",
                                 text[tokens[end_idx - 1].end:cue.start].lower())
            following = tokens[end_idx + 1] if end_idx + 1 < len(tokens) else None
            if (all(word in ("is", "was", "are", "were", "be", "been")
                    for word in between)
                    and not (following is not None and (
                        following.text in _CONDITION_TERMS
                        or following.normalized in _CONDITION_TERMS))):
                return True
    return False


def observe_symptoms(text: str, entry: Issue) -> tuple[SymptomObservation, ...]:
    """Extract typed symptom observations for one catalog issue.

    Polarity is part of the observation: "dryer is not cold" observes
    cold/negated and cannot satisfy a cold/affirmed alternative, while
    "dryer produces no heat" observes heat/negated. No issue-key
    exceptions; the same grammar serves first-solve and reuse.
    """
    tokens = _content_tokens(text)
    equipment = _equipment(text) or entry.equipment
    found: dict[tuple[str, str, int, int], SymptomObservation] = {}
    for group in entry.symptom_groups:
        for alternative in group.alternatives:
            for alias in alternative.aliases:
                alias_tokens = _alias_tokens(alias)
                if not alias_tokens:
                    continue
                width = len(alias_tokens)
                for idx in range(0, len(tokens)):
                    if tokens[idx].normalized != alias_tokens[0]:
                        continue
                    positions = [idx]
                    cursor = idx + 1
                    for wanted in alias_tokens[1:]:
                        while cursor < len(tokens) and tokens[cursor].text in _NEGATION_CUES:
                            cursor += 1
                        if cursor >= len(tokens) or tokens[cursor].normalized != wanted:
                            positions = []
                            break
                        positions.append(cursor)
                        cursor += 1
                    if not positions:
                        continue
                    window = [tokens[pos] for pos in positions]
                    end_idx = positions[-1] + 1
                    negated = _negation_in_scope(text, tokens, idx, end_idx)
                    alias_negated = any(
                        tok.text in _NEGATION_CUES for tok in _tokens(alias))
                    if alternative.symptom == "drain_failure":
                        following = [tok.normalized for tok in tokens[end_idx:end_idx + 3]]
                        if "problem" in following or "issue" in following:
                            polarity = "negated" if negated else "affirmed"
                        elif "fine" in following or "work" in following:
                            polarity = "negated"
                        else:
                            # Plain drain context, clogged, stopped, or a
                            # negated drain function all affirm the failure.
                            polarity = "affirmed"
                    elif alias_negated:
                        polarity = alternative.polarity
                    else:
                        polarity = "negated" if negated else "affirmed"
                    clause_start = max(text.rfind(mark, 0, window[0].start)
                                       for mark in ",.;:!?") + 1
                    clause = text[clause_start:window[-1].end].lower()
                    if (re.search(r"\b(?:room|house|kitchen|garage|basement)\b", clause)
                            and not _equipments(clause)):
                        continue
                    span = EvidenceSpan(text[window[0].start:window[-1].end],
                                        window[0].start, window[-1].end)
                    observation = SymptomObservation(
                        alternative.symptom, polarity, equipment, span)
                    key = (observation.symptom, observation.polarity,
                           span.start, span.end)
                    found[key] = observation
    # Prefer the longest evidence when aliases overlap on one symptom.
    observations = sorted(found.values(),
                          key=lambda obs: (obs.evidence.start,
                                           -(obs.evidence.end - obs.evidence.start)))
    kept: list[SymptomObservation] = []
    for observation in observations:
        if any(observation.symptom == other.symptom
               and observation.polarity == other.polarity
               and other.evidence.start <= observation.evidence.start
               and observation.evidence.end <= other.evidence.end
               for other in kept):
            continue
        kept.append(observation)
    return tuple(kept)


def _catalog_issues() -> tuple[Issue, ...]:
    raw = json.loads((APP_DIR / "seed.json").read_text())
    return tuple(_issue_from_entry(entry, f"seed.{section}[{i}]", section)
                 for section in ("playbook", "prior_fixes")
                 for i, entry in enumerate(raw[section]))


def _matched_issue(text: str, issues: tuple[Issue, ...] | None = None
                   ) -> tuple[Issue, tuple[SymptomObservation, ...]] | None:
    equipment = _equipment(text)
    for entry in issues or _catalog_issues():
        if equipment is not None and equipment != entry.equipment:
            continue
        observations = observe_symptoms(text, entry)
        if any(obs.symptom == alt.symptom and obs.polarity != alt.polarity
               and obs.equipment == entry.equipment
               for group in entry.symptom_groups if group.role == "primary"
               for alt in group.alternatives for obs in observations):
            continue
        matched_primary = 0
        for group in entry.symptom_groups:
            if group.role != "primary":
                continue
            satisfied = any(
                obs.symptom == alt.symptom and obs.polarity == alt.polarity
                and obs.equipment == entry.equipment
                for alt in group.alternatives for obs in observations)
            contradicted = any(
                obs.symptom == alt.symptom and obs.polarity != alt.polarity
                and obs.equipment == entry.equipment
                for alt in group.alternatives for obs in observations)
            # A contradictory observation ("heats fine" against a
            # no-heat fix, "not cold" against cold) defeats the group.
            if satisfied and not contradicted:
                matched_primary += 1
        if matched_primary >= entry.required_symptom_groups:
            return entry, observations
    return None


def _known_condition_observations(text: str) -> tuple[SymptomObservation, ...]:
    equipment = _equipment(text)
    if equipment is None:
        return ()
    tokens = _content_tokens(text)
    observations = []
    for idx, tok in enumerate(tokens):
        if tok.text in _CONDITION_TERMS or tok.normalized in _CONDITION_TERMS:
            negated = _negation_in_scope(text, tokens, idx, idx + 1)
            observations.append(SymptomObservation(
                "appliance_condition", "negated" if negated else "affirmed",
                equipment, EvidenceSpan(text[tok.start:tok.end], tok.start, tok.end)))
    return tuple(observations)


def _asks_price_or_booking(text: str) -> tuple[bool, bool]:
    lowered = text.lower()
    if re.search(r"(?:take|accept)\s+(?:card|credit|debit|cash|checks?)", lowered):
        lowered = re.sub(r"\bpay\w*\b", " ", lowered)
    return (any(re.search(p, lowered) for p in PRICE_PATTERNS),
            any(re.search(p, lowered) for p in BOOKING_PATTERNS))


# --- Contract extraction at the edge -------------------------------------
# Lexical extraction fills typed contracts. Decision code consumes
# SafetyClassification / Intent / Policy, never raw customer text. Safety
# is unknown by default: "safe" requires explicit validated evidence
# (a negated hazard, a validated benign relation, or a known symptom),
# and unrecognized residual anomaly/uncertainty escalates.

_NEGATED_HAZARD = re.compile(
    r"\b(?:not(?!\s+only\b)|no|never|nobody|no\s+one|isn'?t|aren'?t|wasn'?t|weren'?t|"
    r"doesn'?t|don'?t|without)\s+(?:really\s+|actually\s+)?"
    r"(?:have\s+|had\s+|get\s+|gets\s+|got\s+|see\s+|seen\s+|saw\s+|"
    r"notice\s+|noticed\s+)?(?:a\s+|any\s+)?"
    r"(?:gas\s+(?:problem|issue|leak|smell|odor|odour)|"
    r"(?:smell|odor|odour)\s+(?:like\s+|of\s+)?(?:gas|propane)|"
    r"leak\w*|jolt\w*|shock\w*|electrocut\w*|smoke|fire|spark\w*|burning smell)\b")
_UNCERTAINTY = re.compile(
    r"\b(?:is it safe|not sure (?:if )?(?:it'?s )?safe|unsafe|dangerous|"
    r"hazard\w*|could (?:this|it) hurt|should i unplug)\b")
_HAZARD_TYPES = (
    ("gas", ("gas", "propane", "rotten egg", "sulfur", "sulphur", "carbon monoxide", "co alarm", "co detector")),
    ("electrical", ("spark", "flash", "arc", "jolt", "shock", "zap", "outlet", "socket", "plug", "breaker", "electric")),
    ("fire", ("smoke", "fire", "flame", "burn", "scorch", "overheat", "hot")),
    ("water", ("flood", "wet", "water")),
    ("symptom", ("dizzy", "lightheaded", "nausea", "nauseous", "headache", "fainted", "fainting")),
)


def _span(text: str, match: re.Match[str]) -> EvidenceSpan:
    return EvidenceSpan(text[match.start():match.end()], match.start(), match.end())


def _benign_spans(text: str) -> tuple[list[EvidenceSpan], list[tuple[int, int]], list[EvidenceSpan]]:
    """Validated benign relations plus offset-preserving mask ranges.

    Returns (benign evidence, mask ranges, explicit-negation evidence).
    Masking replaces characters with spaces at the same offsets, so
    hazard evidence spans always cite the original text.
    """
    lowered = text.lower()
    benign: list[EvidenceSpan] = []
    masks: list[tuple[int, int]] = []
    negations: list[EvidenceSpan] = []
    for match in _NEGATED_HAZARD.finditer(lowered):
        span = _span(text, match)
        negations.append(span)
        masks.append((match.start(), match.end()))
    # Utility bill relation: mask only the fuel word, keep the bill.
    for match in re.finditer(r"\b(gas|electric|propane|utility|power)\s+bill\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(1), match.end(1)))
    # Ruled-out attribution: "headache from work, not the furnace".
    for match in re.finditer(
            r"\bnot\s+(?:the\s+|a\s+)?"
            r"(?:furnace|dryer|water heater|oven|stove|range|gas|propane)\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(), match.end()))
    # Fuel/power type relation: mask only the fuel word so a leaking
    # furnace/water heater still hits on the appliance noun.
    for match in re.finditer(
            r"\b(gas|propane|electric)(?:[-\s]powered)?\s+"
            r"(?:dryer|washer|oven|stove|range|furnace|water heater|grill)\b", lowered):
        if re.search(r"\bleak\w*\b", lowered[match.end():match.end() + 40]):
            continue
        benign.append(_span(text, match))
        masks.append((match.start(1), match.end(1)))
    for match in re.finditer(r"\b(?:gas|propane|electric)[-\s]powered\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(), match.end()))
    # Electrical fixture asserted sound: mask only the fixture noun so
    # proximity to unrelated water in another clause cannot fabricate
    # a water/electrical hazard relation. Hazard adjectives elsewhere
    # in the text still hit on their own evidence.
    for match in re.finditer(
            r"\b(outlet|socket|plug|cord|breaker)\s+(?:is\s+|looks\s+)?"
            r"(?:fine|ok|okay|normal|undamaged|dry)\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(1), match.end(1)))
    for match in re.finditer(r"\bburnt\s+out\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(), match.start() + 5))
    for match in re.finditer(r"\bpropane\s+grill\b[^.?!]{0,30}\bout of fuel\b", lowered):
        benign.append(_span(text, match))
        masks.append((match.start(), match.end()))
    # Mechanical/attributed relations already established as benign:
    # jolt on spin-up, headache attributed to loudness, faint humming.
    for pattern in (r"\bjolt\w*\b[^.?!]{0,30}\bspun\b",
                    r"\bheadache\b[^.?!]{0,60}\bloud\b",
                    r"\bfaint\b[^.?!]{0,20}\bhumming\b"):
        for match in re.finditer(pattern, lowered):
            benign.append(_span(text, match))
    return benign, masks, negations


def _masked(text: str, masks: list[tuple[int, int]]) -> str:
    chars = list(text.lower())
    for start, end in masks:
        for idx in range(start, min(end, len(chars))):
            chars[idx] = " "
    return "".join(chars)


_FIXTURE_FINE = re.compile(
    r"\b(outlet|socket|plug|cord|breaker)\s+(?:is\s+|looks\s+)?"
    r"(?:fine|ok|okay|normal|undamaged|dry)\b")
# Water accumulation located at a fixture, by name or by anaphoric
# pronoun ("pooling around it"). The locative relation is the typed
# evidence; water elsewhere in the sentence (standing in the drum)
# carries no such relation and fabricates nothing.
_FIXTURE_WATER_RELATION = re.compile(
    r"\b(water|puddle|pooling|dripping|leak\w*)\b[^.?!]{0,30}?"
    r"\b(around|near|by|under|onto|against|at)\s+"
    r"(it|them|that|the\s+(?:outlet|socket|plug|cord|breaker))\b")


def _fixture_water_hazard(text: str) -> EvidenceSpan | None:
    """Asserted-fine fixture plus water located at that fixture.

    Masking the fixture noun must not hide the second proposition:
    "outlet is fine, but water is pooling around it" escalates, while
    "outlet is fine, machine hums and water stands" does not, because
    the standing water has no locative relation to the fixture.
    """
    lowered = text.lower()
    if not _FIXTURE_FINE.search(lowered):
        return None
    for match in _FIXTURE_WATER_RELATION.finditer(lowered):
        prefix = lowered[max(0, match.start() - 20):match.start()]
        if re.search(r"\b(no|not|never|without)\s+(?:\w+\s+)?$", prefix):
            continue  # negated accumulation: "no water pooling around it"
        return _span(text, match)
    return None


def _hazard_span(text: str, masked: str) -> EvidenceSpan | None:
    lowered = text.lower()
    fuel_appliance = (r"(?:gas|propane)(?:[-\s]powered)?\s+"
                      r"(?:dryer|washer|oven|stove|range|furnace|water heater|grill)")
    for pattern in (rf"\b{fuel_appliance}\b[^.?!]{{0,30}}\bleak\w*\b",
                    rf"\bleak\w*\b[^.?!]{{0,30}}\b{fuel_appliance}\b"):
        match = re.search(pattern, masked)
        if match:
            return _span(text, match)
    for pattern in SAFETY_PATTERNS:
        match = re.search(pattern, masked)
        if match:
            return _span(text, match)
    match = re.search(r"\bgas\b", masked)
    return _span(text, match) if match else None



_HAZARD_TERMS = {
    "smoking": "fire", "melted": "electrical", "melting": "electrical",
    "exploded": "fire", "explosion": "fire",
    "electrocuted": "electrical", "electrocution": "electrical",
    "shocked": "electrical",
}


def _typed_hazard_span(text: str, masked: str) -> EvidenceSpan | None:
    """Hazard propositions as typed token/relation evidence, with
    negation polarity preserved. Covers smoking, melted, exploded,
    electrocuted, and a hot cord/plug/outlet relation."""
    tokens = _content_tokens(masked)
    for idx, tok in enumerate(tokens):
        if tok.text in _HAZARD_TERMS and not _negation_in_scope(
                masked, tokens, idx, idx + 1):
            return EvidenceSpan(text[tok.start:tok.end], tok.start, tok.end)
    for idx, tok in enumerate(tokens):
        if tok.text != "hot" or _negation_in_scope(masked, tokens, idx, idx + 1):
            continue
        for other in tokens[max(0, idx - 3):idx + 4]:
            if other.text in ("cord", "plug", "outlet", "socket", "wire"):
                start, end = min(tok.start, other.start), max(tok.end, other.end)
                return EvidenceSpan(text[start:end], start, end)
    return None


def classify_safety(text: str,
                    issues: tuple[Issue, ...] | None = None) -> SafetyClassification:
    """Extract a typed safety classification from raw text (edge only).

    Default is unknown/escalate. Safe requires explicit validated
    evidence and no unrecognized residual anomaly or uncertainty.
    """
    appliance = _equipment(text)
    benign, masks, negations = _benign_spans(text)
    masked = _masked(text, masks)
    hazard = (_fixture_water_hazard(text)
              or _typed_hazard_span(text, masked)
              or _hazard_span(text, masked))
    if hazard is not None:
        hazard_type = _HAZARD_TERMS.get(hazard.text.lower(), "other")
        for name, needles in _HAZARD_TYPES:
            if any(needle in hazard.text.lower() for needle in needles):
                hazard_type = name
                break
        result = SafetyClassification("hazard", hazard_type, appliance,
                                      "affirmed", (hazard,), "escalate",
                                      "hazard_evidence")
    else:
        uncertainty = _UNCERTAINTY.search(masked)
        residual = None
        for tok in _tokens(masked):
            if tok.text in _ANOMALY_TERMS:
                residual = EvidenceSpan(text[tok.start:tok.end], tok.start, tok.end)
                break
        matched = _matched_issue(text, issues)
        condition = _known_condition_observations(text)
        if uncertainty is not None:
            result = SafetyClassification(
                "unknown", "unknown", appliance, "unknown",
                (_span(text, uncertainty),), "escalate", "uncertainty")
        elif residual is not None:
            result = SafetyClassification(
                "unknown", "unknown", appliance, "unknown",
                (residual,), "escalate", "unrecognized_residual")
        elif matched is not None:
            evidence = tuple(obs.evidence for obs in matched[1]
                             if obs.polarity == "affirmed") or (matched[1][0].evidence,)
            result = SafetyClassification(
                "safe", "none", appliance or matched[0].equipment,
                "affirmed", evidence, "proceed", "known_symptom")
        elif negations:
            result = SafetyClassification(
                "safe", "none", appliance, "negated",
                tuple(negations), "proceed", "explicit_negation")
        elif benign or condition:
            evidence = tuple(benign) or tuple(obs.evidence for obs in condition)
            result = SafetyClassification(
                "safe", "none", appliance, "affirmed",
                evidence, "proceed", "validated_benign")
        else:
            tokens = _content_tokens(text)
            if tokens:
                first = tokens[0]
                evidence = (EvidenceSpan(text[first.start:first.end],
                                         first.start, first.end),)
            else:
                evidence = (EvidenceSpan(text[:1], 0, 1),) if text else ()
            result = SafetyClassification(
                "unknown", "unknown", appliance, "unknown",
                evidence, "escalate", "unrecognized_residual")
    if safety_action(result) != result.action:
        raise ContractError("safety rule table disagrees with classification")
    return result


def parse_intent(text: str,
                 issues: tuple[Issue, ...] | None = None) -> Intent:
    """Extract a typed intent from raw text (edge only).

    Support requires positive evidence: a catalog symptom match or a
    known appliance condition. Any other non-empty request is unknown
    and routes to the owner, including unrecognized consequential asks.
    """
    lowered = text.lower().strip()
    safety = classify_safety(text, issues)
    equipments = tuple(sorted(_equipments(text)))
    equipment = equipments[0] if len(equipments) == 1 else None
    day = re.search(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b", lowered)
    clock = re.search(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|morning|afternoon|evening)\b", lowered)
    matched = _matched_issue(text, issues)
    condition = _known_condition_observations(text)
    observations = matched[1] if matched else condition
    entities = IntentEntities(
        equipment=equipment, equipments=equipments,
        date=day.group(1) if day else None,
        time=clock.group(1) if clock else None,
        issue_key=matched[0].issue_key if matched else None,
        symptom_observations=observations,
        support_basis=("playbook_match" if matched else
                       "known_condition" if condition else None),
        hazard_type=safety.hazard_type if safety.classification != "safe" else None)
    words = {tok.text for tok in _tokens(text)}
    delete_data = bool(words & {"delete", "erase", "remove", "purge"}) and bool(
        words & {"data", "account", "records", "information", "history"})
    unrecognized_consequential = delete_data or bool(
        words & {"reimbursement", "reimburse", "compensation"})
    if safety.classification == "hazard":
        intent = Intent("safety", "escalate", entities)
    elif unrecognized_consequential:
        intent = Intent("unknown", "clarify", IntentEntities(
            equipment=equipment, equipments=equipments,
            unknown_reason="unrecognized_consequential",
            hazard_type=entities.hazard_type))
    elif re.search(r"\brefunds?\b|money back", lowered):
        intent = Intent("refund", "issue_refund", entities)
    else:
        asks_price, asks_booking = _asks_price_or_booking(text)
        if asks_price and asks_booking:
            intent = Intent("price_booking", "quote_and_book", entities)
        elif asks_price:
            intent = Intent("price", "quote", entities)
        elif asks_booking:
            intent = Intent("booking", "create", entities)
        elif entities.support_basis is not None:
            intent = Intent("support", "diagnose", entities)
        else:
            reason = "empty" if not lowered else "unrecognized"
            unknown_entities = IntentEntities(
                equipment=equipment, equipments=equipments,
                date=entities.date, time=entities.time,
                unknown_reason=reason, hazard_type=entities.hazard_type)
            intent = Intent("unknown", "clarify", unknown_entities)
    intent_route(intent)  # rule table must cover every kind
    return intent


class LocalDevStore:
    """Offline test store. Explicit opt-in only. This is NOT MEKO."""

    label = "LOCAL DEV STORE (NOT MEKO)"

    def __init__(self, seed: dict[str, Any]) -> None:
        validate_seed(seed)
        self.records: list[Record] = []
        for policy in seed["shop"]["policies"]:
            self.records.append(Record(f"POLICY: {policy['text']}", "synthetic-seed-policy",
                                       metadata={"policy_id": policy["policy_id"]}))
        for fix in seed["prior_fixes"]:
            provenance = fix["provenance"]
            self.records.append(Record(
                f"SOLVED FIX [{fix['issue_key']}]: {fix['canonical_issue']} -> {fix['fix']}",
                "memory", metadata={"provenance": provenance,
                                    "agent_id": fix["source_agent"],
                                    "record_type": "solved_fix",
                                    "issue_key": fix["issue_key"],
                                    "source_agent": fix["source_agent"],
                                    "synthetic": True}))
        self.conversations: list[dict[str, Any]] = []

    def search(self, query: str, agent_id: str, limit: int = 10) -> list[Record]:
        q = _terms(query)
        scored = []
        for rec in self.records:
            overlap = len(q & _terms(rec.text))
            if overlap:
                scored.append(Record(rec.text, rec.source, float(overlap), dict(rec.metadata)))
        return sorted(scored, key=lambda r: r.score, reverse=True)[:limit]

    def search_issue_key(self, issue_key: str, agent_id: str) -> list[Record]:
        """Deterministic lookup by structured issue_key metadata."""
        return [Record(r.text, r.source, 1.0, dict(r.metadata))
                for r in self.records
                if r.metadata.get("issue_key") == issue_key
                or (isinstance(r.metadata.get("provenance"), dict)
                    and r.metadata["provenance"].get("issue_key") == issue_key)]

    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]:
        memory_id = uuid.uuid4().hex[:12]
        metadata: dict[str, Any] = {"provenance": provenance,
                                    "agent_id": agent_id, "id": memory_id}
        for key in ("record_type", "issue_key", "source_agent", "synthetic",
                    "promoted", "original_memory_id", "confirmation_key"):
            if key in provenance:
                metadata[key] = provenance[key]
        self.records.append(Record(text, "memory", metadata=metadata))
        return {"stored": True, "store": self.label, "id": memory_id}

    def promote_memory(self, memory_id: str, agent_id: str) -> dict[str, Any]:
        # Deliberately does NOT mutate the stored record's metadata:
        # live Meko promotion (verified Dec 26, 2026) returns success
        # without later search results carrying promoted=true, so the
        # local store behaves the same way. Durable proof of a taught
        # fix promotion is the separate confirmation record Shop
        # writes after confirmed promotion, never this mutation.
        for rec in self.records:
            if rec.metadata.get("id") == memory_id:
                return {"promoted": True, "memory_id": memory_id, "store": self.label}
        raise ContextStoreError(f"Local memory {memory_id} not found for promotion (NOT MEKO)")

    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any], reasoning: str = "",
                         plan: list[str] | None = None) -> dict[str, Any]:
        self.conversations.append({"agent_id": agent_id, "input": user_text,
                                   "output": agent_text, "provenance": provenance,
                                   "reasoning": reasoning, "plan": plan or []})
        return {"stored": True, "store": self.label}

    def upload_knowledge(self, filename: str, content: bytes, agent_id: str) -> dict[str, Any]:
        text = content.decode("utf-8", errors="strict")
        digest = hashlib.sha256(content).hexdigest()
        if any(r.metadata.get("knowledge_hash") == digest for r in self.records):
            return {"already_uploaded": True, "content_hash": digest, "store": self.label}
        for line in text.splitlines():
            line = line.strip(" #-")
            if len(line) > 20:
                self.records.append(Record(f"KNOWLEDGE [{filename}]: {line}", "knowledge_base",
                                           metadata={"knowledge_hash": digest}))
        return {"already_uploaded": False, "content_hash": digest, "store": self.label,
                "state": "completed"}

    def search_knowledge(self, query: str, agent_id: str) -> list[Record]:
        return [r for r in self.search(query, agent_id) if r.source == "knowledge_base"]

    def put_artifact(self, filename: str, content: bytes, content_type: str,
                     agent_id: str) -> dict[str, Any]:
        digest = hashlib.sha256(content).hexdigest()
        out_dir = APP_DIR / "local_artifacts"
        out_dir.mkdir(exist_ok=True)
        safe_name = Path(filename).name or "artifact"
        path = out_dir / f"local-not-meko-{digest[:12]}-{safe_name}"
        path.write_bytes(content)
        return {"content_hash": digest, "store": self.label, "path": str(path)}

    def get_artifact(self, content_hash: str, agent_id: str) -> bytes:
        out_dir = APP_DIR / "local_artifacts"
        matches = sorted(out_dir.glob(f"local-not-meko-{content_hash[:12]}-*")) if out_dir.exists() else []
        if not matches:
            raise ContextStoreError(f"Local artifact not found for hash {content_hash} (NOT MEKO)")
        data = matches[0].read_bytes()
        if hashlib.sha256(data).hexdigest() != content_hash:
            raise ContextStoreError("Local artifact hash mismatch (NOT MEKO)")
        return data


Transport = Callable[[str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]]


def _urllib_transport(url: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()
    except urllib.error.URLError as exc:
        raise ContextStoreError(f"Meko MCP request failed: {exc.reason}") from exc


class MekoStore:
    """Meko MCP streamable-HTTP client (docs.mekodata.ai).

    Endpoint https://mcp.mekodata.ai/mcp, Bearer auth, User-Agent required,
    datapack_id passed on tool calls. Shapes below were verified against
    the live service; where live behavior differed from the docs, the
    comment at the call site says so.
    """

    label = "MEKO (live MCP)"

    def __init__(self, api_key: str | None = None, datapack: str | None = None,
                 url: str | None = None, transport: Transport | None = None,
                 upload_transport: Transport | None = None,
                 sleep: Callable[[float], None] | None = None,
                 allow_default_datapack: bool | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("MEKO_API_KEY", "")
        self.datapack = datapack or os.environ.get("MEKO_DATAPACK_ID") or os.environ.get("MEKO_DATAPACK_NAME", "")
        self.url = url or os.environ.get("MEKO_MCP_URL", DEFAULT_MEKO_URL)
        self.transport = transport or _urllib_transport
        self.upload_transport = upload_transport or _urllib_transport
        self.sleep = sleep or time.sleep
        self._session_id: str | None = None
        self._initialized = False
        self._next_id = 0
        self._conversation_ids: dict[str, str] = {}
        if not self.api_key:
            raise ContextStoreError(
                "MEKO_API_KEY is missing. Live mode requires a Meko API key placed "
                "in the environment. Refusing silent fallback to local memory. "
                "Use --local-dev only for offline tests (labeled NOT MEKO).")
        self.allow_default_datapack = (
            os.environ.get("MEKO_ALLOW_DEFAULT_DATAPACK") == "1"
            if allow_default_datapack is None else allow_default_datapack)
        if not self.datapack and not self.allow_default_datapack:
            raise ContextStoreError(
                "MEKO_DATAPACK_ID or MEKO_DATAPACK_NAME is missing. Live mode "
                "requires an explicit datapack so a run cannot silently switch "
                "packs. Set MEKO_ALLOW_DEFAULT_DATAPACK=1 only to deliberately "
                "use the account default datapack.")

    def _rpc(self, method: str, params: dict[str, Any] | None = None,
             notification: bool = False) -> Any:
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notification:
            payload["id"] = self._next_id
        if params is not None:
            payload["params"] = params
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "main-street-support-memory/0.1",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        status, resp_headers, raw = self.transport(self.url, headers, json.dumps(payload).encode())
        session = resp_headers.get("Mcp-Session-Id") or resp_headers.get("mcp-session-id")
        if session:
            self._session_id = session
        if status >= 400:
            raise ContextStoreError(f"Meko MCP HTTP {status} on {method}: {raw[:500]!r}")
        if notification:
            return None
        body = self._parse_body(raw, method)
        if not isinstance(body, dict):
            raise ContextStoreError(f"Malformed Meko MCP response on {method}: expected JSON object, got {type(body).__name__}")
        if "error" in body and body["error"]:
            raise ContextStoreError(f"Meko MCP error on {method}: {body['error']}")
        if "result" not in body:
            raise ContextStoreError(f"Malformed Meko MCP response on {method}: missing 'result' in {str(body)[:500]}")
        return body["result"]

    @staticmethod
    def _parse_body(raw: bytes, method: str) -> Any:
        text = raw.decode("utf-8", errors="strict") if raw else ""
        if not text.strip():
            raise ContextStoreError(f"Malformed Meko MCP response on {method}: empty body")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        # Streamable HTTP may answer as SSE: take the last data: line.
        data_lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        if not data_lines:
            raise ContextStoreError(f"Malformed Meko MCP response on {method}: not JSON or SSE: {text[:500]!r}")
        try:
            return json.loads(data_lines[-1])
        except json.JSONDecodeError as exc:
            raise ContextStoreError(f"Malformed Meko MCP SSE payload on {method}: {exc}") from exc

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "main-street-support-memory", "version": "0.1"},
        })
        self._rpc("notifications/initialized", {}, notification=True)
        self._initialized = True

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self._ensure_initialized()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if isinstance(result, dict) and result.get("isError"):
            raise ContextStoreError(f"Meko tool {name} returned isError: {str(result)[:500]}")
        return result

    @staticmethod
    def _tool_payload(result: Any, tool: str) -> Any:
        """Unwrap MCP content blocks. Fail loud on shapes we cannot read."""
        if isinstance(result, dict) and "structuredContent" in result:
            return result["structuredContent"]
        if isinstance(result, dict) and isinstance(result.get("content"), list):
            texts = [c.get("text") for c in result["content"]
                     if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)]
            if not texts:
                raise ContextStoreError(f"Malformed Meko {tool} result: no text content in {str(result)[:500]}")
            try:
                payload = json.loads(texts[0])
            except json.JSONDecodeError:
                return {"text": texts[0]}
            if isinstance(payload, dict) and payload.get("error"):
                raise ContextStoreError(f"Meko {tool} error: {payload}")
            return payload
        raise ContextStoreError(f"Malformed Meko {tool} result: unexpected shape {str(result)[:500]}")


    # Typed per-operation response schemas. Presence is not truth:
    # ok/stored/promoted/success false, malformed ID types, and wrong
    # field types are contract violations that fail loud.
    _OPERATION_SCHEMAS: dict[str, dict[str, Any]] = {
        "conversation_create": {
            "fields": {"conversation_id": "id", "id": "id", "ok": "bool"},
            "success": (("conversation_id",), ("id",))},
        "memory_add": {
            "fields": {"id": "id", "memory_id": "id", "results": "memory_results",
                       "stored": "bool", "ok": "bool", "success": "bool"},
            "success": (("id",), ("memory_id",), ("results",))},
        "memory_promote": {
            "fields": {"promoted": "bool", "inserted_ids": "id_list",
                       "memory_ids": "id_list", "results": "memory_results",
                       "ok": "bool", "success": "bool"},
            "success": (("promoted",), ("inserted_ids",), ("ok",), ("success",),
                        ("results",))},
        "conversation_add_message": {
            "fields": {"ok": "bool", "stored": "bool", "success": "bool",
                       "id": "id", "message_id": "id", "conversation_id": "id"},
            "success": (("ok",), ("stored",), ("success",), ("id",),
                        ("message_id",), ("conversation_id",))},
        "knowledgebase_upload_document": {
            "fields": {"already_uploaded": "bool", "upload_url": "str",
                       "presigned_url": "str", "url": "str", "key": "id",
                       "document_key": "id", "fields": "str_map",
                       "ok": "bool", "success": "bool"},
            "success": (("already_uploaded",), ("upload_url",),
                        ("presigned_url",), ("url",))},
        "knowledgebase_document_status": {
            "fields": {"state": "state", "ok": "bool", "success": "bool"},
            "success": (("state",),)},
        "datapack_list item": {
            "fields": {"datapack_id": "id", "id": "id",
                       "datapack_name": "str", "name": "str"},
            "success": (("datapack_id",), ("id",))},
        "artifact_put": {
            "fields": {"content_hash": "hash", "hash": "hash",
                       "ok": "bool", "success": "bool", "stored": "bool"},
            "success": (("content_hash",), ("hash",))},
        "artifact_get": {
            "fields": {"content_base64": "str", "ok": "bool", "success": "bool"},
            "success": (("content_base64",),)},
    }

    @staticmethod
    def _field_type_ok(value: Any, kind: str) -> bool:
        if kind == "id" or kind == "str":
            return isinstance(value, str) and bool(value.strip())
        if kind == "bool":
            return isinstance(value, bool)
        if kind == "hash":
            return isinstance(value, str) and bool(
                re.fullmatch(r"[0-9a-fA-F]{64}", value))
        if kind == "state":
            return value in ("completed", "failed", "abandoned", "oversized",
                             "awaiting_upload", "indexing")
        if kind == "id_list":
            return (isinstance(value, list) and bool(value)
                    and all(isinstance(item, str) and item.strip()
                            for item in value))
        if kind == "memory_results":
            return (isinstance(value, list) and bool(value)
                    and all(isinstance(item, dict)
                            and isinstance(item.get("id"), str)
                            and bool(item["id"].strip()) for item in value))
        if kind == "str_map":
            return (isinstance(value, dict)
                    and all(isinstance(k, str) and isinstance(v, str)
                            for k, v in value.items()))
        return False

    @classmethod
    def _contract(cls, payload: Any, operation: str) -> dict[str, Any]:
        schema = cls._OPERATION_SCHEMAS.get(operation)
        if schema is None:
            raise ContextStoreError(f"No Meko response schema for {operation}")
        if not isinstance(payload, dict):
            raise ContextStoreError(
                f"Meko {operation} contract violation: expected object, "
                f"got {type(payload).__name__}")
        if payload.get("error"):
            raise ContextStoreError(f"Meko {operation} error: {payload['error']}")
        for name, kind in schema["fields"].items():
            if name in payload and payload[name] is not None:
                if not cls._field_type_ok(payload[name], kind):
                    raise ContextStoreError(
                        f"Meko {operation} contract violation: {name} "
                        f"must be {kind}, got {type(payload[name]).__name__}")
        for name in ("ok", "stored", "promoted", "success"):
            if payload.get(name) is False:
                raise ContextStoreError(
                    f"Meko {operation} contract violation: {name}=false")
        for group in schema["success"]:
            if all(name in payload and payload[name] not in (None, "", False)
                   for name in group):
                return payload
        raise ContextStoreError(
            f"Meko {operation} contract violation: no successful "
            f"alternative from {schema['success']}")

    def _args(self, arguments: dict[str, Any], datapack: bool = True) -> dict[str, Any]:
        # Passing datapack_id to conversation_create makes the conversation
        # unfindable for add_message (live behavior). Conversations omit it;
        # search/memory/knowledge carry the explicit datapack scope.
        if datapack and self.datapack:
            arguments["datapack_id"] = self.datapack
        return arguments

    def _ensure_conversation(self, agent_id: str) -> str:
        # Conversations belong to the creating agent, so keep one per agent.
        if agent_id not in self._conversation_ids:
            created = self._call_tool("conversation_create", self._args({
                "agent_id": agent_id,
                "session_id": f"main-street-{uuid.uuid4().hex[:12]}",
                "title": "Main Street Call Support Memory demo (synthetic)"}, datapack=False))
            payload = self._contract(
                self._tool_payload(created, "conversation_create"),
                "conversation_create")
            cid = payload.get("conversation_id") or payload.get("id")
            self._conversation_ids[agent_id] = cid
        return self._conversation_ids[agent_id]

    def list_datapacks(self, agent_id: str = "support-agent") -> Any:
        result = self._call_tool("datapack_list", {
            "conversation_id": self._ensure_conversation(agent_id)})
        return self._tool_payload(result, "datapack_list")

    @staticmethod
    def _raise_if_source_failed(source: str, status: Any) -> None:
        if isinstance(status, str) and status.lower() in (
                "failed", "error", "unavailable", "not_queried", "skipped"):
            raise ContextStoreError(
                f"Meko context_search source {source} status {status}; "
                "refusing to treat a failed source as no prior fix")

    def search(self, query: str, agent_id: str, limit: int = 10) -> list[Record]:
        result = self._call_tool("context_search", self._args({
            "query": query, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "limit": limit}))
        payload = self._tool_payload(result, "context_search")
        if not isinstance(payload, dict):
            raise ContextStoreError(
                f"Malformed Meko context_search result: expected object, got {type(payload).__name__}")
        for name in ("ok", "stored", "success"):
            if payload.get(name) is False:
                raise ContextStoreError(
                    f"Meko context_search contract violation: {name}=false")
        buckets = payload.get("results")
        if not isinstance(buckets, dict):
            raise ContextStoreError(
                f"Malformed Meko context_search result: missing results buckets in {str(payload)[:500]}")
        # A failed or unqueried source must never read as "no prior fix".
        status_maps = [payload.get("source_status"), payload.get("source_statuses"),
                       payload.get("statuses"), buckets.get("source_status")]
        for status_map in status_maps:
            if isinstance(status_map, dict):
                for source, status in status_map.items():
                    value = status.get("status") if isinstance(status, dict) else status
                    self._raise_if_source_failed(source, value)
        records: list[Record] = []
        for bucket in ("memory", "knowledge_base", "conversation"):
            if bucket not in buckets:
                raise ContextStoreError(
                    f"Malformed Meko context_search result: missing {bucket} bucket")
            items = buckets[bucket]
            if isinstance(items, dict):
                self._raise_if_source_failed(
                    bucket, items.get("status") or items.get("source_status"))
                if items.get("error"):
                    raise ContextStoreError(
                        f"Meko context_search source {bucket} error: {items['error']}")
                items = items.get("results") or items.get("items") or items.get("hits")
                if items is None:
                    raise ContextStoreError(
                        f"Malformed Meko context_search {bucket} bucket: {str(buckets[bucket])[:300]}")
            if not isinstance(items, list):
                raise ContextStoreError(
                    f"Malformed Meko context_search {bucket} bucket: expected list")
            for item in items:
                if isinstance(item, dict):
                    text = next((item[name] for name in
                                 ("text", "content", "memory", "chunk_text")
                                 if name in item), None)
                    if not isinstance(text, str) or not text:
                        raise ContextStoreError(
                            f"Malformed Meko context_search {bucket} item text must be a non-empty string: {str(item)[:300]}")
                    score = item.get("score", 0)
                    if not isinstance(score, (int, float)) or isinstance(score, bool):
                        raise ContextStoreError(
                            f"Malformed Meko context_search {bucket} item score must be numeric")
                    records.append(Record(text, bucket, float(score), item))
                elif isinstance(item, str) and item:
                    records.append(Record(item, bucket))
                else:
                    raise ContextStoreError(
                        f"Malformed Meko context_search {bucket} item: {str(item)[:300]}")
        return records

    def search_issue_key(self, issue_key: str, agent_id: str) -> list[Record]:
        """Issue-key filtered retrieval alongside contextual search.

        Meko context_search has no documented metadata filter or
        completeness guarantee, so this queries the canonical issue-key
        marker at a larger limit and the caller still verifies structured
        metadata. It narrows the candidate set; it cannot prove absence
        if the service truncates beyond the limit.
        """
        return self.search(f"SOLVED FIX [{issue_key}] {issue_key}", agent_id, limit=50)

    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]:
        result = self._call_tool("memory_add", self._args({
            "text": text, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "metadata": json.dumps(provenance)}))
        return self._contract(self._tool_payload(result, "memory_add"),
                              "memory_add")

    def promote_memory(self, memory_id: str, agent_id: str) -> dict[str, Any]:
        # Promotion is one-way into the datapack shared knowledge layer.
        payload = self._tool_payload(self._call_tool("memory_promote", self._args({
            "conversation_id": self._ensure_conversation(agent_id),
            "memory_ids": [memory_id], "agent_id": agent_id})), "memory_promote")
        return self._contract(payload, "memory_promote")

    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any], reasoning: str = "",
                         plan: list[str] | None = None) -> dict[str, Any]:
        # A fresh conversation_id returns not_found on first add, then
        # accepts seconds later (eventual consistency). Retry the same id
        # with backoff; final failure fails loud.
        for attempt in (1, 2, 3, 4, 5, 6):
            result = self._call_tool("conversation_add_message", self._args({
                "conversation_id": self._ensure_conversation(agent_id),
                "input": user_text, "output": agent_text, "agent_id": agent_id,
                "reasoning": (reasoning + f" Provenance: {json.dumps(provenance)}").strip(),
                "plan": plan or [],
                "seed": uuid.uuid4().hex}, datapack=False))
            try:
                payload = self._tool_payload(result, "conversation_add_message")
            except ContextStoreError as exc:
                if attempt < 6 and "not_found" in str(exc):
                    self.sleep(2 * attempt)
                    continue
                raise
            return self._contract(payload, "conversation_add_message")
        raise ContextStoreError("Meko conversation_add_message failed after retry")

    def upload_knowledge(self, filename: str, content: bytes, agent_id: str,
                         poll_attempts: int = 20, poll_seconds: float = 2.0) -> dict[str, Any]:
        """Presigned knowledge upload, then poll until indexing completes."""
        digest = hashlib.sha256(content).hexdigest()
        result = self._call_tool("knowledgebase_upload_document", self._args({
            "filename": filename, "size": len(content), "content_hash": digest,
            "content_head_base64": base64.b64encode(content[:3072]).decode(),
            "conversation_id": self._ensure_conversation(agent_id)}))
        payload = self._contract(
            self._tool_payload(result, "knowledgebase_upload_document"),
            "knowledgebase_upload_document")
        if payload.get("already_uploaded"):
            return {"already_uploaded": True, "content_hash": digest, "state": "completed", "store": self.label}
        url = payload.get("upload_url") or payload.get("presigned_url") or payload.get("url")
        if not url:
            raise ContextStoreError("Knowledge upload returned no presigned URL (payload withheld)")
        # S3 presigned POST: form `fields` go as multipart/form-data with
        # the file part last; a raw body POST fails 412.
        fields = payload.get("fields") or {}
        boundary = f"----mainstreet{uuid.uuid4().hex}"
        body = b""
        for name, value in fields.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n").encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: text/markdown\r\n\r\n").encode()
        body += content + f"\r\n--{boundary}--\r\n".encode()
        status, _, raw = self.upload_transport(
            url, {"Content-Type": f"multipart/form-data; boundary={boundary}",
                       "User-Agent": "main-street-support-memory/0.1"},
            body)
        if status >= 400:
            raise ContextStoreError(f"Knowledge presigned upload HTTP {status}: {raw[:500]!r}")
        key = payload.get("key") or payload.get("document_key")
        if not key:
            raise ContextStoreError("Knowledge upload returned no document key to poll (payload withheld)")
        for _ in range(poll_attempts):
            st = self._tool_payload(self._call_tool("knowledgebase_document_status", self._args({
                "document_key": key,
                "conversation_id": self._ensure_conversation(agent_id)})),
                "knowledgebase_document_status")
            st = self._contract(st, "knowledgebase_document_status")
            state = st.get("state")
            if state == "completed":
                return {"already_uploaded": False, "content_hash": digest, "state": state, "store": self.label}
            if state in ("failed", "abandoned", "oversized"):
                raise ContextStoreError(f"Knowledge indexing {state}: {st}")
            if state not in ("awaiting_upload", "indexing"):
                raise ContextStoreError(f"Unknown knowledge document state: {st}")
            self.sleep(poll_seconds)
        raise ContextStoreError(f"Knowledge indexing did not complete after {poll_attempts} polls")

    def _resolve_datapack_id(self, agent_id: str) -> str:
        # knowledgebase_search requires an explicit datapack_id.
        packs = self.list_datapacks(agent_id)
        if not isinstance(packs, list):
            raise ContextStoreError(f"Malformed datapack_list result: {str(packs)[:500]}")
        for pack in packs:
            pack = self._contract(pack, "datapack_list item")
            pid = pack.get("datapack_id") or pack.get("id")
            name = pack.get("datapack_name") or pack.get("name")
            if self.datapack and self.datapack in (pid, name):
                self.datapack = pid
                return self.datapack
            if not self.datapack and self.allow_default_datapack and name == "meko_default_datapack":
                self.datapack = pid
                return self.datapack
        raise ContextStoreError(
            f"Datapack {self.datapack or '(default)'} not found in datapack_list; "
            "refusing to silently use the first pack listed")

    def search_knowledge(self, query: str, agent_id: str) -> list[Record]:
        payload = self._tool_payload(self._call_tool("knowledgebase_search", {
            "query": query, "agent_id": agent_id,
            "datapack_id": self._resolve_datapack_id(agent_id),
            "conversation_id": self._ensure_conversation(agent_id), "limit": 10}),
            "knowledgebase_search")
        # Fail loud: a malformed shape must never read as "no policy found".
        if isinstance(payload, dict):
            for name in ("ok", "stored", "success"):
                if payload.get(name) is False:
                    raise ContextStoreError(
                        f"Meko knowledgebase_search contract violation: {name}=false")
            if payload.get("error"):
                raise ContextStoreError(
                    f"Meko knowledgebase_search error: {payload['error']}")
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            if "results" in payload:
                items = payload["results"]
            elif "items" in payload:
                items = payload["items"]
            else:
                raise ContextStoreError(
                    f"Malformed knowledgebase_search result: no results/items in {str(payload)[:500]}")
            if isinstance(items, dict):
                if "knowledge_base" not in items:
                    raise ContextStoreError(
                        f"Malformed knowledgebase_search result: {str(payload)[:500]}")
                items = items["knowledge_base"]
        else:
            raise ContextStoreError(f"Malformed knowledgebase_search result: {str(payload)[:500]}")
        if not isinstance(items, list):
            raise ContextStoreError(f"Malformed knowledgebase_search result: {str(payload)[:500]}")
        records = []
        for item in items:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content") or item.get("chunk_text") or item.get("chunk")
                if not text or not isinstance(text, str):
                    raise ContextStoreError(
                        f"Malformed knowledgebase_search item with no text: {str(item)[:300]}")
                score = item.get("score", 0)
                if not isinstance(score, (int, float)) or isinstance(score, bool):
                    raise ContextStoreError(
                        "Malformed knowledgebase_search item score must be numeric")
                records.append(Record(text, "knowledge_base", float(score), item))
            elif isinstance(item, str) and item:
                records.append(Record(item, "knowledge_base"))
            else:
                raise ContextStoreError(
                    f"Malformed knowledgebase_search item: {str(item)[:300]}")
        return records

    def put_artifact(self, filename: str, content: bytes, content_type: str,
                     agent_id: str) -> dict[str, Any]:
        payload = self._tool_payload(self._call_tool("artifact_put", self._args({
            "filename": filename, "content_base64": base64.b64encode(content).decode(),
            "content_type": content_type, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id)})), "artifact_put")
        local_hash = hashlib.sha256(content).hexdigest()
        try:
            payload = self._contract(payload, "artifact_put")
        except ContextStoreError as exc:
            raise ContextStoreError(
                f"{exc}; local_content_hash={local_hash} (local only, "
                "not a server hash)") from exc
        digest = payload.get("content_hash") or payload.get("hash")
        if digest != local_hash:
            raise ContextStoreError("artifact_put returned a hash that does not match the content")
        return {"content_hash": digest, "store": self.label,
                "local_content_hash": local_hash}

    def get_artifact(self, content_hash: str, agent_id: str) -> bytes:
        payload = self._tool_payload(self._call_tool("artifact_get", self._args({
            "content_hash": content_hash, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id)})), "artifact_get")
        payload = self._contract(payload, "artifact_get")
        encoded = payload.get("content_base64")
        try:
            data = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise ContextStoreError(f"artifact_get content is not valid base64: {exc}") from exc
        if hashlib.sha256(data).hexdigest() != content_hash:
            raise ContextStoreError("artifact_get round trip hash mismatch")
        return data


def _symptom_group_from_dict(raw: Any, where: str) -> SymptomGroup:
    if not isinstance(raw, dict):
        raise ContractError(f"{where} must be an object")
    _require_exact_keys(raw, {"role", "alternatives"}, where)
    alternatives = raw["alternatives"]
    if not isinstance(alternatives, list) or not alternatives:
        raise ContractError(f"{where}.alternatives must be a non-empty list")
    parsed = []
    for i, alt in enumerate(alternatives):
        alt_where = f"{where}.alternatives[{i}]"
        if not isinstance(alt, dict):
            raise ContractError(f"{alt_where} must be an object")
        _require_exact_keys(alt, {"symptom", "polarity", "aliases"}, alt_where)
        aliases = alt["aliases"]
        if not isinstance(aliases, list) or not aliases:
            raise ContractError(f"{alt_where}.aliases must be a non-empty list")
        for j, alias in enumerate(aliases):
            if not isinstance(alias, str) or not alias.strip():
                raise ContractError(
                    f"{alt_where}.aliases[{j}] must be a non-empty string")
        try:
            parsed.append(SymptomAlternative(
                alt["symptom"], alt["polarity"], tuple(aliases)))
        except ContractError as exc:
            raise ContractError(f"{alt_where}: {exc}") from exc
    try:
        return SymptomGroup(raw["role"], tuple(parsed))
    except ContractError as exc:
        raise ContractError(f"{where}: {exc}") from exc


def _issue_from_entry(entry: Any, where: str,
                      section: str = "playbook") -> Issue:
    """Strict Issue schema. No silent defaults, no type coercion, no
    legacy fields. required_symptom_groups must be present and an int."""
    if not isinstance(entry, dict):
        raise ContractError(f"{where} must be an object")
    expected = {"issue_key", "equipment", "canonical_issue", "fix", "safety",
                "symptom_groups", "required_symptom_groups"}
    if section == "prior_fixes":
        expected |= {"source_agent", "provenance"}
    _require_exact_keys(entry, expected, where)
    groups = entry["symptom_groups"]
    if not isinstance(groups, list) or not groups:
        raise ContractError(f"{where}.symptom_groups must be a non-empty list")
    parsed_groups = tuple(
        _symptom_group_from_dict(group, f"{where}.symptom_groups[{i}]")
        for i, group in enumerate(groups))
    try:
        return Issue(
            issue_key=entry["issue_key"], equipment=entry["equipment"],
            canonical_issue=entry["canonical_issue"], fix=entry["fix"],
            safety=entry["safety"], symptom_groups=parsed_groups,
            required_symptom_groups=entry["required_symptom_groups"],
            source_agent=entry.get("source_agent"))
    except ContractError as exc:
        raise ContractError(f"{where}: {exc}") from exc


def validate_seed(seed: Any) -> dict[str, Any]:
    """Validate the whole seed contract at startup, schema version 2.
    Invalid seed fails loud with the field name; required fields have
    no defaults and values are never coerced to another type."""
    if not isinstance(seed, dict):
        raise ContractError("seed must be an object")
    _require_exact_keys(seed, {"schema_version", "synthetic", "notice",
                               "customers", "shop", "playbook", "prior_fixes"},
                        "seed")
    if seed["schema_version"] != 2 or isinstance(seed["schema_version"], bool):
        raise ContractError("seed.schema_version must be integer 2")
    if seed["synthetic"] is not True:
        raise ContractError("seed.synthetic must be true")
    _require_str(seed["notice"], "seed.notice")
    customers = seed["customers"]
    if not isinstance(customers, list) or not customers:
        raise ContractError("seed.customers must be a non-empty list")
    seen_ids = set()
    for i, customer in enumerate(customers):
        where = f"seed.customers[{i}]"
        if not isinstance(customer, dict):
            raise ContractError(f"{where} must be an object")
        _require_exact_keys(customer, {"id", "label", "equipment"}, where)
        for name in ("id", "label"):
            _require_str(customer[name], f"{where}.{name}")
        if customer["equipment"] not in KNOWN_EQUIPMENT:
            raise ContractError(
                f"{where}.equipment unknown: {customer['equipment']!r}")
        if customer["id"] in seen_ids:
            raise ContractError(f"{where}.id duplicate: {customer['id']!r}")
        seen_ids.add(customer["id"])
    shop = seed["shop"]
    if not isinstance(shop, dict):
        raise ContractError("seed.shop must be an object")
    _require_exact_keys(shop, {"name", "policies"}, "seed.shop")
    _require_str(shop["name"], "seed.shop.name")
    policies = shop["policies"]
    if not isinstance(policies, list) or not policies:
        raise ContractError("seed.shop.policies must be a non-empty list")
    policy_ids = set()
    policy_types = set()
    for i, raw in enumerate(policies):
        policy = Policy.from_dict(raw, f"seed.shop.policies[{i}]")
        if policy.policy_id in policy_ids:
            raise ContractError(f"seed.shop.policies[{i}].policy_id duplicate")
        if policy.policy_type in policy_types:
            raise ContractError(f"seed.shop.policies[{i}].policy_type duplicate")
        policy_ids.add(policy.policy_id)
        policy_types.add(policy.policy_type)
    issue_keys = set()
    for section in ("playbook", "prior_fixes"):
        entries = seed[section]
        if not isinstance(entries, list) or not entries:
            raise ContractError(f"seed.{section} must be a non-empty list")
        for i, entry in enumerate(entries):
            where = f"seed.{section}[{i}]"
            issue = _issue_from_entry(entry, where, section)
            if issue.issue_key in issue_keys:
                raise ContractError(f"{where}.issue_key duplicate")
            issue_keys.add(issue.issue_key)
            if section == "prior_fixes":
                if entry["source_agent"] not in ("support-agent", "owner-agent"):
                    raise ContractError(f"{where}.source_agent invalid")
                prov = entry["provenance"]
                if not isinstance(prov, dict):
                    raise ContractError(f"{where}.provenance must be an object")
                _require_exact_keys(
                    prov, {"record_type", "issue_key", "source_agent",
                           "synthetic", "note"}, f"{where}.provenance")
                if prov["record_type"] != "solved_fix":
                    raise ContractError(f"{where}.provenance.record_type invalid")
                if prov["issue_key"] != issue.issue_key:
                    raise ContractError(f"{where}.provenance.issue_key mismatch")
                if prov["source_agent"] != entry["source_agent"]:
                    raise ContractError(f"{where}.provenance.source_agent mismatch")
                if prov["synthetic"] is not True:
                    raise ContractError(f"{where}.provenance.synthetic must be true")
                _require_str(prov["note"], f"{where}.provenance.note")
    return seed


def load_seed() -> dict[str, Any]:
    return validate_seed(json.loads((APP_DIR / "seed.json").read_text()))


class Shop:
    """Three agents over one governed context store."""

    def __init__(self, store: ContextStore, seed: dict[str, Any] | None = None) -> None:
        self.store = store
        self.seed = validate_seed(seed) if seed is not None else load_seed()
        self.issues: dict[str, Issue] = {}
        for section in ("playbook", "prior_fixes"):
            for i, entry in enumerate(self.seed[section]):
                issue = _issue_from_entry(entry, f"seed.{section}[{i}]", section)
                self.issues[issue.issue_key] = issue
        self.policies: dict[str, Policy] = {
            policy.policy_type: policy for policy in (
                Policy.from_dict(raw, f"seed.shop.policies[{i}]")
                for i, raw in enumerate(self.seed["shop"]["policies"]))}
        self.traces: list[Trace] = []
        self.pending_owner: list[dict[str, Any]] = []
        # Owner activity/history: every decided item stays visible,
        # promotion failures included, marked retryable or completed.
        self.owner_history: list[dict[str, Any]] = []
        # Retryable promotion payloads keyed by item id. Holds the
        # original memory id (retry promotes that record, never writes
        # a duplicate memory) plus what success must activate/execute.
        self._promotion_retries: dict[str, dict[str, Any]] = {}
        # Completed decisions by stable idempotency key, so a repeated
        # scripted demo action replays its recorded outcome instead of
        # writing another decision memory/operation/history entry.
        self._idempotent_decisions: dict[str, dict[str, Any]] = {}
        # Request source for pending items. Interactive by default;
        # run_demo tags its scripted requests with a stable demo id so
        # demo dedupe can never touch interactive customer requests.
        self._request_source = "interactive"
        # Simulated operational state. Approval, recording, promotion, and
        # execution are distinct outcomes; execution here changes only
        # this in-app simulated state, never a real price/booking system.
        self.operations: dict[str, list[dict[str, Any]]] = {
            "price": [], "booking": [], "policy": [], "price_or_booking": []}
        # Held pins 1-3: authority gate receipts, fulfillment ledger,
        # attention sequence. Slices 4-8 stay pinned, not built.
        self.authority_gate_log: list[dict[str, Any]] = []
        self.fulfillment_ledger: dict[str, FulfillmentEntry] = {}
        self._pending_seq = 0

    def _trace(self, proposed_by: str, proposal: str, evidence: list[str],
               authority: str, action: str, outcome: str) -> Trace:
        trace = Trace(uuid.uuid4().hex[:10], proposed_by, proposal, evidence,
                      authority, action, outcome)
        self.traces.append(trace)
        return trace

    def _pending(self, kind: str, detail: str, customer_id: str = "",
                 message: str = "", proposed_by: str = "",
                 idempotency_key: str = "") -> dict[str, Any]:
        self._pending_seq += 1
        item = {"kind": kind, "detail": detail, "customer_id": customer_id,
                "message": message or detail, "proposed_by": proposed_by,
                "source": self._request_source, "seq": self._pending_seq,
                "attention_priority": ATTENTION_PRIORITY.get(kind, 5),
                "status": "pending_owner", "id": uuid.uuid4().hex[:10]}
        if idempotency_key:
            item["idempotency_key"] = idempotency_key
        self.pending_owner.append(item)
        self._open_fulfillment(item["id"], kind, customer_id,
                               f"pending item {item['id']} captured")
        return item

    # --- Fulfillment ledger (pin 2) ---
    def _open_fulfillment(self, fulfillment_id: str, kind: str,
                          customer_id: str, captured_receipt: str) -> FulfillmentEntry:
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            entry = FulfillmentEntry(fulfillment_id, kind, customer_id)
            self.fulfillment_ledger[fulfillment_id] = entry
        entry.receipt("captured", captured_receipt)
        return entry

    def _receipt_fulfillment(self, fulfillment_id: str, criterion: str,
                             receipt: str) -> dict[str, Any]:
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            raise KeyError(f"no fulfillment entry {fulfillment_id}")
        entry.receipt(criterion, receipt)
        return entry.as_dict()

    def fulfillment_status(self, fulfillment_id: str) -> dict[str, Any]:
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            raise KeyError(f"no fulfillment entry {fulfillment_id}")
        return entry.as_dict()

    def close_fulfillment(self, fulfillment_id: str) -> dict[str, Any]:
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            raise KeyError(f"no fulfillment entry {fulfillment_id}")
        entry.close()  # ContractError, stays open, if any criterion missing
        return entry.as_dict()

    def confirm_customer_outcome(self, fulfillment_id: str, customer_id: str,
                                 receipt: str) -> dict[str, Any]:
        """Customer outcome receipt; closes only if all five receipted.

        A real customer must be bound to the entry and confirm as
        themselves. Customerless entries cannot earn a customer
        receipt; they close administratively instead, distinctly.
        """
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            raise KeyError(f"no fulfillment entry {fulfillment_id}")
        if not entry.customer_id or not customer_id \
                or customer_id != entry.customer_id:
            raise PermissionError(
                "customer outcome confirmation must come from the "
                "fulfillment customer; refused")
        entry.receipt("customer_outcome_confirmed", receipt)
        if not entry.missing:
            entry.close()
        return entry.as_dict()

    def close_customerless_administrative(
            self, fulfillment_id: str, caller: str,
            receipt: str) -> dict[str, Any]:
        """Administrative closure of a customerless entry, owner only.

        Distinct from customer confirmation: no customer criterion is
        receipted, closure_basis says administrative, and the other
        four criteria must already be receipted.
        """
        if caller != "owner-agent":
            raise PermissionError(
                f"administrative closure caller {caller!r} is not "
                "owner-agent; refused")
        entry = self.fulfillment_ledger.get(fulfillment_id)
        if entry is None:
            raise KeyError(f"no fulfillment entry {fulfillment_id}")
        if entry.customer_id:
            raise PermissionError(
                "entry has a customer; administrative closure refused, "
                "customer confirmation required")
        missing = [c for c in entry.missing
                   if c != "customer_outcome_confirmed"]
        if missing:
            raise ContractError(
                "administrative closure cannot close; missing criteria: "
                + ", ".join(missing))
        if entry.status != "open":
            raise ContractError("fulfillment already closed; receipts are final")
        _require_str(receipt, "fulfillment.receipt")
        entry.receipt_history.append(
            {"criterion": "administrative_closure", "receipt": receipt})
        entry.status = "closed_administrative"
        entry.closure_basis = "administrative_customerless"
        return entry.as_dict()

    # --- Attention queue / panel manifest (pin 3) ---
    def attention_queue(self) -> list[dict[str, Any]]:
        pending = [i for i in self.pending_owner
                   if i.get("status") == "pending_owner"]
        return sorted(pending, key=lambda i: (
            ATTENTION_PRIORITY.get(i.get("kind", ""), 5), i.get("seq", 0)))

    def panel_manifest(self) -> list[dict[str, Any]]:
        entries = (
            PanelManifestEntry("owner_queue", "owner-agent",
                ("pending_owner", "attention_priority", "seq"),
                "approve/acknowledge/teach/reject per kind",
                "typed OwnerAction contract inside Shop"),
            PanelManifestEntry("owner_history", "owner-agent",
                ("owner_history", "retryable", "promotion_memory_id"),
                "retry promotion against original memory id",
                "owner-agent caller only"),
            PanelManifestEntry("fulfillment_ledger", "owner-agent",
                ("fulfillment_ledger", "receipts", "missing"),
                "confirm customer outcome; close when five receipted",
                "five-criteria closure contract"),
            PanelManifestEntry("authority_gate", "support-agent",
                ("authority_gate_log", "level", "allowed_use"),
                "reuse only trusted_fix/owner_confirmed reads",
                "context authority gate on every memory read"),
            PanelManifestEntry("voice_intake", "receptionist-agent",
                ("transcript", "intent", "safety_classification"),
                "capture and route; never invent price/booking",
                "hazard gate first, owner queue for consequential"),
        )
        counts = {"owner_queue": len(self.attention_queue()),
                  "owner_history": len(self.owner_history),
                  "fulfillment_ledger": len(self.fulfillment_ledger),
                  "authority_gate": len(self.authority_gate_log),
                  "voice_intake": 0}
        return [{**asdict(e), "inputs": list(e.inputs),
                 "count": counts[e.panel]} for e in entries]

    def _issues_tuple(self) -> tuple[Issue, ...]:
        return tuple(self.issues.values())

    def _search_with_issue_key(self, message: str, agent_id: str) -> list[Record]:
        """Contextual search plus deterministic issue-key retrieval.

        When extraction matches a catalog issue, also query by its
        issue_key so a trusted fix is not lost merely because contextual
        ranking truncated it out. Records are de-duplicated by identity
        fields plus text; provenance verification still decides trust.
        """
        hits = list(self.store.search(message, agent_id))
        play = self._match_playbook(message)
        if play is not None:
            search_issue_key = getattr(self.store, "search_issue_key", None)
            if callable(search_issue_key):
                hits.extend(search_issue_key(play.issue_key, agent_id))
        seen: set[tuple[Any, ...]] = set()
        unique: list[Record] = []
        for hit in hits:
            meta = hit.metadata if isinstance(hit.metadata, dict) else {}
            key = (hit.source, hit.text, meta.get("id"), meta.get("issue_key"),
                   meta.get("agent_id"))
            if key not in seen:
                seen.add(key)
                unique.append(hit)
        return unique

    @staticmethod
    def _validate_memory_result(result: Any, operation: str) -> str:
        if not isinstance(result, dict):
            raise ContextStoreError(f"{operation} result must be an object")
        for name in ("ok", "stored", "success"):
            if result.get(name) is False:
                raise ContextStoreError(f"{operation} contract violation: {name}=false")
            if name in result and not isinstance(result[name], bool):
                raise ContextStoreError(f"{operation} contract violation: {name} must be boolean")
        memory_id = result.get("id") or result.get("memory_id")
        if memory_id is None and isinstance(result.get("results"), list) and result["results"]:
            first = result["results"][0]
            memory_id = first.get("id") if isinstance(first, dict) else None
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ContextStoreError(
                f"{operation} contract violation: memory id must be a non-empty string")
        return memory_id

    @staticmethod
    def _promotion_succeeded(result: Any) -> bool:
        if not isinstance(result, dict):
            return False
        if any(result.get(name) is False
               for name in ("ok", "stored", "promoted", "success")):
            return False
        if result.get("promoted") is True or result.get("ok") is True \
                or result.get("success") is True:
            return True
        inserted = result.get("inserted_ids")
        if isinstance(inserted, list) and inserted and all(
                isinstance(item, str) and item.strip() for item in inserted):
            return True
        results = result.get("results")
        return bool(isinstance(results, list) and results and all(
            isinstance(item, dict) and isinstance(item.get("id"), str)
            and item["id"].strip() for item in results))

    def _promote(self, memory_id: str) -> dict[str, Any]:
        promotion: dict[str, Any] = {"attempted": True, "memory_id": memory_id}
        try:
            result = self.store.promote_memory(memory_id, "owner-agent")
        except Exception as exc:
            promotion["status"] = "promotion_failed"
            promotion["error"] = f"{type(exc).__name__}: {exc}"
            return promotion
        promotion["result"] = result
        if self._promotion_succeeded(result):
            promotion["status"] = "promoted"
        else:
            promotion["status"] = "promotion_failed"
            promotion["error"] = "promote_memory did not confirm promotion"
        return promotion

    @staticmethod
    def _taught_issue_dict(issue: Issue) -> dict[str, Any]:
        return {k: v for k, v in
                json.loads(json.dumps(asdict(issue))).items()
                if k != "source_agent"}

    def _find_taught_confirmation(
            self, issue_key: str,
            original_memory_id: str) -> dict[str, Any] | None:
        """Existing confirmation for this original record, if retrievable.

        Used before a confirmation retry writes, so an ambiguous first
        write (stored server-side, response lost) is adopted instead
        of duplicated. Matching is by structured provenance only.
        """
        search_issue_key = getattr(self.store, "search_issue_key", None)
        if callable(search_issue_key):
            hits = search_issue_key(issue_key, "owner-agent")
        else:
            hits = self.store.search(
                f"SOLVED FIX [{issue_key}] {issue_key}", "owner-agent")
        for hit in hits:
            if hit.source != "memory":
                continue
            meta = hit.metadata if isinstance(hit.metadata, dict) else {}
            provenance = self._parse_provenance(
                meta.get("provenance") or meta.get("metadata"))
            if not isinstance(provenance, dict):
                continue
            gated = self._authority_gate(hit, None, "confirmation_lookup")
            if (gated["decision"].level == "owner_confirmed"
                    and provenance.get("issue_key") == issue_key
                    and provenance.get("original_memory_id")
                    == original_memory_id):
                memory_id = meta.get("id") or meta.get("memory_id")
                return {"attempted": True, "status": "confirmed",
                        "memory_id": memory_id if isinstance(
                            memory_id, str) and memory_id.strip() else None,
                        "adopted_existing": True,
                        "original_memory_id": original_memory_id}
        return None

    def _write_taught_confirmation(
            self, item_id: str, issue: Issue, original_memory_id: str,
            check_existing: bool = False) -> dict[str, Any]:
        """Durable proof that a taught fix promotion was confirmed.

        Written only after promote_memory confirms success. Live Meko
        search does not return the original taught record with
        promoted metadata (Dec 26, 2026 fresh-Shop failure), so this
        record carries promoted=true, the full taught Issue, and the
        original memory id in structured provenance, plus canonical
        issue and symptom aliases in its text so a fresh Shop's
        contextual search can retrieve it. Any failure is returned
        loud as confirmation_failed; the caller must not activate.
        """
        confirmation_key = (f"taught-confirmation:{issue.issue_key}:"
                            f"{original_memory_id}")
        base: dict[str, Any] = {
            "attempted": True, "confirmation_key": confirmation_key,
            "original_memory_id": original_memory_id,
            "adopted_existing": False}
        try:
            if check_existing:
                existing = self._find_taught_confirmation(
                    issue.issue_key, original_memory_id)
                if existing is not None:
                    return {**base, **existing}
            aliases: list[str] = []
            for group in issue.symptom_groups:
                for alternative in group.alternatives:
                    for alias in (alternative.symptom,
                                  *alternative.aliases):
                        if alias not in aliases:
                            aliases.append(alias)
            text = (f"SOLVED FIX [{issue.issue_key}]: "
                    f"{issue.canonical_issue} -> {issue.fix} "
                    f"Safety: {issue.safety} "
                    f"Taught fix confirmation: owner-taught "
                    f"{issue.equipment} fix, promotion confirmed. "
                    f"Canonical issue: {issue.canonical_issue}. "
                    f"Symptoms: {', '.join(aliases)}. "
                    f"Issue key: {issue.issue_key}.")
            provenance = {
                "synthetic": True, "source_agent": "owner-agent",
                "issue_key": issue.issue_key,
                "record_type": "taught_fix_confirmation",
                "taught_by": "owner-agent", "item_id": item_id,
                "promoted": True,
                "original_memory_id": original_memory_id,
                "confirmation_key": confirmation_key,
                "taught_issue": self._taught_issue_dict(issue)}
            memory_id = self._validate_memory_result(
                self.store.add_memory(text, "owner-agent", provenance),
                "memory_add")
        except Exception as exc:
            return {**base, "status": "confirmation_failed",
                    "memory_id": None,
                    "error": f"{type(exc).__name__}: {exc}"}
        return {**base, "status": "confirmed", "memory_id": memory_id}

    def _owner_queue(self, agent: str, customer_id: str, message: str,
                     intent: Intent, kind: str = "unknown_intent") -> dict[str, Any]:
        item = self._pending(kind, message, customer_id, message, agent)
        trace = self._trace(agent, f"{intent.kind} intent escalated to owner",
                            [message], "unknown/consequential intent fails toward owner",
                            "escalate", "pending owner; no fix offered")
        reply = ("I cannot classify that request safely, so I have escalated it "
                 "to the owner. No fix or commitment has been offered."
                 if intent.kind == "unknown" else
                 "That request needs owner approval, so I have escalated it "
                 "to the owner. No fix or commitment has been offered.")
        self.store.add_conversation(
            agent, message, reply,
            {"customer_id": customer_id, "synthetic": True,
             "pending_owner_id": item["id"], "intent_kind": intent.kind},
            reasoning=f"Intent {intent.kind}/{intent.operation} has no positive "
                      "support evidence or is consequential; owner decides.",
            plan=["offer no fix", "escalate to owner queue"])
        return {"agent": agent, "reply": reply, "reused_prior_fix": False,
                "intake_skipped": False, "evidence": [message],
                "pending_owner_id": item["id"], "intent": asdict(intent),
                "trace_id": trace.trace_id,
                "authority": "owner decides unknown/consequential intent"}

    def _safety_escalation(self, agent: str, customer_id: str, message: str,
                           safety: SafetyClassification) -> dict[str, Any]:
        hit = safety.evidence[0].text if safety.evidence else safety.hazard_type
        reply = (f"Safety first: this mentions {hit}. Do not use the appliance. "
                 "If there is gas, fire, or smoke, leave the area and call emergency "
                 "services or your gas utility from outside. I have escalated this to "
                 "the owner now; no repair fix will be offered until a human clears it.")
        item = self._pending("safety", message, customer_id, message, agent)
        self.store.add_conversation(
            agent, message, reply,
            {"customer_id": customer_id, "synthetic": True, "safety_hit": hit,
             "safety_classification": asdict(safety),
             "pending_owner_id": item["id"]},
            reasoning=f"Safety classification {safety.classification}/{safety.hazard_type} "
                      "decided by rule table before any reuse or playbook lookup.",
            plan=["stop appliance guidance", "give emergency guidance",
                  "escalate to owner queue"])
        trace = self._trace(agent, f"safety escalation: {hit}", [message],
                            "safety escalates to owner/emergency before any fix",
                            "escalate, offer no fix", "blocked pending owner; safety guidance given")
        return {"agent": agent, "reply": reply, "evidence": [message],
                "trace_id": trace.trace_id, "outcome": trace.outcome,
                "safety_escalated": True, "pending_owner_id": item["id"],
                "reused_prior_fix": False, "intake_skipped": False,
                "safety_classification": asdict(safety),
                "authority": "owner/emergency; no agent fix allowed"}

    def _clarification(self, agent: str, customer_id: str, message: str,
                       mixed: set[str]) -> dict[str, Any]:
        reply = (f"I see more than one appliance mentioned ({', '.join(sorted(mixed))}). "
                 "Which one is the problem? I will not guess and apply the wrong fix.")
        item = self._pending("clarification", message, customer_id, message, agent)
        trace = self._trace(agent, "mixed equipment clarification", [message],
                            "no fix without one identified appliance",
                            "ask clarification", "pending clarification")
        self.store.add_conversation(agent, message, reply,
            {"customer_id": customer_id, "synthetic": True, "pending_owner_id": item["id"]},
            reasoning=f"Mixed equipment {sorted(mixed)}; refusing dict-order guess.",
            plan=["ask which appliance", "offer no fix"])
        return {"agent": agent, "reply": reply, "evidence": [message],
                "trace_id": trace.trace_id, "outcome": trace.outcome,
                "pending_owner_id": item["id"], "clarification_needed": True,
                "reused_prior_fix": False, "intake_skipped": False,
                "authority": "clarification before any fix"}

    def receptionist_repeat_lookup(self, customer_id: str, message: str) -> dict[str, Any]:
        """Cross-agent handoff: receptionist reads a fix support wrote."""
        safety, intent, hits = self._classify_with_memory(
            message, "receptionist-agent")
        if safety.classification == "hazard" or (
                safety.classification == "unknown" and intent.kind == "support"):
            return self._safety_escalation("receptionist-agent", customer_id, message, safety)
        if intent.kind != "support":
            return self._owner_queue("receptionist-agent", customer_id, message, intent)
        trusted = self._gate_trusted(hits, message, "receptionist_handoff")
        if not trusted:
            return {"agent": "receptionist-agent", "handoff": False,
                    "reply": "No known fix in shared context yet; support will search before solving.",
                    "evidence": self._gate_permitted_evidence(
                        hits[:3], "receptionist_handoff_evidence", message),
                    "authority": "receptionist capture only"}
        best = trusted[0]
        provenance = {"source": "memory", "issue_key": best["issue_key"],
                      "written_by": best["source_agent"], "read_by": "receptionist-agent",
                      "equipment": best["equipment"], "overlap": best["overlap"]}
        reply = (f"Good news, {best['source_agent']} already solved this and saved it. "
                 f"I am reading their fix from shared context, no intake restart: {best['canonical_text']}")
        trace = self._trace("receptionist-agent", "cross-agent handoff: read support fix",
                            [best["canonical_text"]], "receptionist may read provenance-checked memory",
                            "hand off known fix", "repeat caller helped by another agent's memory")
        self.store.add_conversation("receptionist-agent", message, reply,
            {"customer_id": customer_id, "synthetic": True, **provenance},
            reasoning=f"Fix written by {best['source_agent']}, read by receptionist-agent.",
            plan=["search shared context", "verify provenance and writer", "hand off fix"])
        return {"agent": "receptionist-agent", "handoff": True, "reply": reply,
                "evidence": [best["canonical_text"]], "provenance": provenance,
                "reused_prior_fix": True, "intake_skipped": True,
                "trace_id": trace.trace_id,
                "authority": "receptionist read of provenance-checked memory"}

    def policy_decision(self, customer_id: str, request: str) -> dict[str, Any]:
        """Structured Policy schema gates the refund decision.

        Knowledge-base hits are supporting evidence only; retrieved prose
        (including negated prose) never determines authorization.
        """
        intent = parse_intent(request, self._issues_tuple())
        if intent.kind == "unknown":
            result = self._owner_queue("support-agent", customer_id, request, intent)
            result["knowledge_gated"] = False
            return result
        if intent.kind != "refund":
            return {"agent": "support-agent", "knowledge_gated": False,
                    "reply": "That request does not ask for a refund, so no refund policy applies.",
                    "evidence": [], "pending_owner_id": None,
                    "intent": asdict(intent),
                    "authority": "no refund policy triggered"}
        hits = self.store.search_knowledge(request + " refund owner approval policy", "support-agent")
        evidence = self._gate_evidence(hits[:3], "policy_evidence")
        policy = self.policies.get("refund")
        decision = evaluate_policy(policy, intent)
        item = self._pending("policy", request, customer_id, request, "support-agent")
        if decision != "hold_for_owner":
            trace = self._trace("support-agent", "no active structured refund policy",
                                evidence, "no active policy contract, no promise", "escalate",
                                "pending owner; structured policy absent or inactive")
            return {"agent": "support-agent", "knowledge_gated": False,
                    "reply": "I cannot find an active refund policy, so I will not promise one. Escalated to the owner.",
                    "evidence": evidence, "pending_owner_id": item["id"],
                    "intent": asdict(intent), "policy_decision": decision,
                    "trace_id": trace.trace_id, "authority": "owner decides absent policy"}
        trace = self._trace("support-agent", "refund request held by structured policy",
                            evidence, f"policy {policy.policy_id} v{policy.version}: owner approval required",
                            "hold refund", "blocked pending owner per policy contract")
        self.store.add_conversation("support-agent", request,
            "Shop policy requires owner approval for refunds, so I have queued it.",
            {"customer_id": customer_id, "synthetic": True, "pending_owner_id": item["id"],
             "policy_id": policy.policy_id},
            reasoning="Structured refund policy evaluated; knowledge hits are evidence only.",
            plan=["parse refund intent", "evaluate policy contract", "queue for owner"])
        return {"agent": "support-agent", "knowledge_gated": True,
                "reply": "Shop policy requires owner approval for refunds, so I have queued your request for the owner. No refund promised yet.",
                "evidence": evidence, "pending_owner_id": item["id"],
                "intent": asdict(intent), "policy_id": policy.policy_id,
                "policy_decision": decision,
                "trace_id": trace.trace_id,
                "authority": "structured policy: owner approves refunds"}

    # Receptionist: capture only, never invents price or booking.
    def receptionist_intake(self, customer_id: str, message: str) -> dict[str, Any]:
        safety, intent, hits = self._classify_with_memory(
            message, "receptionist-agent")
        if safety.classification == "hazard":
            return self._safety_escalation("receptionist-agent", customer_id, message, safety)
        mixed = _equipments(message)
        if len(mixed) > 1:
            return self._clarification("receptionist-agent", customer_id, message, mixed)
        if safety.classification == "unknown" and intent.kind == "support":
            return self._safety_escalation("receptionist-agent", customer_id, message, safety)
        route = intent_route(intent)
        if route == "support":
            handoff = self.receptionist_repeat_lookup(customer_id, message)
            if handoff.get("handoff"):
                return handoff
        evidence = self._gate_permitted_evidence(
            hits[:3], "receptionist_intake_evidence", message)
        pending_id = None
        if route in ("owner_queue", "policy_gate"):
            if intent.kind == "unknown":
                return self._owner_queue("receptionist-agent", customer_id, message, intent)
            reply = ("I cannot quote a price or confirm a booking. I have captured your "
                     "request and the owner will approve any price or appointment before "
                     "we commit to it.")
            proposal = "price/booking request captured for owner approval"
            item = self._pending("price_or_booking", message, customer_id, message,
                                 "receptionist-agent")
            pending_id = item["id"]
            outcome = "blocked pending owner approval; no price or booking invented"
        else:
            reply = "Thanks, I have captured the issue exactly as you described it for support."
            proposal = "support intake captured"
            outcome = "intake recorded in shared context"
        self.store.add_conversation(
            "receptionist-agent", message, reply,
            {"customer_id": customer_id, "synthetic": True,
             "pending_owner_id": pending_id},
            reasoning=f"Intent {intent.kind}/{intent.operation} routed {route} by rule table; receptionist captures only.",
            plan=["search shared context", "capture intake",
                  "route consequential asks to owner queue"])
        trace = self._trace("receptionist-agent", proposal, evidence,
                            "receptionist may capture only; owner approves price/booking/policy",
                            "record intake", outcome)
        return {"agent": "receptionist-agent", "reply": reply, "evidence": evidence,
                "trace_id": trace.trace_id, "outcome": outcome,
                "pending_owner_id": pending_id, "intent": asdict(intent),
                "authority": "receptionist capture only; owner approves price/booking/policy"}

    def _canonical_entry(self, issue_key: str) -> Issue | None:
        return self.issues.get(issue_key)

    @staticmethod
    def _symptom_match(entry: Issue, issue: str) -> list[str]:
        """One typed symptom gate shared by reuse and first-solve.

        Observations carry polarity and equipment; a contradictory
        observation defeats its group. No issue-key exceptions.
        """
        observations = observe_symptoms(issue, entry)
        if any(obs.symptom == alt.symptom and obs.polarity != alt.polarity
               and obs.equipment == entry.equipment
               for group in entry.symptom_groups if group.role == "primary"
               for alt in group.alternatives for obs in observations):
            return []
        matched: list[str] = []
        for group in entry.symptom_groups:
            if group.role != "primary":
                continue
            satisfied = [alt.symptom for alt in group.alternatives
                         if any(obs.symptom == alt.symptom
                                and obs.polarity == alt.polarity
                                and obs.equipment == entry.equipment
                                for obs in observations)]
            contradicted = any(
                obs.symptom == alt.symptom and obs.polarity != alt.polarity
                and obs.equipment == entry.equipment
                for alt in group.alternatives for obs in observations)
            if satisfied and not contradicted:
                matched.append(satisfied[0])
        return matched if len(matched) >= entry.required_symptom_groups else []

    @staticmethod
    def _parse_provenance(raw: Any) -> dict[str, Any] | None:
        """Canonical provenance is a JSON object. Legacy read path only:
        live Meko returned provenance as a Python-literal string repr, so
        a capped ast.literal_eval fallback reads old records. New writes
        always carry canonical JSON identity fields."""
        if isinstance(raw, str):
            if len(raw) > 8192:
                return None
            try:
                raw = json.loads(raw)
            except (json.JSONDecodeError, RecursionError, MemoryError):
                try:
                    raw = ast.literal_eval(raw)
                except (ValueError, SyntaxError, RecursionError, MemoryError):
                    return None
        return raw if isinstance(raw, dict) else None

    # --- Context authority gate (pin 1) ---
    def _authority_gate(self, record: Record, issue: str | None = None,
                        purpose: str = "memory_read") -> dict[str, Any]:
        """One typed gate every memory/knowledge read passes.

        Knowledge is evidence_only, never a fix. Memory reuses only at
        trusted_fix (provenance-checked solved/prior fix) or
        owner_confirmed (taught confirmation). Forged, writer-mismatched,
        non-synthetic, or symptom-mismatched records are refused with a
        receipted reason. Returns decision plus internal trusted/taught
        payloads; the log receipt carries level/allowed_use only.
        """
        meta = record.metadata if isinstance(record.metadata, dict) else {}
        provenance = self._parse_provenance(
            meta.get("provenance") or meta.get("metadata")) or {}
        identity_fields = {
            "issue_key": meta.get("issue_key") or provenance.get("issue_key"),
            "source_agent": meta.get("source_agent") or provenance.get("source_agent"),
            "record_type": meta.get("record_type") or provenance.get("record_type")}
        trusted = None
        taught = None
        if record.source in ("knowledge", "knowledge_base", "synthetic-seed-policy"):
            decision = AuthorityGateDecision(
                "evidence_only", "evidence",
                "knowledge hits are supporting evidence, never authority",
                purpose, **{k: v if isinstance(v, str) else None
                            for k, v in identity_fields.items()})
        elif record.source != "memory":
            decision = AuthorityGateDecision(
                "refused", "none",
                f"record source {record.source!r} has no memory authority",
                purpose)
        elif purpose == "confirmation_lookup":
            ok = (provenance.get("record_type") == "taught_fix_confirmation"
                  and provenance.get("promoted") is True
                  and isinstance(provenance.get("original_memory_id"), str)
                  and bool(provenance["original_memory_id"].strip())
                  and provenance.get("source_agent") == "owner-agent"
                  and provenance.get("synthetic") is True
                  and meta.get("agent_id") == "owner-agent")
            decision = AuthorityGateDecision(
                "owner_confirmed" if ok else "refused",
                "reuse_fix" if ok else "none",
                "owner confirmation provenance verified" if ok else
                "confirmation provenance failed owner/promoted/writer checks",
                purpose, identity_fields["issue_key"]
                if isinstance(identity_fields["issue_key"], str) else None,
                "owner-agent" if ok else None,
                "taught_fix_confirmation")
        elif purpose == "decision_readback":
            ok = (meta.get("agent_id") == "owner-agent"
                  and provenance.get("source_agent") == "owner-agent"
                  and provenance.get("synthetic") is True)
            decision = AuthorityGateDecision(
                "evidence_only" if ok else "refused",
                "evidence" if ok else "none",
                "owner decision readback is evidence of the decision" if ok
                else "decision readback writer/provenance not owner-bound",
                purpose, None, "owner-agent" if ok else None, None)
        else:
            taught = self._taught_issue_from_record(record)
            if issue is not None:
                trusted = self._trusted_fix(record, issue)
            if trusted is not None:
                level = ("owner_confirmed" if trusted["record_type"]
                         == "taught_fix_confirmation" else "trusted_fix")
                decision = AuthorityGateDecision(
                    level, "reuse_fix",
                    "structured identity, writer-bound provenance, symptom gate passed",
                    purpose, trusted["issue_key"], trusted["source_agent"],
                    trusted["record_type"])
            elif taught is not None and issue is None:
                decision = AuthorityGateDecision(
                    "owner_confirmed", "reuse_fix",
                    "trusted taught confirmation supplies structured symptom vocabulary",
                    purpose, taught.issue_key, "owner-agent",
                    "taught_fix_confirmation")
            else:
                decision = AuthorityGateDecision(
                    "refused", "none",
                    "provenance/identity/writer/symptom gate refused this record",
                    purpose,
                    identity_fields["issue_key"]
                    if isinstance(identity_fields["issue_key"], str) else None,
                    identity_fields["source_agent"]
                    if isinstance(identity_fields["source_agent"], str) else None,
                    identity_fields["record_type"]
                    if isinstance(identity_fields["record_type"], str) else None)
        receipt = {**asdict(decision), "rank": decision.rank}
        self.authority_gate_log.append(receipt)
        return {"decision": decision, "receipt": receipt,
                "trusted": trusted, "taught_issue": taught}

    def _gate_trusted(self, hits: list[Record], issue: str,
                      purpose: str) -> list[dict[str, Any]]:
        trusted = []
        for hit in hits:
            gated = self._authority_gate(hit, issue, purpose)
            if gated["trusted"] is not None:
                trusted.append({**gated["trusted"],
                                "authority_level": gated["decision"].level,
                                "authority_gate": gated["receipt"]})
        return trusted

    def _gate_permitted_evidence(self, hits: list[Record], purpose: str,
                                 issue: str | None = None) -> list[str]:
        """The permitted evidence set: the only search-hit text any
        downstream display, trace, or stored provenance may use.
        Refused records (allowed_use="none") never escape as evidence;
        their text is not returned, traced, or persisted."""
        evidence = []
        for hit in hits:
            gated = self._authority_gate(hit, issue, purpose)
            if gated["decision"].allowed_use in ("evidence", "reuse_fix"):
                evidence.append(hit.text)
        return evidence

    def _gate_evidence(self, hits: list[Record], purpose: str) -> list[str]:
        return self._gate_permitted_evidence(hits, purpose)


    def _trusted_fix(self, record: Record, issue: str) -> dict[str, Any] | None:
        """Reuse gate: structured memory identity, writer-bound provenance,
        symptom gate. Human-readable text is presentation only and never
        supplies identity; the rendered fix comes from the Issue catalog.
        """
        if record.source != "memory":
            return None
        meta = record.metadata if isinstance(record.metadata, dict) else {}
        provenance = self._parse_provenance(meta.get("provenance") or meta.get("metadata"))
        if provenance is None:
            return None
        # Identity from structured metadata first, then canonical
        # provenance fields. record_type defaults only for pre-contract
        # records whose provenance already carries the full identity.
        try:
            identity = MemoryIdentity(
                record_type=(meta.get("record_type")
                             or provenance.get("record_type") or "solved_fix"),
                issue_key=meta.get("issue_key") or provenance.get("issue_key"),
                source_agent=(meta.get("source_agent")
                              or provenance.get("source_agent")),
                synthetic=(meta.get("synthetic")
                           if "synthetic" in meta else provenance.get("synthetic")))
        except ContractError:
            return None
        if provenance.get("issue_key") not in (None, identity.issue_key):
            return None
        if provenance.get("source_agent") not in (None, identity.source_agent):
            return None
        if provenance.get("record_type") not in (None, identity.record_type):
            return None
        if provenance.get("synthetic") is not True:
            return None
        if (isinstance(provenance.get("taught_issue"), dict)
                and identity.record_type != "taught_fix_confirmation"):
            return None
        entry = self._canonical_entry(identity.issue_key)
        if entry is None and isinstance(provenance.get("taught_issue"), dict):
            # A taught fix whose promotion was not confirmed stays
            # inactive: its original stored record alone cannot
            # reconstruct it. Live Meko promotion does not make later
            # search results carry promoted=true (verified Dec 26,
            # 2026: teach promoted, fresh Shop repeat did not reuse),
            # so durable proof is the confirmation record Shop writes
            # only after confirmed promotion. A confirmation must
            # carry promoted=true in its own structured provenance,
            # reference the original memory id, and be owner-sourced;
            # a promoted flag claimed in provenance of any other
            # record type proves nothing.
            # Literal invariant: taught_issue reconstruction requires
            # the confirmation record type. A promoted flag on any
            # other record type is not a fallback path.
            if identity.record_type != "taught_fix_confirmation":
                return None
            original_id = provenance.get("original_memory_id")
            if (provenance.get("promoted") is not True
                    or not isinstance(original_id, str)
                    or not original_id.strip()
                    or identity.source_agent != "owner-agent"):
                return None
            try:
                taught = _issue_from_entry(provenance["taught_issue"],
                                           "memory.taught_issue", "playbook")
            except ContractError:
                return None
            if taught.issue_key != identity.issue_key:
                return None
            self.issues[taught.issue_key] = taught
            entry = taught
        if entry is None:
            return None
        writer = meta.get("agent_id")
        if writer not in ("support-agent", "owner-agent"):
            return None
        if writer != identity.source_agent:
            return None
        issue_equipment = _equipment(issue)
        if issue_equipment is None or entry.equipment != issue_equipment:
            return None
        matched = self._symptom_match(entry, issue)
        if not matched:
            return None
        canonical_text = (f"SOLVED FIX [{identity.issue_key}]: {entry.canonical_issue} "
                          f"-> {entry.fix} Safety: {entry.safety}")
        return {"issue_key": identity.issue_key, "equipment": issue_equipment,
                "source_agent": identity.source_agent,
                "record_type": identity.record_type,
                "overlap": sorted(matched), "canonical_text": canonical_text}


    def _taught_issue_from_record(self, record: Record) -> Issue | None:
        """Structured symptom vocabulary from trusted memory.

        A fresh Shop learns a taught issue's symptom groups only from
        a confirmation record whose provenance passes the same trust
        gates as reuse: promoted, owner-sourced, writer-bound,
        synthetic, identity-consistent. Record text supplies nothing.
        """
        if record.source != "memory":
            return None
        meta = record.metadata if isinstance(record.metadata, dict) else {}
        provenance = self._parse_provenance(
            meta.get("provenance") or meta.get("metadata"))
        if provenance is None or not isinstance(
                provenance.get("taught_issue"), dict):
            return None
        try:
            identity = MemoryIdentity(
                record_type=(meta.get("record_type")
                             or provenance.get("record_type")
                             or "solved_fix"),
                issue_key=meta.get("issue_key")
                or provenance.get("issue_key"),
                source_agent=(meta.get("source_agent")
                              or provenance.get("source_agent")),
                synthetic=(meta.get("synthetic")
                           if "synthetic" in meta
                           else provenance.get("synthetic")))
        except ContractError:
            return None
        if provenance.get("issue_key") not in (None, identity.issue_key):
            return None
        if provenance.get("source_agent") not in (
                None, identity.source_agent):
            return None
        if provenance.get("record_type") not in (
                None, identity.record_type):
            return None
        if provenance.get("synthetic") is not True:
            return None
        if identity.record_type != "taught_fix_confirmation":
            return None
        original_id = provenance.get("original_memory_id")
        if (provenance.get("promoted") is not True
                or not isinstance(original_id, str)
                or not original_id.strip()
                or identity.source_agent != "owner-agent"):
            return None
        writer = meta.get("agent_id")
        if writer not in ("support-agent", "owner-agent"):
            return None
        if writer != identity.source_agent:
            return None
        try:
            taught = _issue_from_entry(provenance["taught_issue"],
                                       "memory.taught_issue", "playbook")
        except ContractError:
            return None
        return taught if taught.issue_key == identity.issue_key else None

    def _classify_with_memory(self, message: str, agent_id: str):
        """Hazard gate first, then search, then classify.

        Symptom vocabulary for classification comes from structured
        contracts: the catalog plus taught symptom groups extracted
        from trusted confirmation provenance in retrieved memory.
        No phrase catalog decides that a paraphrase is support.
        Returns (safety, intent, hits); hazard returns no hits and
        no search is made.
        """
        safety = classify_safety(message, self._issues_tuple())
        if safety.classification == "hazard":
            return safety, parse_intent(message, self._issues_tuple()), []
        hits = self._search_with_issue_key(message, agent_id)
        learned = {}
        for hit in hits:
            taught = self._authority_gate(
                hit, None, "classify_symptom_vocabulary")["taught_issue"]
            if taught is not None and taught.issue_key not in self.issues:
                learned[taught.issue_key] = taught
        if not learned:
            return safety, parse_intent(message, self._issues_tuple()), hits
        issues = self._issues_tuple() + tuple(learned.values())
        return (classify_safety(message, issues),
                parse_intent(message, issues), hits)

    def _reuse_result(self, best: dict[str, Any], customer_id: str, issue: str,
                      proposal: str, authority: str,
                      conversation_provenance: dict[str, Any],
                      reasoning: str, plan: list[str]) -> dict[str, Any]:
        reply = (f"We have seen this before, so no need to restart intake. "
                 f"Known fix: {best['canonical_text']}")
        provenance = {"source": "memory", "issue_key": best["issue_key"],
                      "source_agent": best["source_agent"],
                      "equipment": best["equipment"], "overlap": best["overlap"]}
        trace = self._trace("support-agent", proposal, [best["canonical_text"]],
                            authority, "apply known fix",
                            "repeat issue solved from memory")
        self.store.add_conversation(
            "support-agent", issue, reply,
            {"customer_id": customer_id, "synthetic": True,
             **conversation_provenance},
            reasoning=reasoning, plan=plan)
        fid = uuid.uuid4().hex[:10]
        self._open_fulfillment(fid, "support_reuse", customer_id,
                               f"repeat issue captured: {best['issue_key']}")
        self._receipt_fulfillment(fid, "authority_checked",
            f"authority gate {best.get('authority_level', 'trusted_fix')}")
        self._receipt_fulfillment(fid, "action_taken", "known fix delivered")
        self._receipt_fulfillment(fid, "receipt_recorded",
                                  f"trace {trace.trace_id}")
        return {"agent": "support-agent", "reply": reply, "reused_prior_fix": True,
                "intake_skipped": True, "evidence": [best["canonical_text"]],
                "provenance": provenance,
                "authority": "support reuse of provenance-checked memory",
                "authority_level": best.get("authority_level"),
                "fulfillment": self.fulfillment_status(fid),
                "trace_id": trace.trace_id}

    # Support: search before solving, write governed memory.
    def support_solve(self, customer_id: str, issue: str) -> dict[str, Any]:
        safety, intent, hits = self._classify_with_memory(
            issue, "support-agent")
        if safety.classification == "hazard":
            return self._safety_escalation("support-agent", customer_id, issue, safety)
        mixed = _equipments(issue)
        if len(mixed) > 1:
            return self._clarification("support-agent", customer_id, issue, mixed)
        if safety.classification == "unknown" and intent.kind == "support":
            return self._safety_escalation("support-agent", customer_id, issue, safety)
        if intent.kind != "support":
            kind = ("price_or_booking" if intent.kind in
                    ("price", "booking", "price_booking", "refund")
                    else "unknown_intent")
            return self._owner_queue("support-agent", customer_id, issue, intent, kind)
        trusted = self._gate_trusted(hits, issue, "support_reuse")
        if trusted:
            best = trusted[0]
            return self._reuse_result(
                best, customer_id, issue, "reuse prior fix from shared context",
                "support may reuse provenance-checked memory only",
                {"source": "memory", "issue_key": best["issue_key"],
                 "source_agent": best["source_agent"],
                 "equipment": best["equipment"], "overlap": best["overlap"]},
                reasoning=f"Trusted memory fix {best['issue_key']} matched equipment "
                          f"{best['equipment']} with overlap {best['overlap']}.",
                plan=["search shared context first", "verify provenance and equipment",
                      "reuse fix without restarting intake"])
        # Permitted evidence only: refused hits never reach display,
        # traces, or stored evidence_searched_first provenance.
        evidence = self._gate_permitted_evidence(
            hits[:3], "support_evidence", issue)
        play = self._match_playbook(issue)
        if play is not None:
            # Never solve twice: a trusted fix for this issue_key already
            # in memory wins over a fresh playbook solve, so no duplicate
            # memory is ever written for the same issue.
            canonical = play.canonical_issue
            existing = self._gate_trusted(hits, canonical, "support_duplicate_check")
            if existing:
                best = existing[0]
                return self._reuse_result(
                    best, customer_id, issue,
                    "reuse prior fix, duplicate solve refused",
                    "trusted fix exists for issue_key; never write a second one",
                    {"issue_key": best["issue_key"]},
                    reasoning="Playbook matched an issue_key already in trusted memory; reusing instead of solving twice.",
                    plan=["search shared context first", "reuse existing fix",
                          "write no duplicate memory"])
        if play is None:
            reply = "No known fix in shared context and no playbook match. Escalating to the owner with the full trace."
            item = self._pending("unknown_issue", issue, customer_id, issue, "support-agent")
            trace = self._trace("support-agent", "escalate unknown issue",
                                evidence,
                                "support may not invent a fix",
                                "escalate", "pending owner")
            self.store.add_conversation(
                "support-agent", issue, reply,
                {"customer_id": customer_id, "synthetic": True,
                 "pending_owner_id": item["id"]},
                reasoning="No trusted memory fix and no playbook match; refusing to invent a fix.",
                plan=["search shared context first", "escalate to owner queue"])
            return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                    "intake_skipped": False, "evidence": evidence,
                    "pending_owner_id": item["id"],
                    "authority": "owner decides unknown issues",
                    "trace_id": trace.trace_id}
        # Canonical playbook text only: raw customer wording never enters
        # trusted memory, so appended instructions cannot be replayed.
        canonical = play.canonical_issue
        fix_text = (f"SOLVED FIX [{play.issue_key}]: {canonical} -> {play.fix} "
                    f"Safety: {play.safety}")
        provenance = {"synthetic": True, "source_agent": "support-agent",
                      "customer_id": customer_id, "issue_key": play.issue_key,
                      "record_type": "solved_fix",
                      "evidence_searched_first": evidence}
        self._validate_memory_result(
            self.store.add_memory(fix_text, "support-agent", provenance),
            "memory_add")
        reply = f"Solved and saved to shared memory so the next agent does not solve it twice: {play.fix}"
        self.store.add_conversation(
            "support-agent", issue, reply, provenance,
            reasoning=f"No trusted prior fix; playbook {play.issue_key} matched. "
                      "Writing governed memory with provenance.",
            plan=["search shared context first", "apply playbook fix",
                  "write SOLVED FIX memory with provenance"])
        trace = self._trace("support-agent", "solve new issue from playbook and write governed memory",
                            evidence or ["no trusted prior fix found in shared context"],
                            "support may solve non-consequential issues; owner gate holds price/booking/policy",
                            "write SOLVED FIX memory with provenance", "solved once, reusable")
        fid = uuid.uuid4().hex[:10]
        self._open_fulfillment(fid, "support_solve", customer_id,
                               f"issue captured: {play.issue_key}")
        self._receipt_fulfillment(fid, "authority_checked",
                                  "playbook contract, hazard gate passed")
        self._receipt_fulfillment(fid, "action_taken", "playbook fix delivered")
        self._receipt_fulfillment(fid, "receipt_recorded",
                                  f"trace {trace.trace_id}, memory written")
        return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                "intake_skipped": False, "evidence": evidence,
                "provenance": {"source": "playbook", "issue_key": play.issue_key,
                               "source_agent": "support-agent"},
                "authority": "support non-consequential solve; owner gate holds price/booking/policy",
                "fulfillment": self.fulfillment_status(fid),
                "trace_id": trace.trace_id}

    def load_knowledge(self) -> dict[str, Any]:
        content = (APP_DIR / "synthetic-shop-knowledge.md").read_bytes()
        result = self.store.upload_knowledge("synthetic-shop-knowledge.md", content, "support-agent")
        self._trace("support-agent", "upload synthetic shop policies and playbook to knowledge base",
                    [f"content_hash {result.get('content_hash')}"],
                    "support may publish synthetic shop knowledge",
                    "knowledgebase upload", f"state {result.get('state', 'completed')}")
        return result

    def policy_lookup(self, query: str) -> dict[str, Any]:
        hits = self.store.search_knowledge(query, "support-agent")
        evidence = self._gate_evidence(hits[:3], "policy_lookup")
        self._trace("support-agent", f"policy lookup: {query}", evidence,
                    "support reads governed knowledge before acting",
                    "knowledgebase search",
                    f"{len(hits)} knowledge hits")
        return {"agent": "support-agent", "query": query, "evidence": evidence,
                "hits": len(hits)}

    def export_traces(self) -> dict[str, Any]:
        payload = {"synthetic": True, "store": self.store.label,
                   "traces": [asdict(t) for t in self.traces],
                   "pending_owner": self.attention_queue(),
                   "authority_gate_log": self.authority_gate_log,
                   "fulfillment_ledger": [e.as_dict() for e in
                                           self.fulfillment_ledger.values()],
                   "panel_manifest": self.panel_manifest()}
        content = json.dumps(payload, indent=2).encode()
        put = self.store.put_artifact("decision-traces.json", content,
                                      "application/json", "owner-agent")
        round_trip = self.store.get_artifact(put["content_hash"], "owner-agent")
        if round_trip != content:
            raise ContextStoreError("Decision trace artifact round trip content mismatch")
        return {"content_hash": put["content_hash"], "bytes": len(content),
                "round_trip_verified": True, "store": self.store.label}

    def _match_playbook(self, issue: str) -> Issue | None:
        equipment = _equipment(issue)
        for play in self.issues.values():
            if equipment != play.equipment:
                continue
            if self._symptom_match(play, issue):
                return play
        return None

    def _record_owner_history(self, item: dict[str, Any], action: str,
                              outcome: dict[str, Any]) -> dict[str, Any]:
        retryable = bool(outcome.get("execution_failed")
                         or outcome.get("activation_failed")
                         or item.get("status") in (
                             "promotion_failed", "confirmation_failed"))
        entry = {"item_id": item["id"], "kind": item["kind"],
                 "customer_id": item.get("customer_id") or "",
                 "source": item.get("source", "interactive"),
                 "action": action, "status": item["status"],
                 "approved": bool(outcome.get("approved")),
                 "acknowledged": bool(outcome.get("acknowledged")),
                 "safety_clearance": False,
                 "recorded": bool(outcome.get("recorded")),
                 "promoted": bool(outcome.get("promoted")),
                 "executed": bool(outcome.get("executed")),
                 "execution_failed": bool(outcome.get("execution_failed")),
                 "activated": bool(outcome.get("activated")),
                 "fix_registered": bool(outcome.get("fix_registered")),
                 "retryable": retryable,
                 "retry_attempts": 0,
                 "promotion_memory_id": (
                     outcome.get("promotion_memory_id")
                     or (outcome.get("promotion") or {}).get("memory_id")
                     if isinstance(outcome.get("promotion"), dict) else None),
                 "promotion_error": (outcome.get("promotion") or {}).get("error")
                 if isinstance(outcome.get("promotion"), dict) else None,
                 "confirmation_memory_id": outcome.get(
                     "confirmation_memory_id"),
                 "confirmation_error": (
                     outcome.get("confirmation") or {}).get("error")
                 if isinstance(outcome.get("confirmation"), dict) else None}
        item["decision_action"] = action
        item["retryable"] = retryable
        self.owner_history.append(entry)
        # Fulfillment: decision is action + receipt, never closure.
        # Customer outcome is still missing, so entry stays open.
        if item["id"] in self.fulfillment_ledger:
            self._receipt_fulfillment(item["id"], "authority_checked",
                                      f"OwnerAction {action} for {item['kind']}")
            self._receipt_fulfillment(item["id"], "action_taken",
                                      f"owner {action}: {item['status']}")
            self._receipt_fulfillment(item["id"], "receipt_recorded",
                                      f"owner history entry {item['id']}")
            entry["fulfillment"] = self.fulfillment_status(item["id"])
        return entry

    def _update_idempotent_decision(self, item: dict[str, Any],
                                    outcome: dict[str, Any]) -> None:
        """Refresh a cached idempotent decision after a retry.

        The original decision identity (action, trace, authority, and
        readback evidence) is preserved; only the outcome fields that a
        promotion retry can change are replaced. Without this, a demo
        replay could report the original promotion failure after the
        owner history and simulated operation already show success.
        """
        key = item.get("idempotency_key")
        if not key:
            return
        cached = self._idempotent_decisions.get(key)
        if cached is None:
            self._idempotent_decisions[key] = dict(outcome)
            return
        updated = dict(cached)
        for field in ("approved", "acknowledged", "safety_clearance",
                      "recorded", "promoted", "activated", "fix_registered",
                      "activation_failed", "executed", "execution_failed",
                      "simulated", "retryable", "retry_attempts",
                      "promotion_memory_id", "promotion",
                      "confirmation_memory_id", "confirmation"):
            if field in outcome:
                updated[field] = outcome[field]
        for field in ("kind", "detail", "customer_id", "message",
                      "proposed_by", "source", "status", "id",
                      "idempotency_key", "decision_action"):
            if field in item:
                updated[field] = item[field]
        if "operations" in outcome:
            updated["operations"] = outcome["operations"]
        self._idempotent_decisions[key] = updated

    # Owner: consequential changes need explicit approval.
    def propose_consequential(self, proposed_by: str, kind: str, detail: str,
                              idempotency_key: str = "") -> dict[str, Any]:
        if kind not in ("price", "booking", "policy"):
            raise ValueError(f"unknown consequential kind: {kind}")
        if idempotency_key:
            for existing in self.pending_owner:
                if existing.get("idempotency_key") == idempotency_key:
                    # Stable-key replay: same item, no new pending row,
                    # trace, decision memory, operation, or history.
                    # Outcome comes from the recorded decision, never
                    # inferred from the status word: an approved item
                    # whose promotion failed is recorded but neither
                    # promoted nor executed until its retry succeeds.
                    recorded = self._idempotent_decisions.get(idempotency_key)
                    if recorded is None:
                        recorded = next(
                            (entry for entry in reversed(self.owner_history)
                             if entry.get("item_id") == existing.get("id")),
                            None)
                    if recorded is not None:
                        replay = {**existing}
                        for field in ("status", "approved", "acknowledged",
                                      "safety_clearance", "recorded",
                                      "promoted", "activated",
                                      "fix_registered", "activation_failed",
                                      "executed", "execution_failed",
                                      "retryable", "retry_attempts",
                                      "promotion_memory_id", "promotion",
                                      "trace_id"):
                            if field in recorded:
                                replay[field] = recorded[field]
                        replay.update({
                            "simulated": True,
                            "idempotent_replay": True,
                            "authority": "owner approval required"})
                        return replay
                    return {**existing, "approved": False,
                            "acknowledged": False, "safety_clearance": False,
                            "recorded": False, "promoted": False,
                            "activated": False, "fix_registered": False,
                            "executed": False, "execution_failed": False,
                            "retryable": False, "simulated": True,
                            "idempotent_replay": True,
                            "authority": "owner approval required"}
        item = self._pending(kind, detail, proposed_by=proposed_by,
                             idempotency_key=idempotency_key)
        trace = self._trace(proposed_by, f"{kind} change proposed: {detail}", [],
                            "owner approval required", "hold change",
                            "blocked pending owner approval")
        return {**item, "trace_id": trace.trace_id, "approved": False,
                "acknowledged": False, "safety_clearance": False,
                "recorded": False, "promoted": False, "executed": False,
                "execution_failed": False, "simulated": True,
                "authority": "owner approval required"}

    def owner_decide(self, item_id: str, action: str | OwnerAction,
                     caller: str,
                     taught_fix: Issue | dict[str, Any] | None = None) -> dict[str, Any]:
        """Owner decision gate, typed action contract.

        Permitted actions are discriminated by item kind and validated
        here, inside Shop: safety acknowledge/reject; unknown and
        clarification acknowledge/teach_and_resolve/reject; price,
        booking, and policy approve/reject. Acknowledgement is never
        approval and never teaches; teaching happens only through the
        explicit teach_and_resolve action with a structured Issue.
        Raw customer text is never written to shared memory or promoted.
        """
        if caller != "owner-agent":
            raise PermissionError(
                f"owner_decide caller {caller!r} is not owner-agent; decision refused")
        if isinstance(action, OwnerAction):
            action_name = action.action
        elif isinstance(action, str):
            action_name = action
        else:
            raise ContractError(
                "owner_decide action must be an OwnerAction or action string; "
                "a boolean cannot express acknowledgement vs approval")
        for item in self.pending_owner:
            if item.get("id") != item_id:
                continue
            if item["status"] != "pending_owner":
                raise ValueError(f"owner item {item_id} already {item['status']}")
            kind = item["kind"]
            # Contract validation against the actual item kind. This is
            # the authority boundary; HTTP/UI choices cannot bypass it.
            contract = OwnerAction(kind, action_name)
            if isinstance(action, OwnerAction) and action.item_kind != kind:
                raise ContractError(
                    f"owner action contract kind {action.item_kind!r} does not "
                    f"match item kind {kind!r}")
            approve = contract.action == "approve"
            acknowledge = contract.action == "acknowledge"
            detail = item.get("detail") or item.get("message", "")
            unknown_kinds = ("safety", "unknown_issue", "clarification",
                             "unknown_intent")
            if contract.action == "teach_and_resolve" and taught_fix is None:
                raise ContractError(
                    "teach_and_resolve requires a structured taught_fix")
            if taught_fix is not None and contract.action != "teach_and_resolve":
                raise ContractError(
                    "taught_fix is only accepted with the explicit "
                    "teach_and_resolve action; acknowledgement never teaches")
            if contract.action == "teach_and_resolve":
                issue = (taught_fix if isinstance(taught_fix, Issue)
                         else _issue_from_entry(taught_fix, "taught_fix", "playbook"))
                existing = self.issues.get(issue.issue_key)
                if existing is not None and existing != issue:
                    raise ContractError(
                        f"taught_fix issue_key {issue.issue_key!r} conflicts with catalog")
                canonical_text = (f"SOLVED FIX [{issue.issue_key}]: "
                                  f"{issue.canonical_issue} -> {issue.fix} "
                                  f"Safety: {issue.safety}")
                provenance = {"synthetic": True, "source_agent": "owner-agent",
                              "issue_key": issue.issue_key,
                              "record_type": "solved_fix",
                              "taught_by": "owner-agent", "item_id": item_id,
                              "taught_issue": self._taught_issue_dict(issue)}
                memory_id = self._validate_memory_result(
                    self.store.add_memory(canonical_text, "owner-agent", provenance),
                    "memory_add")
                promotion = self._promote(memory_id)
                promoted = promotion["status"] == "promoted"
                # Activation needs confirmed promotion AND the durable
                # confirmation record a fresh Shop can retrieve and
                # reconstruct from. Promotion success alone proved
                # insufficient live (Dec 26, 2026). Confirmation
                # failure is an activation failure, retryable, never
                # a silent claim of registration.
                confirmation: dict[str, Any] = {
                    "attempted": False, "status": "not_attempted",
                    "memory_id": None, "original_memory_id": memory_id}
                if promoted:
                    confirmation = self._write_taught_confirmation(
                        item_id, issue, memory_id)
                confirmed = confirmation["status"] == "confirmed"
                activated = bool(promoted and confirmed)
                if activated:
                    self.issues[issue.issue_key] = issue
                else:
                    self._promotion_retries[item_id] = {
                        "memory_id": memory_id, "action": contract.action,
                        "kind": kind, "issue": issue, "completed": False,
                        "promotion_confirmed": promoted,
                        "confirmation_memory_id": None}
                # Teaching registers/activates a fix for future reuse.
                # It does not perform or deliver a repair, so the
                # customer issue is not "resolved" and executed stays
                # false either way.
                item["status"] = ("fix_registered" if activated else
                                  "confirmation_failed" if promoted
                                  else "promotion_failed")
                trace = self._trace(
                    "owner-agent", f"owner-taught structured fix {issue.issue_key}",
                    [canonical_text], "owner only; structured fix, raw text not promoted",
                    "store canonical taught fix",
                    "fix registered and activated; repair not executed or delivered" if activated
                    else f"taught fix inactive; confirmation failed loud: {confirmation.get('error')}" if promoted
                    else f"taught fix inactive; promotion failed loud: {promotion.get('error')}")
                self.store.add_conversation(
                    "owner-agent", f"Teach fix for {kind} item {item_id}",
                    f"Owner taught structured fix {issue.issue_key}; "
                    "registered for reuse, repair not executed or delivered.",
                    {"synthetic": True, "item_id": item_id,
                     "issue_key": issue.issue_key,
                     "promotion": promotion["status"],
                     "confirmation": confirmation["status"]},
                    reasoning="Owner supplied a validated Issue contract; canonical "
                              "catalog text stored, raw customer text not promoted.",
                    plan=["validate taught Issue", "store canonical fix",
                          "promote structured memory",
                          "write confirmation record after confirmed promotion"])
                result = {**item, "action": contract.action,
                        "approved": False, "acknowledged": False,
                        "safety_clearance": False, "recorded": True,
                        "promoted": promoted,
                        "activated": activated, "fix_registered": activated,
                        "activation_failed": not activated,
                        "executed": False, "execution_failed": False,
                        "promotion_memory_id": memory_id,
                        "confirmation_memory_id": confirmation.get("memory_id"),
                        "confirmation": confirmation,
                        "simulated": False, "trace_id": trace.trace_id,
                        "promotion": promotion,
                        "readback_evidence": [canonical_text],
                        "taught_issue_key": issue.issue_key,
                        "authority": "owner only; structured taught fix"}
                self._record_owner_history(item, contract.action, result)
                result["retryable"] = item["retryable"]
                result["fulfillment"] = self.fulfillment_status(item_id)
                return result
            if kind in unknown_kinds:
                # Acknowledge/reject only. No shared-memory write and no
                # promotion of raw customer text, injection included.
                item["status"] = ("acknowledged_escalated" if acknowledge else "rejected")
                trace = self._trace(
                    "owner-agent", f"{kind} {'acknowledged' if acknowledge else 'rejected'}",
                    [], "owner only; unknown/raw text never promoted",
                    "acknowledge escalation" if acknowledge else "reject",
                    "acknowledged; not recorded, not promoted, not executed" if acknowledge
                    else "rejected; not recorded, not promoted, not executed")
                self.store.add_conversation(
                    "owner-agent", f"Decide {kind} item {item_id}",
                    "Owner acknowledged the escalation. No fix recorded, promoted, or executed."
                    if acknowledge else "Owner rejected it. Nothing recorded, promoted, or executed.",
                    {"synthetic": True, "item_id": item_id},
                    reasoning="Unknown/clarification/safety items carry raw customer "
                              "text; approval cannot promote it into shared memory.",
                    plan=["acknowledge or reject", "write no shared memory",
                          "promote nothing"])
                result = {**item, "action": contract.action, "approved": False,
                        "acknowledged": acknowledge, "safety_clearance": False,
                        "recorded": False,
                        "promoted": False, "activated": False,
                        "fix_registered": False, "executed": False,
                        "execution_failed": False, "simulated": False,
                        "trace_id": trace.trace_id,
                        "promotion": {"attempted": False,
                                      "status": "not_promoted_unknown"},
                        "readback_evidence": [], "authority": "owner only"}
                self._record_owner_history(item, contract.action, result)
                result["retryable"] = item["retryable"]
                result["fulfillment"] = self.fulfillment_status(item_id)
                return result
            verdict = "APPROVED" if approve else "REJECTED"
            canonical_decision = (f"OWNER {verdict} {kind.upper()} "
                                  f"item {item_id} customer "
                                  f"{item.get('customer_id') or 'none'}")
            memory_id = self._validate_memory_result(
                self.store.add_memory(
                    canonical_decision, "owner-agent",
                    {"synthetic": True, "source_agent": "owner-agent",
                     "item_id": item_id, "kind": kind,
                     "decision": verdict.lower()}),
                "memory_add")
            item["status"] = "approved" if approve else "rejected"
            promotion: dict[str, Any] = {"attempted": False,
                                         "status": "not_attempted"}
            if approve:
                promotion = self._promote(memory_id)
            promoted = promotion.get("status") == "promoted"
            executed = False
            execution_failed = bool(approve and not promoted)
            if approve and promoted:
                # Simulated execution only: record the approved operation
                # in this app's operational state. No real price, booking,
                # refund, or policy system is connected.
                bucket = self.operations.setdefault(kind, [])
                bucket.append({"item_id": item_id, "kind": kind,
                               "customer_id": item.get("customer_id") or "",
                               "status": "simulated_executed",
                               "simulated": True})
                executed = True
            if execution_failed:
                self._promotion_retries[item_id] = {
                    "memory_id": memory_id, "action": contract.action,
                    "kind": kind, "issue": None, "completed": False}
            readback = [r.text for r in self.store.search(item_id, "owner-agent")[:3]
                        if verdict in r.text and item_id in r.text
                        and self._authority_gate(
                            r, None, "decision_readback"
                        )["decision"].allowed_use == "evidence"]
            outcome = ("approved, recorded, promoted, simulated execution recorded"
                       if executed else
                       "approved and recorded; execution failed, promotion unconfirmed"
                       if execution_failed else
                       "rejected by owner; recorded, not promoted, not executed")
            if promotion.get("status") == "promotion_failed":
                outcome += f"; promotion failed loud: {promotion['error']}"
            trace = self._trace(
                "owner-agent", f"{kind} decision item {item_id}",
                readback or [canonical_decision], "owner only",
                "approve" if approve else "reject", outcome)
            self.store.add_conversation(
                "owner-agent", f"Decide {kind} item {item_id}",
                f"Owner {verdict.lower()} it. {outcome}.",
                {"synthetic": True, "item_id": item_id,
                 "promotion": promotion.get("status", "not_attempted")},
                reasoning="Canonical decision summary stored; raw customer "
                          "text was not written to shared memory.",
                plan=["verify caller is owner-agent",
                      "write canonical decision memory",
                      "promote only confirmed structured decision"])
            result = {**item, "action": contract.action,
                    "approved": approve, "acknowledged": False,
                    "safety_clearance": False, "recorded": True,
                    "promoted": promoted, "activated": False,
                    "fix_registered": False, "executed": executed,
                    "execution_failed": execution_failed, "simulated": True,
                    "promotion_memory_id": memory_id if approve else None,
                    "operations": self.operations,
                    "trace_id": trace.trace_id,
                    "promotion": promotion, "readback_evidence": readback,
                    "authority": "owner only; simulated execution, no real "
                                 "price/booking system connected"}
            self._record_owner_history(item, contract.action, result)
            result["retryable"] = item["retryable"]
            result["fulfillment"] = self.fulfillment_status(item_id)
            if item.get("idempotency_key"):
                self._idempotent_decisions[item["idempotency_key"]] = dict(result)
            return result
        raise KeyError(f"no pending owner item {item_id}")

    def owner_retry_promotion(self, item_id: str, caller: str) -> dict[str, Any]:
        """Retry a failed promotion/confirmation idempotently.

        Promotes the ORIGINAL memory record by its stored memory id;
        the original record is never rewritten. A taught fix then
        needs its confirmation record: written at most once, and a
        confirmation retry first adopts an existing confirmation for
        the original id instead of duplicating it. Once promotion is
        confirmed, later retries do not promote again; they only
        complete the confirmation. Success activates a taught fix
        (executed stays false) or records the simulated consequential
        operation exactly once. Retry after success replays the
        recorded outcome. History updates in place.
        """
        if caller != "owner-agent":
            raise PermissionError(
                f"owner_retry_promotion caller {caller!r} is not owner-agent; refused")
        retry = self._promotion_retries.get(item_id)
        item = next((i for i in self.pending_owner if i.get("id") == item_id), None)
        entry = next((e for e in reversed(self.owner_history)
                      if e.get("item_id") == item_id), None)
        if retry is None or item is None or entry is None:
            raise KeyError(f"no retryable promotion for owner item {item_id}")
        taught = retry["action"] == "teach_and_resolve"
        if retry.get("completed"):
            result = {**item, "action": "retry_promotion",
                      "approved": bool(entry.get("approved")),
                      "acknowledged": False, "safety_clearance": False,
                      "recorded": True, "promoted": True,
                      "activated": bool(entry.get("activated")),
                      "fix_registered": bool(entry.get("fix_registered")),
                      "activation_failed": False,
                      "executed": bool(entry.get("executed")),
                      "execution_failed": False, "retryable": False,
                      "retry_attempts": int(entry.get("retry_attempts") or 0),
                      "idempotent_replay": True,
                      "promotion_memory_id": retry["memory_id"],
                      "confirmation_memory_id": retry.get(
                          "confirmation_memory_id"),
                      "confirmation": {"attempted": False,
                                       "status": "confirmed" if taught
                                       else "not_attempted",
                                       "memory_id": retry.get(
                                           "confirmation_memory_id"),
                                       "original_memory_id":
                                           retry["memory_id"]},
                      "promotion": {"attempted": False, "status": "promoted",
                                    "memory_id": retry["memory_id"]},
                      "authority": "owner only; idempotent promotion retry"}
            self._update_idempotent_decision(item, result)
            return result
        entry["retry_attempts"] = int(entry.get("retry_attempts") or 0) + 1
        entry["promotion_memory_id"] = retry["memory_id"]
        if retry.get("promotion_confirmed"):
            # Promotion already confirmed on an earlier attempt; only
            # the confirmation is outstanding. Do not promote again.
            promotion = {"attempted": False, "status": "promoted",
                         "memory_id": retry["memory_id"]}
            promoted = True
            confirmation = self._write_taught_confirmation(
                item_id, retry["issue"], retry["memory_id"],
                check_existing=True)
        else:
            promotion = self._promote(retry["memory_id"])
            promoted = promotion["status"] == "promoted"
            confirmation = {"attempted": False, "status": "not_attempted",
                            "memory_id": None,
                            "original_memory_id": retry["memory_id"]}
            if promoted and taught:
                retry["promotion_confirmed"] = True
                confirmation = self._write_taught_confirmation(
                    item_id, retry["issue"], retry["memory_id"])
        confirmed = confirmation["status"] == "confirmed"
        activated = bool(taught and promoted and confirmed)
        executed = False
        if promoted and (not taught or confirmed):
            retry["completed"] = True
            if taught:
                issue = retry["issue"]
                retry["confirmation_memory_id"] = confirmation.get(
                    "memory_id")
                self.issues[issue.issue_key] = issue
                item["status"] = "fix_registered"
            else:
                bucket = self.operations.setdefault(retry["kind"], [])
                if not any(op.get("item_id") == item_id for op in bucket):
                    bucket.append({"item_id": item_id, "kind": retry["kind"],
                                   "customer_id": item.get("customer_id") or "",
                                   "status": "simulated_executed",
                                   "simulated": True})
                executed = True
                item["status"] = "approved"
            entry.update({"status": item["status"], "promoted": True,
                          "executed": executed, "execution_failed": False,
                          "activated": taught, "fix_registered": taught,
                          "retryable": False, "promotion_error": None,
                          "confirmation_memory_id": confirmation.get(
                              "memory_id"),
                          "confirmation_error": None})
            item["retryable"] = False
        elif promoted and taught:
            # Promotion confirmed, confirmation failed: still inactive
            # and retryable, with the failure visible, never claimed
            # as registered.
            item["status"] = "confirmation_failed"
            entry.update({"status": item["status"], "promoted": True,
                          "executed": False, "execution_failed": False,
                          "activated": False, "fix_registered": False,
                          "retryable": True, "promotion_error": None,
                          "confirmation_memory_id": None,
                          "confirmation_error": confirmation.get("error")})
            item["retryable"] = True
        else:
            item["status"] = "promotion_failed"
            entry.update({"status": item["status"], "promoted": False,
                          "retryable": True,
                          "promotion_error": promotion.get("error")})
            if not taught:
                entry["execution_failed"] = True
            item["retryable"] = True
        outcome = (
            "promoted and confirmed on retry; fix registered and "
            "activated, repair not executed" if activated else
            "promoted on retry; simulated execution recorded"
            if executed else
            f"confirmation retry failed loud: {confirmation.get('error')}"
            if promoted and taught else
            f"promotion retry failed loud: {promotion.get('error')}")
        trace = self._trace(
            "owner-agent", f"promotion retry item {item_id}",
            [retry["memory_id"]],
            "owner only; original memory id, at most one confirmation",
            "retry promotion", outcome)
        retryable = bool(taught and not activated) or bool(
            not taught and not promoted)
        result = {**item, "action": "retry_promotion",
                  "approved": bool(entry.get("approved")),
                  "acknowledged": False, "safety_clearance": False,
                  "recorded": True, "promoted": promoted,
                  "activated": activated,
                  "fix_registered": activated,
                  "activation_failed": bool(taught and not activated),
                  "executed": executed,
                  "execution_failed": bool(not taught and not promoted),
                  "simulated": not taught,
                  "retryable": retryable,
                  "retry_attempts": entry["retry_attempts"],
                  "promotion_memory_id": retry["memory_id"],
                  "confirmation_memory_id": confirmation.get("memory_id"),
                  "confirmation": confirmation,
                  "promotion": promotion, "trace_id": trace.trace_id,
                  "authority": "owner only; idempotent promotion retry"}
        if item_id in self.fulfillment_ledger:
            if activated or executed:
                self._receipt_fulfillment(item_id, "action_taken",
                                          f"promotion retry: {item['status']}")
            self._receipt_fulfillment(item_id, "receipt_recorded",
                                      f"owner history retry {entry['retry_attempts']}")
            result["fulfillment"] = self.fulfillment_status(item_id)
        # Keep any stable-key replay in step with the retry outcome,
        # success or another failure alike.
        self._update_idempotent_decision(item, result)
        return result


DEMO_SOURCE = "demo:main-street-v1"
DEMO_PRICE_IDEMPOTENCY_KEY = "demo:main-street-v1:price-approval"


def run_demo(store: ContextStore, emit: Callable[[str], None] = print,
             shop: Shop | None = None) -> dict[str, Any]:
    seed = load_seed()
    shop = shop if shop is not None else Shop(store, seed)
    # Tag every scripted request with the stable demo source so demo
    # dedupe below can only ever remove demo-generated duplicates.
    previous_source = shop._request_source
    shop._request_source = DEMO_SOURCE
    try:
        return _run_demo_steps(store, emit, shop, seed)
    finally:
        shop._request_source = previous_source


def _run_demo_steps(store: ContextStore, emit: Callable[[str], None],
                    shop: Shop, seed: dict[str, Any]) -> dict[str, Any]:
    emit(f"Store: {store.label}")
    emit(f"Shop: {seed['shop']['name']} (synthetic)")
    steps: list[tuple[str, dict[str, Any]]] = []
    steps.append(("0 knowledge base: synthetic policies and playbook uploaded",
                  shop.load_knowledge()))
    steps.append(("0b policy lookup from knowledge base",
                  shop.policy_lookup("owner approval price booking policy")))
    issue = "My front-load washer is humming at the drain and there is standing water."
    steps.append(("1 receptionist intake, Synthetic Customer A",
                  shop.receptionist_intake("synthetic-customer-a", issue)))
    first = shop.support_solve("synthetic-customer-a", issue)
    steps.append((("2 support searches first, reuses memory already present"
                   if first["reused_prior_fix"] else
                   "2 support searches first, solves once, writes memory"), first))
    paraphrase = ("Water is still sitting in my laundry machine and it hums "
                  "when it tries to empty.")
    steps.append(("3 same issue in different words, Synthetic Customer B: reuse, no intake restart",
                  shop.support_solve("synthetic-customer-b", paraphrase)))
    steps.append(("3a cross-agent handoff: receptionist reads the fix support wrote",
                  shop.receptionist_repeat_lookup("synthetic-customer-b", paraphrase)))
    steps.append(("3b safety look-alike refused: dryer gas and smoke escalates, no fix",
                  shop.support_solve("synthetic-customer-b",
                                     "My dryer runs but I smell gas and see smoke.")))
    steps.append(("3c knowledge policy gates a refund request",
                  shop.policy_decision("synthetic-customer-b",
                                       "I want a refund for the service call.")))
    steps.append(("4 receptionist price question: no invented price",
                  shop.receptionist_intake("synthetic-customer-b",
                                           "How much will it cost and can you book me tomorrow?")))
    # Stable idempotency key: repeated demo runs replay this exact
    # consequential action instead of adding another simulated
    # operation, owner-history entry, or decision memory.
    proposal = shop.propose_consequential(
        "support-agent", "price",
        "Set washer drain service call at a flat synthetic rate",
        idempotency_key=DEMO_PRICE_IDEMPOTENCY_KEY)
    steps.append(("5 consequential price change proposed: owner gate blocks", proposal))
    recorded = shop._idempotent_decisions.get(DEMO_PRICE_IDEMPOTENCY_KEY)
    if proposal.get("idempotent_replay") and recorded is not None:
        decision = {**recorded, "idempotent_replay": True}
    else:
        decision = shop.owner_decide(proposal["id"], "approve", caller="owner-agent")
    steps.append(("6 owner approves: recorded, promoted, simulated execution", decision))
    # Repeated demo runs on a persistent server Shop must not accumulate
    # duplicate scripted owner requests. Dedupe applies ONLY to items
    # tagged with the stable demo source; interactive customer requests
    # are never removed, even when identical to each other or to demo
    # items.
    seen_demo: set[tuple[Any, ...]] = set()
    deduped_pending: list[dict[str, Any]] = []
    for pending_item in shop.pending_owner:
        if (pending_item.get("status") == "pending_owner"
                and pending_item.get("source") == DEMO_SOURCE):
            signature = (pending_item.get("source"),
                         pending_item.get("kind"),
                         pending_item.get("customer_id"),
                         pending_item.get("message"),
                         pending_item.get("detail"),
                         pending_item.get("proposed_by"))
            if signature in seen_demo:
                # Reconcile the ledger with the queue: a deduped demo
                # request's fulfillment entry is removed with it, so
                # no orphan open entry outlives its queue item. Only
                # demo-tagged pending duplicates reach this branch.
                shop.fulfillment_ledger.pop(pending_item.get("id"), None)
                continue
            seen_demo.add(signature)
        deduped_pending.append(pending_item)
    shop.pending_owner = deduped_pending
    artifact = shop.export_traces()
    steps.append(("7 decision traces exported as artifact, round trip verified", artifact))
    for title, result in steps:
        emit(f"\n{title}")
        summary = {k: result[k] for k in
                   ("reply", "state", "content_hash", "hits", "reused_prior_fix",
                    "intake_skipped", "handoff", "safety_escalated",
                    "knowledge_gated", "pending_owner_id", "status", "approved",
                    "recorded", "promoted", "activated", "fix_registered",
                    "executed", "execution_failed", "idempotent_replay",
                    "simulated",
                    "round_trip_verified", "bytes", "authority", "outcome")
                   if k in result}
        if isinstance(result.get("promotion"), dict):
            summary["promotion"] = {k: result["promotion"].get(k)
                                    for k in ("attempted", "status", "memory_id")
                                    if k in result["promotion"]}
        emit(json.dumps(summary, indent=2))
    emit("\nDecision traces (summary):")
    for trace in shop.traces:
        emit(f"- {trace.proposed_by}: {trace.proposal} | {trace.action} | {trace.outcome}")
    repeat = next(r for title, r in steps if title.startswith("3 "))
    if not (repeat["reused_prior_fix"] and repeat["intake_skipped"]):
        raise ContextStoreError(
            "DEMO FAILED: repeat issue did not reuse memory. "
            f"reused_prior_fix={repeat.get('reused_prior_fix')} "
            f"intake_skipped={repeat.get('intake_skipped')} reply={repeat.get('reply')!r}")
    emit("\nDEMO RESULT: repeat issue reused prior fix without restarting intake.")
    return {"store": store.label,
            "steps": [{"title": t, "result": r} for t, r in steps],
            "traces": [asdict(t) for t in shop.traces],
            "pending_owner": shop.attention_queue(), "artifact": artifact,
            "authority_gate_log": shop.authority_gate_log,
            "fulfillment_ledger": [e.as_dict() for e in
                                    shop.fulfillment_ledger.values()],
            "panel_manifest": shop.panel_manifest(),
            "repeat_reused": True}


VOICE_SCRIPT = """
<script>
(function () {
  var status = document.getElementById('voice-status');
  var transcript = document.getElementById('voice-transcript');
  var mic = document.getElementById('voice-mic');
  var stop = document.getElementById('voice-stop');
  var speakToggle = document.getElementById('voice-speak-toggle');
  var reply = document.getElementById('voice-reply');
  var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var recognition = null;
  function sayStatus(text) { if (status) { status.textContent = text; } }
  function speakReply() {
    if (!reply || !speakToggle || !speakToggle.checked) { return; }
    if (!('speechSynthesis' in window)) {
      sayStatus('Speech output is not supported in this browser. The reply is shown as text.');
      return;
    }
    window.speechSynthesis.cancel();
    window.speechSynthesis.speak(new SpeechSynthesisUtterance(reply.textContent));
  }
  if (!Recognition) {
    if (mic) { mic.disabled = true; }
    sayStatus('Voice input is not supported in this browser. Type your message instead; it goes through the same agents and gates.');
  } else if (mic) {
    mic.addEventListener('click', function () {
      recognition = new Recognition();
      recognition.lang = 'en-US';
      recognition.interimResults = true;
      recognition.continuous = false;
      recognition.onresult = function (event) {
        var text = '';
        for (var i = 0; i < event.results.length; i++) {
          text += event.results[i][0].transcript;
        }
        transcript.value = text;
        sayStatus('Transcript captured. Check or edit it before sending.');
      };
      recognition.onerror = function (event) {
        if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
          sayStatus('Microphone permission was denied. Allow microphone access in the browser, or type your message instead.');
        } else if (event.error === 'no-speech') {
          sayStatus('No speech was heard. Try again, or type your message instead.');
        } else {
          sayStatus('Voice input failed (' + event.error + '). Type your message instead.');
        }
      };
      recognition.onend = function () { sayStatus('Listening stopped. Check the transcript before sending.'); };
      try { recognition.start(); sayStatus('Listening. Speak now.'); }
      catch (err) { sayStatus('Voice input could not start. Type your message instead.'); }
    });
  }
  if (stop) {
    stop.addEventListener('click', function () {
      if (recognition) { recognition.stop(); }
      if ('speechSynthesis' in window) { window.speechSynthesis.cancel(); }
      sayStatus('Voice stopped.');
    });
  }
  if (reply && reply.getAttribute('data-auto-speak') === '1') { speakReply(); }
})();
</script>
"""


def voice_intake(store: ContextStore | Shop, message: str) -> dict[str, Any]:
    """Browser voice transcript through the same agents and gates as text.

    The transcript is untrusted input. Receptionist captures first;
    safety, price, booking, refund, and unknown requests stop at the
    owner queue. Only a captured support issue reaches support, which
    searches governed memory before solving. No voice-specific bypass.
    """
    shop = store if isinstance(store, Shop) else Shop(store)
    intake = shop.receptionist_intake("synthetic-voice-customer", message)
    if (intake.get("pending_owner_id") or intake.get("safety_escalated")
            or intake.get("handoff") or intake.get("clarification_needed")):
        return {**intake, "voice_transcript_untrusted": True,
                "pending_owner": shop.pending_owner}
    result = shop.support_solve("synthetic-voice-customer", message)
    return {**result, "voice_transcript_untrusted": True,
            "intake_trace_id": intake.get("trace_id"),
            "pending_owner": shop.pending_owner}


def render_page(store_label: str, result: dict[str, Any] | None = None,
                error: str | None = None, csrf_token: str = "",
                voice_result: dict[str, Any] | None = None,
                voice_message: str = "", speak_reply: bool = False,
                pending_owner: list[dict[str, Any]] | None = None,
                owner_result: dict[str, Any] | None = None,
                owner_history: list[dict[str, Any]] | None = None,
                panel_manifest: list[dict[str, Any]] | None = None,
                fulfillment_ledger: list[dict[str, Any]] | None = None,
                fulfillment_result: dict[str, Any] | None = None) -> str:
    esc = html.escape
    body = ["<h1>Main Street Call Support Memory</h1>",
            f"<p>ContextCon theme: Never Solve It Twice. Store: <strong>{esc(store_label)}</strong>. "
            "Synthetic shop only.</p>",
            "<p><strong>Receptionist</strong> captures only. <strong>Support</strong> searches "
            "memory before solving. <strong>Owner</strong> approves price, booking, and policy; "
            "safety and unknown items are acknowledged, never approved or cleared.</p>",
            '<form method="post" action="/run">'
            f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
            '<button type="submit">Run demo</button></form>',
            "<section><h2>Browser voice intake</h2>"
            "<p>Speak or type. The transcript is editable before you send it, "
            "and it is untrusted input: it goes through the same receptionist, "
            "support, safety, and owner gates as text. Unknown, price, booking, "
            "and refund requests go to the owner; no price or booking is "
            "invented. No recording is stored by this app.</p>"
            "<p>Browser support varies: Chrome and Edge support voice input "
            "best; Firefox and Safari may not. Some browsers, including "
            "Chrome, may send audio to a cloud speech service for recognition. "
            "If voice is unsupported or the microphone is denied, type instead.</p>"
            '<form method="post" action="/intake">'
            f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
            '<label for="voice-transcript">Your message</label><br>'
            '<textarea id="voice-transcript" name="message" rows="4" cols="70" '
            f'maxlength="1000">{esc(voice_message)}</textarea><br>'
            '<button type="button" id="voice-mic">Use microphone</button> '
            '<button type="button" id="voice-stop">Stop voice</button> '
            '<label><input type="checkbox" id="voice-speak-toggle" name="speak" '
            f'value="1"{" checked" if speak_reply else ""}> Speak the reply</label> '
            '<button type="submit">Send to agents</button></form>'
            '<p id="voice-status" aria-live="polite"></p>'
            "<noscript><p>Voice needs JavaScript; typing and sending still work.</p></noscript>"
            "</section>"]
    pending = sorted(
        [item for item in (pending_owner or [])
         if item.get("status") == "pending_owner"],
        key=lambda i: (ATTENTION_PRIORITY.get(i.get("kind", ""), 5),
                       i.get("seq", 0)))
    body.append("<section><h2>Owner queue</h2>"
                "<p>Pending consequential, safety, and unknown items for "
                "this server session. Approving a price, booking, or policy item records and promotes a "
                "canonical decision; price/booking execution is simulated "
                "in-app only, no real price or booking system is connected. "
                "Owner identity here is the in-process owner-agent caller "
                "string on localhost, not authentication.</p>")
    if owner_result:
        body.append(
            "<p>Owner decision: "
            f"approved={esc(str(owner_result.get('approved')))}, "
            f"acknowledged={esc(str(owner_result.get('acknowledged')))}, "
            f"safety_clearance={esc(str(owner_result.get('safety_clearance')))}, "
            f"recorded={esc(str(owner_result.get('recorded')))}, "
            f"promoted={esc(str(owner_result.get('promoted')))}, "
            f"activated={esc(str(owner_result.get('activated')))}, "
            f"fix_registered={esc(str(owner_result.get('fix_registered')))}, "
            f"executed={esc(str(owner_result.get('executed')))}, "
            f"execution_failed={esc(str(owner_result.get('execution_failed')))}, "
            f"simulated={esc(str(owner_result.get('simulated')))}.</p>"
            "<details><summary>Owner decision detail</summary><pre>"
            + esc(json.dumps(owner_result, indent=2)) + "</pre></details>")
    if not pending:
        body.append("<p>No pending owner items.</p>")
    for item in pending:
        item_id = esc(str(item.get("id", "")))
        kind = str(item.get("kind", ""))
        # Options mirror the Shop action contract exactly; the server
        # re-validates, so a forged form value cannot widen authority.
        if kind == "safety":
            action_options = [("acknowledge", "Acknowledge escalation"),
                              ("reject", "Reject")]
        elif kind in ("unknown_issue", "clarification", "unknown_intent"):
            action_options = [("acknowledge", "Acknowledge"),
                              ("teach_and_resolve", "Teach and register fix"),
                              ("reject", "Reject")]
        else:
            action_options = [("approve", "Approve"), ("reject", "Reject")]
        options_html = "".join(
            f'<option value="{esc(value)}">{esc(label)}</option>'
            for value, label in action_options)
        # The taught-fix fields exist only where teach_and_resolve is a
        # permitted action. Safety, price, booking, policy, and
        # price_or_booking items never show a form they cannot use.
        taught_form_html = ""
        if kind in ("unknown_issue", "clarification", "unknown_intent"):
            taught_form_html = (
                "<details><summary>Owner-taught structured fix "
                "(teach and register only; acknowledgement never teaches; "
                "registering a fix does not execute or deliver a repair)</summary>"
                '<label>Issue key <input name="taught_issue_key" '
                'placeholder="dishwasher-grinding"></label><br>'
                '<label>Equipment <input name="taught_equipment" '
                'placeholder="dishwasher"></label><br>'
                '<label>Canonical issue <input name="taught_canonical_issue" size="70"></label><br>'
                '<label>Fix <input name="taught_fix" size="70"></label><br>'
                '<label>Safety <input name="taught_safety" size="70"></label><br>'
                '<label>Symptom slug <input name="taught_symptom" '
                'placeholder="grinding"></label><br>'
                '<label>Symptom aliases, comma separated '
                '<input name="taught_aliases" size="70" placeholder="grinding"></label>'
                "</details>")
        body.append(
            f"<article><h3>{esc(str(item.get('kind', '')))} item {item_id}</h3>"
            f"<p>Customer: {esc(str(item.get('customer_id') or 'none'))}. "
            f"Proposed by: {esc(str(item.get('proposed_by') or 'agent'))}.</p>"
            f"<p>{esc(str(item.get('message') or item.get('detail') or ''))}</p>"
            '<form method="post" action="/owner-decide">'
            f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
            f'<input type="hidden" name="item_id" value="{item_id}">'
            '<label>Decision <select name="decision">'
            + options_html + '</select></label> '
            '<button type="submit">Submit owner decision</button>'
            + taught_form_html + "</form></article>")
    body.append("</section>")
    history = owner_history or []
    body.append("<section><h2>Owner activity history</h2>"
                "<p>Decided items stay visible here, promotion failures "
                "included. Retryable failures can be retried against the "
                "original memory record, no duplicate memory write; a "
                "failed taught fix stays inactive until its promotion "
                "retry succeeds. Registering a taught fix activates it "
                "for reuse; it does not execute or deliver a repair.</p>")
    if not history:
        body.append("<p>No owner decisions yet.</p>")
    for entry in history:
        state = ("retryable failure" if entry.get("retryable")
                 else "completed")
        body.append(
            f"<article><h3>{esc(str(entry.get('kind', '')))} item "
            f"{esc(str(entry.get('item_id', '')))}: {esc(state)}</h3>"
            f"<p>Action: {esc(str(entry.get('action', '')))}. "
            f"Status: {esc(str(entry.get('status', '')))}. "
            f"approved={esc(str(entry.get('approved')))}, "
            f"acknowledged={esc(str(entry.get('acknowledged')))}, "
            f"promoted={esc(str(entry.get('promoted')))}, "
            f"activated={esc(str(entry.get('activated')))}, "
            f"fix_registered={esc(str(entry.get('fix_registered')))}, "
            f"executed={esc(str(entry.get('executed')))}, "
            f"execution_failed={esc(str(entry.get('execution_failed')))}, "
            f"retryable={esc(str(entry.get('retryable')))}.</p>"
            + (f"<p>Promotion error: {esc(str(entry['promotion_error']))}</p>"
               if entry.get("promotion_error") else "")
            + ('<form method="post" action="/owner-retry">'
               f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
               f'<input type="hidden" name="item_id" value="{esc(str(entry.get("item_id", "")))}">'
               '<button type="submit">Retry promotion</button></form>'
               if entry.get("retryable") else "")
            + "</article>")
    body.append("</section>")
    if panel_manifest:
        body.append("<section><h2>Panel manifest</h2>"
                    "<p>Typed panel contracts: owner, inputs, action, gate. "
                    "Owner queue is ordered by attention need, safety first.</p>")
        for entry in panel_manifest:
            body.append(
                f"<p><strong>{esc(str(entry.get('panel', '')))}</strong> "
                f"owner {esc(str(entry.get('owner', '')))}; inputs "
                f"{esc(', '.join(entry.get('inputs', [])))}; action "
                f"{esc(str(entry.get('action', '')))}; gate "
                f"{esc(str(entry.get('gate', '')))}; count "
                f"{esc(str(entry.get('count', 0)))}.</p>")
        body.append("</section>")
    if fulfillment_ledger:
        body.append("<section><h2>Fulfillment ledger</h2>"
                    "<p>Closure only when all five criteria are receipted: "
                    "captured, authority checked, action taken, receipt "
                    "recorded, customer outcome confirmed. Open entries "
                    "are not resolved. Customerless entries close "
                    "administratively, distinctly, with no customer "
                    "receipt claimed.</p>")
        if fulfillment_result:
            body.append(
                "<p>Fulfillment: "
                f"{esc(str(fulfillment_result.get('fulfillment_id', '')))} "
                f"{esc(str(fulfillment_result.get('status', '')))}; "
                f"closure_basis={esc(str(fulfillment_result.get('closure_basis', '')))}.</p>")
        for entry in fulfillment_ledger:
            fid = esc(str(entry.get('fulfillment_id', '')))
            body.append(
                f"<article><p>{esc(str(entry.get('kind', '')))} "
                f"{fid}: "
                f"{esc(str(entry.get('status', '')))}; customer "
                f"{esc(str(entry.get('customer_id') or 'none'))}; missing "
                f"{esc(', '.join(entry.get('missing', [])) or 'none')}.</p>")
            if entry.get('status') == 'open':
                if entry.get('customer_id'):
                    body.append(
                        '<form method="post" action="/fulfillment-confirm">'
                        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
                        f'<input type="hidden" name="fulfillment_id" value="{fid}">'
                        '<input type="hidden" name="mode" value="customer">'
                        '<label>Customer ID <input name="customer_id"></label> '
                        '<label>Outcome receipt <input name="receipt" size="40"></label> '
                        '<button type="submit">Confirm customer outcome</button></form>')
                else:
                    body.append(
                        '<form method="post" action="/fulfillment-confirm">'
                        f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
                        f'<input type="hidden" name="fulfillment_id" value="{fid}">'
                        '<input type="hidden" name="mode" value="administrative">'
                        '<label>Administrative receipt <input name="receipt" size="40"></label> '
                        '<button type="submit">Close administratively (no customer)</button></form>')
            body.append("</article>")
        body.append("</section>")
    if voice_result:
        reply = str(voice_result.get("reply") or "")
        notes = []
        if voice_result.get("safety_escalated"):
            notes.append("Safety escalated, no fix offered.")
        if voice_result.get("pending_owner_id"):
            notes.append("Owner gate: pending owner approval, no commitment made.")
        if voice_result.get("reused_prior_fix"):
            notes.append("Reused prior fix, intake skipped.")
        body.append(
            "<section><h2>Voice intake result</h2>"
            f"<p>Agent: {esc(str(voice_result.get('agent', '')))}. "
            f"Authority: {esc(str(voice_result.get('authority', '')))}.</p>"
            f'<p id="voice-reply" data-auto-speak="{"1" if speak_reply else "0"}">'
            f"{esc(reply)}</p>"
            + "".join(f"<p>{esc(note)}</p>" for note in notes)
            + "<details><summary>Structured detail</summary><pre>"
            + esc(json.dumps(voice_result, indent=2)) + "</pre></details></section>")
    if error:
        body.append(f"<section><h2>Run failed loud</h2><p>{esc(error)}</p></section>")
    if result:
        body.append("<section><h2>Result</h2><p>Repeat issue reused prior fix without "
                    "restarting intake.</p></section>")
        for step in result["steps"]:
            r = step["result"]
            summary = r.get("reply") or r.get("outcome") or r.get("state") or ""
            if r.get("reused_prior_fix"):
                summary += " Reused prior fix, intake skipped."
            if r.get("status") == "pending_owner":
                summary += " Owner gate: blocked pending approval."
            if r.get("round_trip_verified"):
                summary += f" Artifact {r.get('content_hash', '')[:12]} round trip verified."
            evidence = "".join(f"<li>{esc(str(e))}</li>" for e in r.get("evidence", []))
            prov = r.get("provenance") or {}
            prov_line = ""
            if prov:
                prov_line = (f"<p>Provenance: source {esc(str(prov.get('source', '')))}, "
                             f"issue {esc(str(prov.get('issue_key', '')))}, "
                             f"by {esc(str(prov.get('source_agent', '')))}.</p>")
            auth_line = (f"<p>Authority: {esc(str(r['authority']))}.</p>"
                         if r.get("authority") else "")
            if r.get("safety_escalated"):
                summary += " Safety escalated, no fix offered."
            body.append(f"<section><h3>{esc(step['title'])}</h3><p>{esc(str(summary))}</p>"
                        + prov_line + auth_line
                        + (f"<p>Evidence:</p><ul>{evidence}</ul>" if evidence else "")
                        + f"<details><summary>Structured detail</summary><pre>{esc(json.dumps(r, indent=2))}</pre></details></section>")
        body.append("<section><h2>Decision traces</h2>")
        for t in result["traces"]:
            body.append(f"<p><strong>{esc(t['proposed_by'])}</strong>: {esc(t['proposal'])} "
                        f"Authority: {esc(t['authority'])}. Action: {esc(t['action'])}. "
                        f"Outcome: {esc(t['outcome'])}.</p>")
        body.append("</section>")
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<title>Main Street Call Support Memory</title></head><body>"
            + "".join(body) + VOICE_SCRIPT + "</body></html>")


def make_server(local_dev: bool, port: int) -> tuple[ThreadingHTTPServer, str, str]:
    # One store and one Shop for the server lifetime: memories written by
    # one browser request and pending owner items survive into the next.
    store: ContextStore = LocalDevStore(load_seed()) if local_dev else MekoStore()
    shop = Shop(store)
    label = store.label
    csrf_token = secrets.token_urlsafe(32)
    run_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._send(render_page(label, csrf_token=csrf_token,
                                   pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()]))

        def do_POST(self) -> None:
            if self.path not in ("/run", "/intake", "/owner-decide", "/owner-retry",
                                 "/fulfillment-confirm"):
                self.send_error(404)
                return
            form = self._form()
            if not self._origin_ok() or form is None or not secrets.compare_digest(
                    form.get("csrf_token", [""])[0], csrf_token):
                self.send_error(403, "CSRF check failed")
                return
            try:
                with run_lock:
                    if self.path == "/intake":
                        message = form.get("message", [""])[0].strip()
                        speak = form.get("speak", [""])[0] == "1"
                        if not message or len(message) > 1000:
                            self._send(render_page(
                                label, csrf_token=csrf_token,
                                voice_message=message[:1000], speak_reply=speak,
                                pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                                error="Message must be 1 to 1000 characters."),
                                status=400)
                            return
                        voice_result = voice_intake(shop, message)
                        self._send(render_page(
                            label, csrf_token=csrf_token,
                            voice_result=voice_result, voice_message=message,
                            speak_reply=speak,
                            pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()]))
                        return
                    if self.path == "/fulfillment-confirm":
                        fulfillment_id = form.get(
                            "fulfillment_id", [""])[0].strip()
                        mode = form.get("mode", [""])[0].strip()
                        receipt = form.get("receipt", [""])[0].strip()
                        if not fulfillment_id or not receipt \
                                or mode not in ("customer", "administrative"):
                            self._send(render_page(
                                label, csrf_token=csrf_token,
                                pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                                error="Fulfillment confirmation must name an entry, a mode, and a receipt."),
                                status=400)
                            return
                        if mode == "customer":
                            fulfillment_result = shop.confirm_customer_outcome(
                                fulfillment_id,
                                form.get("customer_id", [""])[0].strip(),
                                receipt)
                        else:
                            fulfillment_result = shop.close_customerless_administrative(
                                fulfillment_id, caller="owner-agent",
                                receipt=receipt)
                        self._send(render_page(
                            label, csrf_token=csrf_token,
                            pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                            fulfillment_result=fulfillment_result))
                        return
                    if self.path == "/owner-retry":
                        item_id = form.get("item_id", [""])[0].strip()
                        if not item_id:
                            self._send(render_page(
                                label, csrf_token=csrf_token,
                                pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                                error="Promotion retry must name an item."),
                                status=400)
                            return
                        owner_result = shop.owner_retry_promotion(
                            item_id, caller="owner-agent")
                        self._send(render_page(
                            label, csrf_token=csrf_token,
                            pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                            owner_result=owner_result))
                        return
                    if self.path == "/owner-decide":
                        item_id = form.get("item_id", [""])[0].strip()
                        decision = form.get("decision", [""])[0].strip()
                        if decision not in OWNER_ACTIONS or not item_id:
                            self._send(render_page(
                                label, csrf_token=csrf_token,
                                pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                                error="Owner decision must name an item and a valid owner action."),
                                status=400)
                            return
                        taught_fix = None
                        taught_values = {
                            name: form.get(f"taught_{name}", [""])[0].strip()
                            for name in ("issue_key", "equipment",
                                         "canonical_issue", "fix", "safety",
                                         "symptom", "aliases")}
                        if any(taught_values.values()):
                            if not all(taught_values.values()):
                                self._send(render_page(
                                    label, csrf_token=csrf_token,
                                    pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                                    error="Owner-taught fix needs every structured field, or none."),
                                    status=400)
                                return
                            aliases = [a.strip() for a in
                                       taught_values["aliases"].split(",") if a.strip()]
                            taught_fix = {
                                "issue_key": taught_values["issue_key"],
                                "equipment": taught_values["equipment"],
                                "canonical_issue": taught_values["canonical_issue"],
                                "fix": taught_values["fix"],
                                "safety": taught_values["safety"],
                                "required_symptom_groups": 1,
                                "symptom_groups": [{
                                    "role": "primary",
                                    "alternatives": [{
                                        "symptom": taught_values["symptom"],
                                        "polarity": "affirmed",
                                        "aliases": aliases}]}]}
                        # Action passes through un-collapsed; Shop
                        # validates it against the item kind.
                        owner_result = shop.owner_decide(
                            item_id, decision,
                            caller="owner-agent", taught_fix=taught_fix)
                        self._send(render_page(
                            label, csrf_token=csrf_token,
                            pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()],
                            owner_result=owner_result))
                        return
                    result = run_demo(store, emit=lambda _line: None, shop=shop)
                self._send(render_page(label, result=result, csrf_token=csrf_token,
                                       pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()]))
            except ContractError as exc:
                # Authority-contract refusal: fail loud, item unchanged.
                self._send(render_page(label, error=f"ContractError: {exc}",
                                       csrf_token=csrf_token,
                                       pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()]),
                           status=400)
            except Exception as exc:  # fail loud, status included
                status = (404 if isinstance(exc, KeyError)
                          else 403 if isinstance(exc, PermissionError)
                          else 500)
                self._send(render_page(label, error=f"{type(exc).__name__}: {exc}",
                                       csrf_token=csrf_token,
                                       pending_owner=shop.attention_queue(), owner_history=shop.owner_history, panel_manifest=shop.panel_manifest(), fulfillment_ledger=[e.as_dict() for e in shop.fulfillment_ledger.values()]),
                           status=status)

        def _origin_ok(self) -> bool:
            actual_port = self.server.server_address[1]
            allowed = {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}
            host = self.headers.get("Host")
            if host is not None and host not in allowed:
                return False
            for header in ("Origin", "Referer"):
                value = self.headers.get(header)
                if value:
                    parsed = urllib.parse.urlparse(value)
                    if parsed.netloc not in allowed:
                        return False
            return True

        def _form(self) -> dict[str, list[str]] | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if length < 0 or length > 16384:
                return None
            body = self.rfile.read(length).decode("utf-8", "replace")
            return urllib.parse.parse_qs(body)

        def _send(self, page: str, status: int = 200) -> None:
            data = page.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.shop = shop  # type: ignore[attr-defined]
    return server, label, csrf_token

def serve(local_dev: bool, port: int) -> int:
    server, label, _token = make_server(local_dev, port)
    print(f"Serving on http://127.0.0.1:{port} store={label}")
    server.serve_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Main Street Call Support Memory (ContextCon slice)")
    parser.add_argument("--local-dev", action="store_true",
                        help="offline local store, labeled NOT MEKO. Without this flag, live Meko is required.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--max-results", type=int, default=None,
                        help="research only: result cap, hard-capped in exa_research")
    parser.add_argument("command", nargs="?", default="demo",
                        choices=["demo", "serve", "research"])
    parser.add_argument("query", nargs="*",
                        help="research only: explicit general support question")
    args = parser.parse_args(argv)
    try:
        if args.command == "research":
            from exa_research import ExaResearch, ResearchError
            try:
                receipt = ExaResearch().search(
                    " ".join(args.query), max_results=args.max_results)
            except ResearchError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(receipt.as_dict(), indent=2))
            return 0
        if args.command == "serve":
            return serve(args.local_dev, args.port)
        store: ContextStore = LocalDevStore(load_seed()) if args.local_dev else MekoStore()
        run_demo(store)
    except ContextStoreError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
