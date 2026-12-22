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


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{field_name} must be a non-empty string")
    return value


@dataclass(frozen=True)
class EvidenceSpan:
    text: str
    start: int | None = None
    end: int | None = None

    def __post_init__(self) -> None:
        _require_str(self.text, "evidence.text")
        if (self.start is None) != (self.end is None):
            raise ContractError("evidence.start and evidence.end must be set together")
        if self.start is not None and not (0 <= self.start < (self.end or 0)):
            raise ContractError("evidence span must satisfy 0 <= start < end")


@dataclass(frozen=True)
class SafetyClassification:
    classification: str  # hazard | safe | unknown
    hazard_type: str
    appliance: str | None
    polarity: str  # affirmed | negated | unknown
    evidence: tuple[EvidenceSpan, ...]
    action: str  # escalate | proceed

    def __post_init__(self) -> None:
        if self.classification not in ("hazard", "safe", "unknown"):
            raise ContractError(f"safety.classification invalid: {self.classification!r}")
        _require_str(self.hazard_type, "safety.hazard_type")
        if self.polarity not in ("affirmed", "negated", "unknown"):
            raise ContractError(f"safety.polarity invalid: {self.polarity!r}")
        if self.action not in ("escalate", "proceed"):
            raise ContractError(f"safety.action invalid: {self.action!r}")
        if self.classification in ("hazard", "unknown") and self.action != "escalate":
            raise ContractError("hazard/unknown safety classification must escalate")
        if self.classification == "safe" and self.action != "proceed":
            raise ContractError("safe safety classification must proceed")


@dataclass(frozen=True)
class Intent:
    kind: str  # safety | refund | price | booking | price_booking | support | unknown
    operation: str
    entities: dict[str, Any] = field(default_factory=dict)
    requires_owner: bool = False

    def __post_init__(self) -> None:
        if self.kind not in ("safety", "refund", "price", "booking",
                             "price_booking", "support", "unknown"):
            raise ContractError(f"intent.kind invalid: {self.kind!r}")
        _require_str(self.operation, "intent.operation")
        if not isinstance(self.entities, dict):
            raise ContractError("intent.entities must be an object")
        if self.kind in ("safety", "refund", "price", "booking",
                         "price_booking", "unknown") and not self.requires_owner:
            raise ContractError(f"intent {self.kind} must require owner")


@dataclass(frozen=True)
class Issue:
    issue_key: str
    equipment: str
    canonical_issue: str
    fix: str
    safety: str
    symptom_groups: tuple[tuple[str, ...], ...]
    required_symptom_groups: int
    source_agent: str | None = None

    def __post_init__(self) -> None:
        _require_str(self.issue_key, "issue.issue_key")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.issue_key):
            raise ContractError(f"issue.issue_key invalid: {self.issue_key!r}")
        _require_str(self.equipment, "issue.equipment")
        _require_str(self.canonical_issue, "issue.canonical_issue")
        _require_str(self.fix, "issue.fix")
        _require_str(self.safety, "issue.safety")
        if not self.symptom_groups or any(not g or any(not str(x).strip() for x in g)
                                           for g in self.symptom_groups):
            raise ContractError("issue.symptom_groups must be non-empty groups of phrases")
        if not isinstance(self.required_symptom_groups, int) or isinstance(
                self.required_symptom_groups, bool) or not (
                1 <= self.required_symptom_groups <= len(self.symptom_groups)):
            raise ContractError("issue.required_symptom_groups out of range")


@dataclass(frozen=True)
class Authorization:
    required_role: str
    approval_required: bool

    def __post_init__(self) -> None:
        _require_str(self.required_role, "policy.authorization.required_role")
        if not isinstance(self.approval_required, bool):
            raise ContractError("policy.authorization.approval_required must be boolean")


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
        if self.status not in ("active", "inactive", "draft"):
            raise ContractError(f"policy.status invalid: {self.status!r}")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ContractError("policy.version must be a positive integer")

    @classmethod
    def from_dict(cls, raw: Any, where: str = "policy") -> "Policy":
        if not isinstance(raw, dict):
            raise ContractError(f"{where} must be an object")
        auth = raw.get("authorization")
        if not isinstance(auth, dict):
            raise ContractError(f"{where}.authorization must be an object")
        try:
            return cls(raw.get("policy_id"), raw.get("policy_type"), raw.get("action"),
                       raw.get("text"),
                       Authorization(auth.get("required_role"),
                                     auth.get("approval_required")),
                       raw.get("status"), raw.get("version"))
        except ContractError as exc:
            raise ContractError(f"{where}: {exc}") from exc


