"""Bounded optional Exa research lane for Main Street Call Support Memory.

Research is advisory evidence only. It never overrides safety, policy, or
owner approval, never auto-sends, and unknown stays unknown. Stdlib only.
The API key comes from EXA_API_KEY or a gitignored .env beside this file;
the value is never printed, logged, or returned.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

EXA_SEARCH_URL = "https://api.exa.ai/search"
HARD_MAX_RESULTS = 5
HARD_MAX_CALLS_PER_RUN = 3
HARD_MAX_TIMEOUT_SECONDS = 30.0
MAX_QUERY_CHARS = 240

Transport = Callable[[str, dict[str, str], bytes, float],
                     tuple[int, dict[str, str], bytes]]


class ResearchError(RuntimeError):
    """Fail-closed research error. No fallback claim is made."""


@dataclass(frozen=True)
class Citation:
    title: str
    url: str
    published_date: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"title": self.title, "url": self.url,
                "published_date": self.published_date}


@dataclass(frozen=True)
class ResearchReceipt:
    status: str  # ok | disabled
    query_sent: str | None
    citations: tuple[Citation, ...]
    cost_dollars: float | None
    calls_used: int
    authority: str = "advisory_only"
    requires_owner_for_action: bool = True
    overrides_policy_safety_owner: bool = False
    auto_send: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "query_sent": self.query_sent,
            "citations": [c.as_dict() for c in self.citations],
            "result_count": len(self.citations),
            "cost_dollars": self.cost_dollars,
            "calls_used": self.calls_used,
            "authority": self.authority,
            "requires_owner_for_action": self.requires_owner_for_action,
            "overrides_policy_safety_owner": self.overrides_policy_safety_owner,
            "auto_send": self.auto_send,
            "unknown_stays_unknown": True,
        }


_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE = re.compile(r"(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b")
_LONG_DIGITS = re.compile(r"\b\d{6,}\b")
_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# Words that mark a query as carrying private/customer context. Refuse,
# do not try to launder it into a general question.
_PRIVATE_MARKERS = (
    "customer", "client", "address", "account number",
    "order number", "invoice number", "serial number", "my name is",
    "social security", "ssn", "date of birth", "credit card",
)
# General support scope only: appliance / shop-support vocabulary.
_SUPPORT_TERMS = frozenset({
    "washer", "washing", "dryer", "refrigerator", "fridge", "dishwasher",
    "oven", "stove", "range", "furnace", "heater", "air", "conditioner",
    "appliance", "repair", "maintenance", "drain", "pump", "filter",
    "motor", "belt", "hose", "thermostat", "compressor", "igniter",
    "error", "code", "manual", "troubleshoot", "troubleshooting",
    "support", "service", "shop", "callback", "booking", "warranty",
    "recall", "safety", "vent", "leak", "noise", "humming", "heat",
    "cooling", "freezer", "laundry", "kitchen",
})


def minimize_query(raw: str) -> str:
    """Strip identifiers and refuse private or out-of-scope queries.

    Explicit general support questions only. Emails, phone numbers, URLs,
    and long digit runs are removed before anything leaves the machine.
    Private-context markers and queries with no support vocabulary are
    refused outright; unknown stays unknown.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ResearchError("research query must be a non-empty explicit string")
    lowered = raw.lower()
    for marker in _PRIVATE_MARKERS:
        if marker in lowered:
            raise ResearchError(
                f"research query refused: private-context marker {marker!r}; "
                "general synthetic support questions only")
    # Digit sequences grouped by spaces, dashes, slashes, dots, or a
    # mix (card/account shapes): 13+ digits is a private identifier,
    # refuse outright; shorter grouped sequences are stripped like
    # phone/long-digit runs.
    grouped = r"\b\d+(?:[ /.\-]\d+)+\b"
    for match in re.finditer(grouped, raw):
        digits = sum(ch.isdigit() for ch in match.group(0))
        if digits >= 13:
            raise ResearchError(
                "research query refused: long grouped digit sequence "
                "looks like a private identifier; general synthetic "
                "support questions only")
    cleaned = _EMAIL.sub(" ", raw)
    cleaned = _URL.sub(" ", cleaned)
    cleaned = _PHONE.sub(" ", cleaned)
    cleaned = re.sub(grouped,
                     lambda m: " " if sum(c.isdigit() for c in m.group(0)) >= 7
                     else m.group(0), cleaned)
    cleaned = _LONG_DIGITS.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;")
    if len(cleaned) < 8:
        raise ResearchError("research query refused: too little general content "
                            "left after identifier stripping")
    if len(cleaned) > MAX_QUERY_CHARS:
        raise ResearchError(
            f"research query refused: {len(cleaned)} chars exceeds "
            f"{MAX_QUERY_CHARS} cap; ask a narrower general question")
    terms = set(re.findall(r"[a-z]+", cleaned.lower()))
    if not terms & _SUPPORT_TERMS:
        raise ResearchError(
            "research query refused: no general appliance/support vocabulary; "
            "this lane does not research arbitrary or private topics")
    return cleaned