@dataclass(frozen=True)
class MemoryIdentity:
    record_type: str
    issue_key: str
    source_agent: str
    synthetic: bool

    def __post_init__(self) -> None:
        if self.record_type not in ("solved_fix", "prior_fix"):
            raise ContractError(f"memory.record_type invalid: {self.record_type!r}")
        _require_str(self.issue_key, "memory.issue_key")
        _require_str(self.source_agent, "memory.source_agent")
        if self.synthetic is not True:
            raise ContractError("memory.synthetic must be true")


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


def _safety_hit(text: str) -> str | None:
    lowered = text.lower()
    # Negated hazards are not hazards: "not leaking", "no smell of gas".
    # Scrub only the negated phrase so a second real hazard still hits.
    lowered = re.sub(
        r"\b(?:not(?!\s+only\b)|no|never|isn'?t|aren'?t|wasn'?t|weren'?t|"
        r"doesn'?t|don'?t|without)\s+(?:really\s+|actually\s+)?"
        r"(?:have\s+|had\s+|get\s+|gets\s+|got\s+|see\s+|seen\s+|saw\s+|"
        r"notice\s+|noticed\s+)?(?:a\s+|any\s+)?"
        r"(?:gas\s+(?:problem|issue|leak|smell|odor|odour)|"
        r"(?:smell|odor|odour)\s+(?:like\s+|of\s+)?(?:gas|propane)|"
        r"leak\w*|jolt\w*|smoke|fire|spark\w*|burning smell)\b",
        " ", lowered)
    # Utility bills and ruled-out attribution are not hazards:
    # "gas bill is high", "headache from work, not the furnace".
    lowered = re.sub(r"\b(?:gas|electric|propane|utility|power)\s+bill\b",
                     "bill", lowered)
    lowered = re.sub(
        r"\bnot\s+(?:the\s+|a\s+)?"
        r"(?:furnace|dryer|water heater|oven|stove|range|gas|propane)\b",
        " ", lowered)
    # A fuel appliance that is leaking is a hazard before the fuel word
    # is scrubbed below: "gas furnace is leaking", "gas dryer leaking".
    fuel_appliance = r"(?:gas|propane)(?:[-\s]powered)?\s+(?:dryer|washer|oven|stove|range|furnace|water heater|grill)"
    if re.search(rf"\b{fuel_appliance}\b[^.?!]{{0,30}}\bleak\w*\b", lowered) or \
            re.search(rf"\bleak\w*\b[^.?!]{{0,30}}\b{fuel_appliance}\b", lowered):
        return "fuel appliance leak"
    # Fuel/power type alone is not a hazard: "gas water heater rattling",
    # "gas-powered dryer will not heat", "electric dryer". Keep the
    # appliance noun so "furnace/water heater leaking" still hits.
    lowered = re.sub(
        r"\b(?:gas|propane|electric)(?:[-\s]powered)?\s+"
        r"(dryer|washer|oven|stove|range|furnace|water heater|grill)\b",
        r"\1", lowered)
    lowered = re.sub(
        r"\b(?:gas|propane|electric)[-\s]powered\b", "appliance", lowered)
    lowered = re.sub(r"\bburnt\s+out\b", "worn out", lowered)
    for pattern in SAFETY_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            return match.group(0)
    if re.search(r"\bgas\b", lowered):
        return "gas"
    return None


def _asks_price_or_booking(text: str) -> tuple[bool, bool]:
    lowered = text.lower()
    if re.search(r"(?:take|accept)\s+(?:card|credit|debit|cash|checks?)", lowered):
        lowered = re.sub(r"\bpay\w*\b", " ", lowered)
    return (any(re.search(p, lowered) for p in PRICE_PATTERNS),
            any(re.search(p, lowered) for p in BOOKING_PATTERNS))


# --- Contract extraction at the edge -------------------------------------
# Regex lives here and in the pattern lists above: bounded lexical
# extraction into typed contracts. Decision code below consumes
# SafetyClassification / Intent / Policy, never raw customer text.

_UNKNOWN_SAFETY = re.compile(
    r"\b(?:is it safe|not sure (?:if )?(?:it'?s )?safe|unsafe|dangerous|"
    r"hazard\w*|could (?:this|it) hurt|should i unplug)\b")
_HAZARD_TYPES = (
    ("gas", ("gas", "propane", "rotten egg", "sulfur", "sulphur", "carbon monoxide", "co alarm", "co detector")),
    ("electrical", ("spark", "flash", "arc", "jolt", "shock", "zap", "outlet", "socket", "plug", "breaker", "electric")),
    ("fire", ("smoke", "fire", "flame", "burn", "scorch", "overheat", "hot")),
    ("water", ("flood", "wet", "water")),
    ("symptom", ("dizzy", "lightheaded", "nausea", "nauseous", "headache", "fainted", "fainting")),
)


def classify_safety(text: str) -> SafetyClassification:
    """Extract a typed safety classification from raw text (edge only)."""
    appliance = _equipment(text)
    hit = _safety_hit(text)
    if hit:
        lowered = text.lower()
        start = lowered.find(hit.lower())
        span = (EvidenceSpan(hit, start, start + len(hit)) if start >= 0
                else EvidenceSpan(hit))
        hazard_type = "other"
        for name, needles in _HAZARD_TYPES:
            if any(n in hit.lower() for n in needles):
                hazard_type = name
                break
        result = SafetyClassification("hazard", hazard_type, appliance,
                                      "affirmed", (span,), "escalate")
    elif _UNKNOWN_SAFETY.search(text.lower()):
        result = SafetyClassification(
            "unknown", "unknown", appliance, "unknown",
            (EvidenceSpan("safety uncertainty stated"),), "escalate")
    else:
        result = SafetyClassification("safe", "none", appliance, "negated",
                                      (), "proceed")
    if safety_action(result) != result.action:
        raise ContractError("safety rule table disagrees with classification")
    return result


def parse_intent(text: str) -> Intent:
    """Extract a typed intent from raw text (edge only)."""
    lowered = text.lower().strip()
    safety = classify_safety(text)
    entities: dict[str, Any] = {"equipment": _equipment(text),
                                "equipments": sorted(_equipments(text))}
    day = re.search(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b", lowered)
    clock = re.search(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|morning|afternoon|evening)\b", lowered)
    if day:
        entities["date"] = day.group(1)
    if clock:
        entities["time"] = clock.group(1)
    if safety.classification in ("hazard", "unknown"):
        intent = Intent("safety", "escalate", entities, True)
    elif re.search(r"\brefunds?\b|money back", lowered):
        intent = Intent("refund", "issue_refund", entities, True)
    else:
        asks_price, asks_booking = _asks_price_or_booking(text)
        if asks_price and asks_booking:
            intent = Intent("price_booking", "quote_and_book", entities, True)
        elif asks_price:
            intent = Intent("price", "quote", entities, True)
        elif asks_booking:
            intent = Intent("booking", "create", entities, True)
        elif not lowered or not _terms(text):
            intent = Intent("unknown", "clarify", entities, True)
        else:
            intent = Intent("support", "diagnose", entities, False)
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
            if isinstance(provenance, str):
                provenance = {"synthetic": True, "source_agent": fix["source_agent"],
                              "issue_key": fix["issue_key"], "note": provenance}
            self.records.append(Record(
                f"SOLVED FIX [{fix['issue_key']}]: {fix['issue']} -> {fix['fix']}",
                "memory", metadata={"provenance": provenance,
                                    "agent_id": fix["source_agent"],
                                    "record_type": "solved_fix",
                                    "issue_key": fix["issue_key"],
                                    "source_agent": fix["source_agent"],
                                    "synthetic": True}))
        self.conversations: list[dict[str, Any]] = []

    def search(self, query: str, agent_id: str) -> list[Record]:
        q = _terms(query)
        scored = []
        for rec in self.records:
            overlap = len(q & _terms(rec.text))
            if overlap:
                scored.append(Record(rec.text, rec.source, float(overlap), dict(rec.metadata)))
        return sorted(scored, key=lambda r: r.score, reverse=True)

    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]:
        memory_id = uuid.uuid4().hex[:12]
        metadata: dict[str, Any] = {"provenance": provenance,
                                    "agent_id": agent_id, "id": memory_id}
        for key in ("record_type", "issue_key", "source_agent", "synthetic"):
            if key in provenance:
                metadata[key] = provenance[key]
        self.records.append(Record(text, "memory", metadata=metadata))
        return {"stored": True, "store": self.label, "id": memory_id}

    def promote_memory(self, memory_id: str, agent_id: str) -> dict[str, Any]:
        for rec in self.records:
            if rec.metadata.get("id") == memory_id:
                rec.metadata["promoted"] = True
                rec.metadata["promoted_by"] = agent_id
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


    @staticmethod
    def _contract(payload: Any, operation: str,
                  required: tuple[str, ...] = (),
                  one_of: tuple[tuple[str, ...], ...] = ()) -> dict[str, Any]:
        """Explicit Meko response contract. A missing required field is a
        contract violation, never a value we manufacture locally."""
        if not isinstance(payload, dict):
            raise ContextStoreError(
                f"Meko {operation} contract violation: expected object, "
                f"got {type(payload).__name__}")
        for name in required:
            if payload.get(name) in (None, ""):
                raise ContextStoreError(
                    f"Meko {operation} contract violation: missing {name}")
        for group in one_of:
            if not any(payload.get(name) not in (None, "") for name in group):
                raise ContextStoreError(
                    f"Meko {operation} contract violation: missing one of {group}")
        return payload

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
                "conversation_create", one_of=(("conversation_id", "id"),))
            cid = payload.get("conversation_id") or payload.get("id")
            self._conversation_ids[agent_id] = str(cid)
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

    def search(self, query: str, agent_id: str) -> list[Record]:
        result = self._call_tool("context_search", self._args({
            "query": query, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "limit": 10}))
        payload = self._tool_payload(result, "context_search")
        if not isinstance(payload, dict):
            raise ContextStoreError(
                f"Malformed Meko context_search result: expected object, got {type(payload).__name__}")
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
                    text = item.get("text") or item.get("content") or item.get("memory") or item.get("chunk_text") or ""
                    if not text:
                        raise ContextStoreError(
                            f"Malformed Meko context_search {bucket} item with no text: {str(item)[:300]}")
                    records.append(Record(str(text), bucket,
                                          float(item.get("score") or 0), item))
                elif isinstance(item, str) and item:
                    records.append(Record(item, bucket))
                else:
                    raise ContextStoreError(
                        f"Malformed Meko context_search {bucket} item: {str(item)[:300]}")
        return records

    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]:
        result = self._call_tool("memory_add", self._args({
            "text": text, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "metadata": json.dumps(provenance)}))
        payload = self._contract(self._tool_payload(result, "memory_add"),
                                 "memory_add",
                                 one_of=(("id", "memory_id", "results", "stored", "ok"),))
        if "results" in payload:
            results = payload["results"]
            if not (isinstance(results, list) and results
                    and isinstance(results[0], dict) and results[0].get("id")):
                raise ContextStoreError(
                    "Meko memory_add contract violation: results[0].id missing")
        return payload

    def promote_memory(self, memory_id: str, agent_id: str) -> dict[str, Any]:
        # Promotion is one-way into the datapack shared knowledge layer.
        payload = self._tool_payload(self._call_tool("memory_promote", self._args({
            "conversation_id": self._ensure_conversation(agent_id),
            "memory_ids": [memory_id], "agent_id": agent_id})), "memory_promote")
        return self._contract(payload, "memory_promote",
                              one_of=(("promoted", "inserted_ids", "memory_ids",
                                       "results", "ok"),))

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
            return self._contract(payload, "conversation_add_message",
                                  one_of=(("ok", "stored", "id", "message_id",
                                           "conversation_id"),))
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
            "knowledgebase_upload_document",
            one_of=(("already_uploaded", "upload_url", "presigned_url", "url"),))
        if payload.get("already_uploaded"):
            return {"already_uploaded": True, "content_hash": digest, "state": "completed", "store": self.label}
        url = payload.get("upload_url") or payload.get("presigned_url") or payload.get("url")
        if not url:
            raise ContextStoreError("Knowledge upload returned no presigned URL (payload withheld)")
        # S3 presigned POST: form `fields` go as multipart/form-data with
        # the file part last; a raw body POST fails 412.
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        boundary = f"----mainstreet{uuid.uuid4().hex}"
        body = b""
        for name, value in fields.items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n").encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: text/markdown\r\n\r\n").encode()
        body += content + f"\r\n--{boundary}--\r\n".encode()
        status, _, raw = self.upload_transport(
            str(url), {"Content-Type": f"multipart/form-data; boundary={boundary}",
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
            st = self._contract(st, "knowledgebase_document_status",
                                required=("state",))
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
            pack = self._contract(pack, "datapack_list item",
                                  one_of=(("datapack_id", "id"),))
            pid = pack.get("datapack_id") or pack.get("id")
            name = pack.get("datapack_name") or pack.get("name")
            if self.datapack and self.datapack in (pid, name):
                self.datapack = str(pid)
                return self.datapack
            if not self.datapack and self.allow_default_datapack and name == "meko_default_datapack":
                self.datapack = str(pid)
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
                records.append(Record(text, "knowledge_base",
                                      float(item.get("score") or 0), item))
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
            payload = self._contract(payload, "artifact_put",
                                     one_of=(("content_hash", "hash"),))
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
        payload = self._contract(payload, "artifact_get",
                                 required=("content_base64",))
        encoded = payload.get("content_base64")
        try:
            data = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise ContextStoreError(f"artifact_get content is not valid base64: {exc}") from exc
        if hashlib.sha256(data).hexdigest() != content_hash:
            raise ContextStoreError("artifact_get round trip hash mismatch")
        return data


def _issue_from_entry(entry: Any, where: str) -> Issue:
    if not isinstance(entry, dict):
        raise ContractError(f"{where} must be an object")
    groups = entry.get("symptom_groups")
    if groups is None and isinstance(entry.get("symptom_terms"), list):
        groups = [[s] for s in entry["symptom_terms"]]
    if not isinstance(groups, list):
        raise ContractError(f"{where}.symptom_groups must be a list")
    try:
        return Issue(
            issue_key=entry.get("issue_key"), equipment=entry.get("equipment"),
            canonical_issue=entry.get("canonical_issue") or entry.get("issue"),
            fix=entry.get("fix"), safety=entry.get("safety"),
            symptom_groups=tuple(tuple(g) if isinstance(g, list) else (g,)
                                 for g in groups),
            required_symptom_groups=entry.get("required_symptom_groups", 2),
            source_agent=entry.get("source_agent"))
    except ContractError as exc:
        raise ContractError(f"{where}: {exc}") from exc


def validate_seed(seed: Any) -> dict[str, Any]:
    """Validate the whole seed contract at startup. Invalid seed fails
    loud with the field name; no silent defaults for required fields."""
    if not isinstance(seed, dict):
        raise ContractError("seed must be an object")
    if seed.get("synthetic") is not True:
        raise ContractError("seed.synthetic must be true")
    _require_str(seed.get("notice"), "seed.notice")
    customers = seed.get("customers")
    if not isinstance(customers, list) or not customers:
        raise ContractError("seed.customers must be a non-empty list")
    seen_ids = set()
    for i, customer in enumerate(customers):
        where = f"seed.customers[{i}]"
        if not isinstance(customer, dict):
            raise ContractError(f"{where} must be an object")
        for name in ("id", "label", "equipment"):
            _require_str(customer.get(name), f"{where}.{name}")
        if customer["id"] in seen_ids:
            raise ContractError(f"{where}.id duplicate: {customer['id']!r}")
        seen_ids.add(customer["id"])
    shop = seed.get("shop")
    if not isinstance(shop, dict):
        raise ContractError("seed.shop must be an object")
    _require_str(shop.get("name"), "seed.shop.name")
    policies = shop.get("policies")
    if not isinstance(policies, list) or not policies:
        raise ContractError("seed.shop.policies must be a non-empty list")
    policy_ids = set()
    for i, raw in enumerate(policies):
        policy = Policy.from_dict(raw, f"seed.shop.policies[{i}]")
        if policy.policy_id in policy_ids:
            raise ContractError(f"seed.shop.policies[{i}].policy_id duplicate")
        policy_ids.add(policy.policy_id)
    for section in ("playbook", "prior_fixes"):
        entries = seed.get(section)
        if not isinstance(entries, list) or not entries:
            raise ContractError(f"seed.{section} must be a non-empty list")
        for i, entry in enumerate(entries):
            issue = _issue_from_entry(entry, f"seed.{section}[{i}]")
            if issue.equipment not in EQUIPMENT:
                raise ContractError(
                    f"seed.{section}[{i}].equipment unknown: {issue.equipment!r}")
            if section == "prior_fixes":
                _require_str(entry.get("source_agent"),
                             f"seed.prior_fixes[{i}].source_agent")
                prov = entry.get("provenance")
                if not isinstance(prov, dict):
                    raise ContractError(f"seed.prior_fixes[{i}].provenance must be an object")
                if prov.get("issue_key") != issue.issue_key:
                    raise ContractError(f"seed.prior_fixes[{i}].provenance.issue_key mismatch")
                if prov.get("source_agent") != entry.get("source_agent"):
                    raise ContractError(f"seed.prior_fixes[{i}].provenance.source_agent mismatch")
                if prov.get("synthetic") is not True:
                    raise ContractError(f"seed.prior_fixes[{i}].provenance.synthetic must be true")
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
                issue = _issue_from_entry(entry, f"seed.{section}[{i}]")
                self.issues[issue.issue_key] = issue
        self.policies: dict[str, Policy] = {
            policy.policy_type: policy for policy in (
                Policy.from_dict(raw, f"seed.shop.policies[{i}]")
                for i, raw in enumerate(self.seed["shop"]["policies"]))}
        self.traces: list[Trace] = []
        self.pending_owner: list[dict[str, Any]] = []

    def _trace(self, proposed_by: str, proposal: str, evidence: list[str],
               authority: str, action: str, outcome: str) -> Trace:
        trace = Trace(uuid.uuid4().hex[:10], proposed_by, proposal, evidence,
                      authority, action, outcome)
        self.traces.append(trace)
        return trace

    def _pending(self, kind: str, detail: str, customer_id: str = "",
                 message: str = "", proposed_by: str = "") -> dict[str, Any]:
        item = {"kind": kind, "detail": detail, "customer_id": customer_id,
                "message": message or detail, "proposed_by": proposed_by,
                "status": "pending_owner", "id": uuid.uuid4().hex[:10]}
        self.pending_owner.append(item)
        return item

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
        safety = classify_safety(message)
        if safety_action(safety) == "escalate":
            return self._safety_escalation("receptionist-agent", customer_id, message, safety)
        hits = self.store.search(message, "receptionist-agent")
        trusted = [x for x in (self._trusted_fix(h, message) for h in hits) if x]
        if not trusted:
            return {"agent": "receptionist-agent", "handoff": False,
                    "reply": "No known fix in shared context yet; support will search before solving.",
                    "evidence": [h.text for h in hits[:3]],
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
        intent = parse_intent(request)
        if intent.kind != "refund":
            return {"agent": "support-agent", "knowledge_gated": False,
                    "reply": "That request does not ask for a refund, so no refund policy applies.",
                    "evidence": [], "pending_owner_id": None,
                    "intent": asdict(intent),
                    "authority": "no refund policy triggered"}
        hits = self.store.search_knowledge(request + " refund owner approval policy", "support-agent")
        evidence = [h.text for h in hits[:3]]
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
        safety = classify_safety(message)
        if safety_action(safety) == "escalate":
            return self._safety_escalation("receptionist-agent", customer_id, message, safety)
        mixed = _equipments(message)
        if len(mixed) > 1:
            return self._clarification("receptionist-agent", customer_id, message, mixed)
        intent = parse_intent(message)
        route = intent_route(intent)
        asks_price = intent.kind in ("price", "price_booking", "refund")
        asks_booking = intent.kind in ("booking", "price_booking")
        if route == "support":
            handoff = self.receptionist_repeat_lookup(customer_id, message)
            if handoff.get("handoff"):
                return handoff
        evidence = [r.text for r in self.store.search(message, "receptionist-agent")[:3]]
        pending_id = None
        if route == "owner_queue" or route == "policy_gate":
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
        """One symptom gate shared by reuse and playbook matching.

        Returns matched symptom groups. Reuse and first-solve must agree,
        or a paraphrase gets solved twice and duplicate memory written.
        """
        lowered = issue.lower()
        if entry.issue_key != "dryer-no-heat" and re.search(
                r"\b(?:no|not|never|without)\s+(?:\w+\s+){0,2}?(?:water|noise|hum\w*|standing)\b",
                lowered):
            return []
        terms = _terms(issue)
        groups = entry.symptom_groups
        matched = []
        for group in groups:
            for phrase in group:
                if phrase == "no heat":
                    if re.search(r"\b(?:no|not|never|without|doesn'?t|does not|isn'?t)\b[^.?!]{0,20}\bheat\w*\b|\bcold\b|no heat", lowered):
                        matched.append(phrase); break
                    continue
                phrase_terms = _terms(phrase)
                if phrase_terms and phrase_terms <= terms:
                    matched.append(phrase); break
        required = entry.required_symptom_groups
        return matched if len(matched) >= required else []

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
        if provenance.get("synthetic") is not True:
            return None
        entry = self._canonical_entry(identity.issue_key)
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
        return {"agent": "support-agent", "reply": reply, "reused_prior_fix": True,
                "intake_skipped": True, "evidence": [best["canonical_text"]],
                "provenance": provenance,
                "authority": "support reuse of provenance-checked memory",
                "trace_id": trace.trace_id}

    # Support: search before solving, write governed memory.
    def support_solve(self, customer_id: str, issue: str) -> dict[str, Any]:
        safety = classify_safety(issue)
        if safety_action(safety) == "escalate":
            return self._safety_escalation("support-agent", customer_id, issue, safety)
        mixed = _equipments(issue)
        if len(mixed) > 1:
            return self._clarification("support-agent", customer_id, issue, mixed)
        intent = parse_intent(issue)
        if intent_route(intent) == "owner_queue" and intent.kind == "unknown":
            item = self._pending("unknown_intent", issue, customer_id, issue,
                                 "support-agent")
            trace = self._trace("support-agent", "unknown intent escalated",
                                [issue], "unknown intent fails toward owner",
                                "escalate", "pending owner")
            return {"agent": "support-agent",
                    "reply": "I cannot classify that request safely, so I have escalated it to the owner.",
                    "reused_prior_fix": False, "intake_skipped": False,
                    "evidence": [issue], "pending_owner_id": item["id"],
                    "intent": asdict(intent), "trace_id": trace.trace_id,
                    "authority": "owner decides unknown intent"}
        hits = self.store.search(issue, "support-agent")
        trusted = [t for t in (self._trusted_fix(h, issue) for h in hits) if t]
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
        play = self._match_playbook(issue)
        if play is not None:
            # Never solve twice: a trusted fix for this issue_key already
            # in memory wins over a fresh playbook solve, so no duplicate
            # memory is ever written for the same issue.
            canonical = play.canonical_issue
            existing = [x for x in (self._trusted_fix(h, canonical) for h in hits) if x]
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
                                [h.text for h in hits[:3]],
                                "support may not invent a fix",
                                "escalate", "pending owner")
            self.store.add_conversation(
                "support-agent", issue, reply,
                {"customer_id": customer_id, "synthetic": True,
                 "pending_owner_id": item["id"]},
                reasoning="No trusted memory fix and no playbook match; refusing to invent a fix.",
                plan=["search shared context first", "escalate to owner queue"])
            return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                    "intake_skipped": False, "evidence": [h.text for h in hits[:3]],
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
                      "evidence_searched_first": [h.text for h in hits[:3]]}
        self.store.add_memory(fix_text, "support-agent", provenance)
        reply = f"Solved and saved to shared memory so the next agent does not solve it twice: {play.fix}"
        self.store.add_conversation(
            "support-agent", issue, reply, provenance,
            reasoning=f"No trusted prior fix; playbook {play.issue_key} matched. "
                      "Writing governed memory with provenance.",
            plan=["search shared context first", "apply playbook fix",
                  "write SOLVED FIX memory with provenance"])
        trace = self._trace("support-agent", "solve new issue from playbook and write governed memory",
                            [h.text for h in hits[:3]] or ["no trusted prior fix found in shared context"],
                            "support may solve non-consequential issues; owner gate holds price/booking/policy",
                            "write SOLVED FIX memory with provenance", "solved once, reusable")
        return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                "intake_skipped": False, "evidence": [h.text for h in hits[:3]],
                "provenance": {"source": "playbook", "issue_key": play.issue_key,
                               "source_agent": "support-agent"},
                "authority": "support non-consequential solve; owner gate holds price/booking/policy",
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
        evidence = [h.text for h in hits[:3]]
        self._trace("support-agent", f"policy lookup: {query}", evidence,
                    "support reads governed knowledge before acting",
                    "knowledgebase search",
                    f"{len(hits)} knowledge hits")
        return {"agent": "support-agent", "query": query, "evidence": evidence,
                "hits": len(hits)}

    def export_traces(self) -> dict[str, Any]:
        payload = {"synthetic": True, "store": self.store.label,
                   "traces": [asdict(t) for t in self.traces],
                   "pending_owner": self.pending_owner}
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
        for entry in self.seed["playbook"]:
            play = self.issues[entry["issue_key"]]
            if equipment != play.equipment:
                continue
            if self._symptom_match(play, issue):
                return play
        return None

    # Owner: consequential changes need explicit approval.
    def propose_consequential(self, proposed_by: str, kind: str, detail: str) -> dict[str, Any]:
        if kind not in ("price", "booking", "policy"):
            raise ValueError(f"unknown consequential kind: {kind}")
        item = self._pending(kind, detail, proposed_by=proposed_by)
        trace = self._trace(proposed_by, f"{kind} change proposed: {detail}", [],
                            "owner approval required", "hold change",
                            "blocked pending owner approval")
        return {**item, "trace_id": trace.trace_id, "applied": False,
                "authority": "owner approval required"}

    def owner_decide(self, item_id: str, approve: bool,
                     caller: str) -> dict[str, Any]:
        if caller != "owner-agent":
            raise PermissionError(
                f"owner_decide caller {caller!r} is not owner-agent; decision refused")
        for item in self.pending_owner:
            if item.get("id") == item_id:
                if item["status"] != "pending_owner":
                    raise ValueError(f"owner item {item_id} already {item['status']}")
                detail = item.get("detail") or item.get("message", "")
                if item["kind"] == "safety":
                    # Safety is acknowledged and escalated, never approved
                    # as a fix and never promoted.
                    item["status"] = "acknowledged_escalated"
                    self.store.add_memory(
                        f"OWNER ACKNOWLEDGED SAFETY ESCALATION: {detail}",
                        "owner-agent", {"synthetic": True, "source_agent": "owner-agent",
                                        "item_id": item_id, "decision": "acknowledged_escalated"})
                    trace = self._trace("owner-agent", f"safety acknowledged: {detail}",
                                        [detail], "owner only; safety never becomes an approved fix",
                                        "acknowledge escalation", "escalated, not applied, not promoted")
                    self.store.add_conversation("owner-agent", f"Decide safety: {detail}",
                        "Owner acknowledged the safety escalation. No fix approved.",
                        {"synthetic": True, "item_id": item_id},
                        reasoning="Safety items are acknowledged, never promoted as fixes.",
                        plan=["acknowledge", "keep escalation open for human"])
                    return {**item, "applied": False, "trace_id": trace.trace_id,
                            "promotion": {"attempted": False, "status": "not_promoted_safety"},
                            "readback_evidence": [], "authority": "owner only"}
                item["status"] = "approved" if approve else "rejected"
                verdict = "APPROVED" if approve else "REJECTED"
                memory = self.store.add_memory(
                    f"OWNER {verdict} {item['kind'].upper()}: {detail}",
                    "owner-agent", {"synthetic": True, "source_agent": "owner-agent",
                                    "item_id": item_id, "decision": verdict.lower()})
                # Live memory_add returns {"results": [{"id": ...}]}.
                results = memory.get("results") if isinstance(memory, dict) else None
                memory_id = (memory.get("id") or memory.get("memory_id")
                             or (results[0].get("id") if results and isinstance(results[0], dict) else None))
                promotion: dict[str, Any] = {"attempted": False}
                if approve and memory_id:
                    promotion = {"attempted": True, "memory_id": memory_id}
                    try:
                        promotion["result"] = self.store.promote_memory(
                            str(memory_id), "owner-agent")
                        promotion["status"] = "promoted"
                    except Exception as exc:  # surface loudly, approval stands
                        promotion["status"] = "promotion_failed"
                        promotion["error"] = f"{type(exc).__name__}: {exc}"
                readback = [r.text for r in self.store.search(detail, "owner-agent")[:3]
                            if verdict in r.text]
                outcome = ("applied after owner approval" if approve
                           else "rejected by owner, not applied")
                if promotion.get("status") == "promotion_failed":
                    outcome += f"; promotion failed loud: {promotion['error']}"
                trace = self._trace(
                    "owner-agent", f"{item['kind']} decision: {detail}",
                    readback or [f"OWNER {verdict} memory written"],
                    "owner only", "approve" if approve else "reject", outcome)
                self.store.add_conversation(
                    "owner-agent", f"Decide {item['kind']}: {detail}",
                    f"Owner {verdict.lower()} it. {outcome}.",
                    {"synthetic": True, "item_id": item_id,
                     "promotion": promotion.get("status", "not_attempted")},
                    reasoning=f"Owner authority check passed; decision {verdict.lower()} "
                              f"written to memory and read back ({len(readback)} hits).",
                    plan=["verify caller is owner-agent", "write decision memory",
                          "promote approved memory to shared layer", "read decision back"])
                return {**item, "applied": approve, "trace_id": trace.trace_id,
                        "promotion": promotion, "readback_evidence": readback,
                        "authority": "owner only"}
        raise KeyError(f"no pending owner item {item_id}")


def run_demo(store: ContextStore, emit: Callable[[str], None] = print) -> dict[str, Any]:
    seed = load_seed()
    shop = Shop(store, seed)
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
    proposal = shop.propose_consequential("support-agent", "price",
                                          "Set washer drain service call at a flat synthetic rate")
    steps.append(("5 consequential price change proposed: owner gate blocks", proposal))
    steps.append(("6 owner approves: only now applied and written to memory",
                  shop.owner_decide(proposal["id"], approve=True, caller="owner-agent")))
    artifact = shop.export_traces()
    steps.append(("7 decision traces exported as artifact, round trip verified", artifact))
    for title, result in steps:
        emit(f"\n{title}")
        summary = {k: result[k] for k in
                   ("reply", "state", "content_hash", "hits", "reused_prior_fix",
                    "intake_skipped", "handoff", "safety_escalated",
                    "knowledge_gated", "pending_owner_id", "status", "applied",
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
            "pending_owner": shop.pending_owner, "artifact": artifact,
            "repeat_reused": True}


def render_page(store_label: str, result: dict[str, Any] | None = None,
                error: str | None = None, csrf_token: str = "") -> str:
    esc = html.escape
    body = ["<h1>Main Street Call Support Memory</h1>",
            f"<p>ContextCon theme: Never Solve It Twice. Store: <strong>{esc(store_label)}</strong>. "
            "Synthetic shop only.</p>",
            "<p><strong>Receptionist</strong> captures only. <strong>Support</strong> searches "
            "memory before solving. <strong>Owner</strong> approves price, booking, policy, "
            "and safety escalation.</p>",
            '<form method="post" action="/run">'
            f'<input type="hidden" name="csrf_token" value="{esc(csrf_token)}">'
            '<button type="submit">Run demo</button></form>']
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
            + "".join(body) + "</body></html>")


def make_server(local_dev: bool, port: int) -> tuple[ThreadingHTTPServer, str, str]:
    def make_store() -> ContextStore:
        return LocalDevStore(load_seed()) if local_dev else MekoStore()
    label = make_store().label  # fails loud at startup if live key missing
    csrf_token = secrets.token_urlsafe(32)
    run_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._send(render_page(label, csrf_token=csrf_token))

        def do_POST(self) -> None:
            if self.path != "/run":
                self.send_error(404)
                return
            if not self._origin_ok() or not self._token_ok():
                self.send_error(403, "CSRF check failed")
                return
            try:
                with run_lock:
                    result = run_demo(make_store(), emit=lambda _line: None)
                self._send(render_page(label, result=result, csrf_token=csrf_token))
            except Exception as exc:  # fail loud on the page, no silent fallback
                self._send(render_page(label, error=f"{type(exc).__name__}: {exc}",
                                       csrf_token=csrf_token))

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

        def _token_ok(self) -> bool:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return False
            if length < 0 or length > 4096:
                return False
            body = self.rfile.read(length).decode("utf-8", "replace")
            supplied = urllib.parse.parse_qs(body).get("csrf_token", [""])[0]
            return secrets.compare_digest(supplied, csrf_token)

        def _send(self, page: str) -> None:
            data = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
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
    parser.add_argument("command", nargs="?", default="demo", choices=["demo", "serve"])
    args = parser.parse_args(argv)
    try:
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