def _env_config(env: dict[str, str], name: str, default: float,
                hard_max: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ResearchError(f"{name} must be numeric, got {raw!r}") from exc
    if value <= 0:
        raise ResearchError(f"{name} must be positive, got {value}")
    return min(value, hard_max)


def load_exa_env(app_dir: Path | None = None,
                 environ: dict[str, str] | None = None) -> dict[str, str]:
    """Environment wins; gitignored .env fills EXA_* gaps only."""
    env = dict(os.environ if environ is None else environ)
    path = (app_dir or Path(__file__).resolve().parent) / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            name = name.strip()
            if name.startswith("EXA_") and name not in env:
                env[name] = value.strip().strip("'\"")
    return env


def _urllib_transport(url: str, headers: dict[str, str], body: bytes,
                      timeout: float) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items() if exc.headers else []), exc.read()


class ExaResearch:
    """One bounded research lane. Caps are per instance (per run)."""

    def __init__(self, api_key: str | None = None,
                 env: dict[str, str] | None = None,
                 transport: Transport | None = None,
                 app_dir: Path | None = None) -> None:
        # Explicit env is authoritative (tests, callers); only the default
        # path fills gaps from the gitignored .env.
        config = dict(env) if env is not None else load_exa_env(app_dir=app_dir)
        self.api_key = api_key if api_key is not None else config.get("EXA_API_KEY", "")
        self.max_results = int(_env_config(
            config, "EXA_MAX_RESULTS", 3, HARD_MAX_RESULTS))
        self.max_calls = int(_env_config(
            config, "EXA_MAX_CALLS_PER_RUN", 1, HARD_MAX_CALLS_PER_RUN))
        self.timeout = _env_config(
            config, "EXA_TIMEOUT_SECONDS", 10.0, HARD_MAX_TIMEOUT_SECONDS)
        self.transport = transport or _urllib_transport
        self.calls_used = 0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())

    def search(self, raw_query: str,
               max_results: int | None = None) -> ResearchReceipt:
        query = minimize_query(raw_query)
        if not self.enabled:
            return ResearchReceipt(status="disabled", query_sent=None,
                                   citations=(), cost_dollars=None,
                                   calls_used=self.calls_used)
        if self.calls_used >= self.max_calls:
            raise ResearchError(
                f"research call cap reached ({self.max_calls} per run); "
                "refusing further spend this run")
        limit = self.max_results if max_results is None else max_results
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise ResearchError("max_results must be a positive integer")
        limit = min(limit, self.max_results, HARD_MAX_RESULTS)
        payload = {"query": query, "type": "lite", "numResults": limit}
        headers = {"x-api-key": self.api_key,
                   "Content-Type": "application/json",
                   "User-Agent": "main-street-support-memory/0.1"}
        self.calls_used += 1
        try:
            status, _resp_headers, raw = self.transport(
                EXA_SEARCH_URL, headers, json.dumps(payload).encode(),
                self.timeout)
        except Exception as exc:  # timeout, DNS, TLS: fail closed
            raise ResearchError(
                f"Exa research failed closed ({type(exc).__name__}); "
                "no result claimed") from exc
        if status >= 400:
            raise ResearchError(
                f"Exa research HTTP {status}; fail closed, no result claimed")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResearchError("Exa research malformed response; fail closed") from exc
        citations = self._parse_citations(body, limit)
        return ResearchReceipt(status="ok", query_sent=query,
                               citations=citations,
                               cost_dollars=self._parse_cost(body),
                               calls_used=self.calls_used)

    @staticmethod
    def _parse_citations(body: Any, limit: int) -> tuple[Citation, ...]:
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            raise ResearchError("Exa research contract violation: results list missing")
        citations: list[Citation] = []
        for item in body["results"][:limit]:
            if not isinstance(item, dict):
                raise ResearchError("Exa research contract violation: result not an object")
            title, url = item.get("title"), item.get("url")
            if not isinstance(title, str) or not title.strip():
                raise ResearchError("Exa research contract violation: title missing")
            if not isinstance(url, str) or urllib.parse.urlparse(url).scheme not in ("http", "https"):
                raise ResearchError("Exa research contract violation: url missing or not http(s)")
            date = item.get("publishedDate")
            if date is not None and not isinstance(date, str):
                raise ResearchError("Exa research contract violation: publishedDate not a string")
            citations.append(Citation(title=title.strip(), url=url,
                                      published_date=date))
        return tuple(citations)

    @staticmethod
    def _parse_cost(body: dict[str, Any]) -> float | None:
        cost = body.get("costDollars")
        if cost is None:
            return None
        if not isinstance(cost, dict):
            raise ResearchError("Exa research contract violation: costDollars not an object")
        total = cost.get("total")
        if total is None:
            return None
        if not isinstance(total, (int, float)) or isinstance(total, bool) or total < 0:
            raise ResearchError("Exa research contract violation: costDollars.total invalid")
        return float(total)
