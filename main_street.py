"""Main Street support memory: ContextCon first slice.

Deterministic agent shell over a governed ContextStore. Live mode uses Meko
MCP over HTTP and fails loud. Local dev mode is explicit and labeled NOT MEKO.
No LLM is wired in this slice; agent decisions are mechanical rules so the
memory, provenance, trace, and owner gate can be proven without model cost.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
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


class ContextStore(Protocol):
    label: str

    def search(self, query: str, agent_id: str) -> list[Record]: ...
    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]: ...
    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any]) -> dict[str, Any]: ...
    def upload_knowledge(self, filename: str, content: bytes, agent_id: str) -> dict[str, Any]: ...
    def search_knowledge(self, query: str, agent_id: str) -> list[Record]: ...
    def put_artifact(self, filename: str, content: bytes, content_type: str,
                     agent_id: str) -> dict[str, Any]: ...
    def get_artifact(self, content_hash: str, agent_id: str) -> bytes: ...


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


class LocalDevStore:
    """Offline test store. Explicit opt-in only. This is NOT MEKO."""

    label = "LOCAL DEV STORE (NOT MEKO)"

    def __init__(self, seed: dict[str, Any]):
        self.records: list[Record] = []
        for policy in seed["shop"]["policies"]:
            self.records.append(Record(f"POLICY: {policy}", "synthetic-seed-policy"))
        for fix in seed["prior_fixes"]:
            self.records.append(Record(
                f"PRIOR FIX [{fix['issue_key']}]: {fix['issue']} -> {fix['fix']}",
                fix["source_agent"], metadata={"provenance": fix["provenance"]}))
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
        self.records.append(Record(text, agent_id, metadata={"provenance": provenance}))
        return {"stored": True, "store": self.label}

    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any]) -> dict[str, Any]:
        self.conversations.append({"agent_id": agent_id, "input": user_text,
                                   "output": agent_text, "provenance": provenance})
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
        path = out_dir / f"local-not-meko-{digest[:12]}-{filename}"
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
    """Meko MCP streamable-HTTP client.

    Official docs verified Dec 21, 2026 (docs.mekodata.ai/reference/mcp-server
    and /use-meko/api-keys): endpoint https://mcp.mekodata.ai/mcp, auth header
    'Authorization: Bearer <key>', User-Agent required, datapack_id (or name)
    passed on tool calls. Tools used: context_search (query, agent_id,
    datapack_id, limit), memory_add (text, agent_id, metadata, datapack_id),
    conversation_create (agent_id, session_id, datapack_id, title),
    conversation_add_message (conversation_id, input, output, agent_id,
    metadata, seed, datapack_id).
    """

    label = "MEKO (live MCP)"

    def __init__(self, api_key: str | None = None, datapack: str | None = None,
                 url: str | None = None, transport: Transport | None = None,
                 upload_transport: Transport | None = None,
                 sleep: Callable[[float], None] | None = None):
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
                "MEKO_API_KEY is missing. Live mode requires Daniel to place a Meko API key "
                "in the environment. Refusing silent fallback to local memory. "
                "Use --local-dev only for offline tests (labeled NOT MEKO).")
        # Empty datapack means Meko account default datapack (verified live
        # Dec 21, 2026: conversation_create without datapack_id succeeds).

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

    def _args(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.datapack:
            arguments["datapack_id"] = self.datapack
        return arguments

    def _ensure_conversation(self, agent_id: str) -> str:
        # Meko conversations belong to the creating agent (verified live:
        # agent_id_mismatch otherwise), so keep one conversation per agent.
        if agent_id not in self._conversation_ids:
            created = self._call_tool("conversation_create", self._args({
                "agent_id": agent_id,
                "session_id": f"main-street-{uuid.uuid4().hex[:12]}",
                "title": "Main Street support memory demo (synthetic)"}))
            payload = self._tool_payload(created, "conversation_create")
            cid = payload.get("conversation_id") or payload.get("id") if isinstance(payload, dict) else None
            if not cid:
                raise ContextStoreError(f"Malformed Meko conversation_create result: no conversation_id in {str(payload)[:500]}")
            self._conversation_ids[agent_id] = str(cid)
        return self._conversation_ids[agent_id]

    def list_datapacks(self, agent_id: str = "support-agent") -> Any:
        result = self._call_tool("datapack_list", {
            "conversation_id": self._ensure_conversation(agent_id)})
        return self._tool_payload(result, "datapack_list")

    def search(self, query: str, agent_id: str) -> list[Record]:
        result = self._call_tool("context_search", self._args({
            "query": query, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "limit": 10}))
        payload = self._tool_payload(result, "context_search")
        records: list[Record] = []
        if isinstance(payload, dict):
            # Live Meko shape (verified Dec 21, 2026): buckets nest under
            # payload["results"]; older/docs shape puts them at top level.
            buckets = payload.get("results") if isinstance(payload.get("results"), dict) else payload
            for bucket in ("memory", "knowledge_base", "conversation"):
                items = buckets.get(bucket)
                if isinstance(items, dict):
                    items = items.get("results") or items.get("items") or []
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            text = item.get("text") or item.get("content") or item.get("memory") or ""
                            if text:
                                records.append(Record(str(text), bucket,
                                                      float(item.get("score") or 0), item))
                        elif isinstance(item, str) and item:
                            records.append(Record(item, bucket))
            if not records and payload.get("text"):
                records.append(Record(str(payload["text"]), "context_search"))
        if payload is None:
            raise ContextStoreError("Malformed Meko context_search result: null payload")
        return records

    def add_memory(self, text: str, agent_id: str, provenance: dict[str, Any]) -> dict[str, Any]:
        result = self._call_tool("memory_add", self._args({
            "text": text, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id),
            "metadata": json.dumps(provenance)}))
        payload = self._tool_payload(result, "memory_add")
        return payload if isinstance(payload, dict) else {"result": payload}

    def add_conversation(self, agent_id: str, user_text: str, agent_text: str,
                         provenance: dict[str, Any]) -> dict[str, Any]:
        result = self._call_tool("conversation_add_message", self._args({
            "conversation_id": self._ensure_conversation(agent_id),
            "input": user_text, "output": agent_text, "agent_id": agent_id,
            "metadata": json.dumps(provenance),
            "seed": uuid.uuid4().hex}))
        payload = self._tool_payload(result, "conversation_add_message")
        return payload if isinstance(payload, dict) else {"result": payload}


    def upload_knowledge(self, filename: str, content: bytes, agent_id: str,
                         poll_attempts: int = 20, poll_seconds: float = 2.0) -> dict[str, Any]:
        """knowledgebase_upload_document presigned flow (official docs Dec 21, 2026)."""
        digest = hashlib.sha256(content).hexdigest()
        result = self._call_tool("knowledgebase_upload_document", self._args({
            "filename": filename, "size": len(content), "content_hash": digest,
            "content_head_base64": base64.b64encode(content[:3072]).decode(),
            "conversation_id": self._ensure_conversation(agent_id)}))
        payload = self._tool_payload(result, "knowledgebase_upload_document")
        if not isinstance(payload, dict):
            raise ContextStoreError(f"Malformed knowledge upload result: {str(payload)[:500]}")
        if payload.get("already_uploaded"):
            return {**payload, "content_hash": digest, "state": "completed"}
        url = payload.get("upload_url") or payload.get("presigned_url") or payload.get("url")
        if not url:
            raise ContextStoreError(f"Knowledge upload returned no presigned URL: {str(payload)[:500]}")
        # Live shape Dec 21, 2026: S3 presigned POST. Payload carries
        # form `fields` that must be sent as multipart/form-data with the
        # file part last; a raw body POST fails 412 PreconditionFailed.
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
            raise ContextStoreError(f"Knowledge upload returned no document key to poll: {str(payload)[:500]}")
        for _ in range(poll_attempts):
            st = self._tool_payload(self._call_tool("knowledgebase_document_status", self._args({
                "document_key": key,
                "conversation_id": self._ensure_conversation(agent_id)})),
                "knowledgebase_document_status")
            state = st.get("state") if isinstance(st, dict) else None
            if state == "completed":
                return {**payload, "content_hash": digest, "state": state}
            if state in ("failed", "abandoned", "oversized"):
                raise ContextStoreError(f"Knowledge indexing {state}: {st}")
            if state not in ("awaiting_upload", "indexing"):
                raise ContextStoreError(f"Unknown knowledge document state: {st}")
            self.sleep(poll_seconds)
        raise ContextStoreError(f"Knowledge indexing did not complete after {poll_attempts} polls")

    def _resolve_datapack_id(self, agent_id: str) -> str:
        # knowledgebase_search requires explicit datapack_id live, even
        # though other tools accept the account default when omitted.
        if self.datapack:
            return self.datapack
        packs = self.list_datapacks(agent_id)
        if isinstance(packs, list) and packs and isinstance(packs[0], dict):
            pid = packs[0].get("datapack_id") or packs[0].get("id")
            if pid:
                self.datapack = str(pid)
                return self.datapack
        raise ContextStoreError(f"Could not resolve default datapack id from datapack_list: {str(packs)[:500]}")

    def search_knowledge(self, query: str, agent_id: str) -> list[Record]:
        payload = self._tool_payload(self._call_tool("knowledgebase_search", {
            "query": query, "agent_id": agent_id,
            "datapack_id": self._resolve_datapack_id(agent_id),
            "conversation_id": self._ensure_conversation(agent_id), "limit": 10}),
            "knowledgebase_search")
        items: Any = []
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = payload.get("results") or payload.get("items") or []
            if isinstance(items, dict):
                items = items.get("knowledge_base") or []
        if not isinstance(items, list):
            raise ContextStoreError(f"Malformed knowledgebase_search result: {str(payload)[:500]}")
        records = []
        for item in items:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content") or item.get("chunk_text") or item.get("chunk") or ""
                if text:
                    records.append(Record(str(text), "knowledge_base",
                                          float(item.get("score") or 0), item))
            elif isinstance(item, str) and item:
                records.append(Record(item, "knowledge_base"))
        return records

    def put_artifact(self, filename: str, content: bytes, content_type: str,
                     agent_id: str) -> dict[str, Any]:
        payload = self._tool_payload(self._call_tool("artifact_put", self._args({
            "filename": filename, "content_base64": base64.b64encode(content).decode(),
            "content_type": content_type, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id)})), "artifact_put")
        if not isinstance(payload, dict):
            raise ContextStoreError(f"Malformed artifact_put result: {str(payload)[:500]}")
        digest = payload.get("content_hash") or payload.get("hash") or hashlib.sha256(content).hexdigest()
        if digest != hashlib.sha256(content).hexdigest():
            raise ContextStoreError("artifact_put returned a hash that does not match the content")
        return {**payload, "content_hash": digest}

    def get_artifact(self, content_hash: str, agent_id: str) -> bytes:
        payload = self._tool_payload(self._call_tool("artifact_get", self._args({
            "content_hash": content_hash, "agent_id": agent_id,
            "conversation_id": self._ensure_conversation(agent_id)})), "artifact_get")
        encoded = payload.get("content_base64") if isinstance(payload, dict) else None
        if not encoded:
            raise ContextStoreError(f"artifact_get returned no inline content_base64: {str(payload)[:500]}")
        try:
            data = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise ContextStoreError(f"artifact_get content is not valid base64: {exc}") from exc
        if hashlib.sha256(data).hexdigest() != content_hash:
            raise ContextStoreError("artifact_get round trip hash mismatch")
        return data


def load_seed() -> dict[str, Any]:
    return json.loads((APP_DIR / "seed.json").read_text())


class Shop:
    """Three agents over one governed context store."""

    def __init__(self, store: ContextStore, seed: dict[str, Any] | None = None):
        self.store = store
        self.seed = seed or load_seed()
        self.traces: list[Trace] = []
        self.pending_owner: list[dict[str, Any]] = []

    def _trace(self, proposed_by: str, proposal: str, evidence: list[str],
               authority: str, action: str, outcome: str) -> Trace:
        trace = Trace(uuid.uuid4().hex[:10], proposed_by, proposal, evidence,
                      authority, action, outcome)
        self.traces.append(trace)
        return trace

    # --- Receptionist: capture only. Never invents price or booking. ---
    def receptionist_intake(self, customer_id: str, message: str) -> dict[str, Any]:
        lowered = message.lower()
        asks_price = any(w in lowered for w in ("price", "cost", "how much", "quote", "$"))
        asks_booking = any(w in lowered for w in ("book", "appointment", "schedule", "tomorrow", "today"))
        evidence = [r.text for r in self.store.search(message, "receptionist-agent")[:3]]
        if asks_price or asks_booking:
            reply = ("I cannot quote a price or confirm a booking. I have captured your "
                     "request and the owner will approve any price or appointment before "
                     "we commit to it.")
            proposal = "price/booking request captured for owner approval"
            self.pending_owner.append({"kind": "price_or_booking", "customer_id": customer_id,
                                       "message": message, "status": "pending_owner"})
            outcome = "blocked pending owner approval; no price or booking invented"
        else:
            reply = "Thanks, I have captured the issue exactly as you described it for support."
            proposal = "support intake captured"
            outcome = "intake recorded in shared context"
        self.store.add_conversation("receptionist-agent", message, reply,
                                    {"customer_id": customer_id, "synthetic": True})
        trace = self._trace("receptionist-agent", proposal, evidence,
                            "receptionist may capture only; owner approves price/booking/policy",
                            "record intake", outcome)
        return {"agent": "receptionist-agent", "reply": reply, "evidence": evidence,
                "trace_id": trace.trace_id, "outcome": outcome}

    # --- Support: search before solving, write governed memory. ---
    def support_solve(self, customer_id: str, issue: str) -> dict[str, Any]:
        hits = self.store.search(issue, "support-agent")
        prior = [h for h in hits if "PRIOR FIX" in h.text or "SOLVED FIX" in h.text]
        # A prior fix counts only if it matches this issue, not just any fix.
        issue_terms = _terms(issue)
        relevant = [h for h in prior if len(issue_terms & _terms(h.text)) >= 3]
        if relevant:
            best = relevant[0]
            reply = f"We have seen this before, so no need to restart intake. Known fix: {best.text}"
            trace = self._trace("support-agent", "reuse prior fix from shared context",
                                [h.text for h in hits[:3]],
                                "support may reuse governed memory",
                                "apply known fix", "repeat issue solved from memory")
            self.store.add_conversation("support-agent", issue, reply,
                                        {"customer_id": customer_id, "synthetic": True,
                                         "reused_memory": best.text})
            return {"agent": "support-agent", "reply": reply, "reused_prior_fix": True,
                    "intake_skipped": True, "evidence": [h.text for h in hits[:3]],
                    "trace_id": trace.trace_id}
        play = self._match_playbook(issue)
        if play is None:
            reply = "No known fix in shared context and no playbook match. Escalating to the owner with the full trace."
            trace = self._trace("support-agent", "escalate unknown issue",
                                [h.text for h in hits[:3]],
                                "support may not invent a fix",
                                "escalate", "pending owner")
            self.pending_owner.append({"kind": "unknown_issue", "customer_id": customer_id,
                                       "message": issue, "status": "pending_owner"})
            return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                    "intake_skipped": False, "evidence": [h.text for h in hits[:3]],
                    "trace_id": trace.trace_id}
        fix_text = (f"SOLVED FIX [{play['issue_key']}]: {issue} -> {play['fix']} "
                    f"Safety: {play['safety']}")
        provenance = {"synthetic": True, "source_agent": "support-agent",
                      "customer_id": customer_id, "issue_key": play["issue_key"],
                      "evidence_searched_first": [h.text for h in hits[:3]]}
        self.store.add_memory(fix_text, "support-agent", provenance)
        reply = f"Solved and saved to shared memory so the next agent does not solve it twice: {play['fix']}"
        self.store.add_conversation("support-agent", issue, reply, provenance)
        trace = self._trace("support-agent", "solve new issue from playbook and write governed memory",
                            [h.text for h in hits[:3]] or ["no prior fix found in shared context"],
                            "support may solve non-consequential issues; owner gate holds price/booking/policy",
                            "write SOLVED FIX memory with provenance", "solved once, reusable")
        return {"agent": "support-agent", "reply": reply, "reused_prior_fix": False,
                "intake_skipped": False, "evidence": [h.text for h in hits[:3]],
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

    def _match_playbook(self, issue: str) -> dict[str, Any] | None:
        lowered = issue.lower()
        for play in self.seed["playbook"]:
            if sum(1 for term in play["match_terms"] if term in lowered) >= 2:
                return play
        return None

    # --- Owner: consequential changes need explicit approval. ---
    def propose_consequential(self, proposed_by: str, kind: str, detail: str) -> dict[str, Any]:
        if kind not in ("price", "booking", "policy"):
            raise ValueError(f"unknown consequential kind: {kind}")
        item = {"kind": kind, "detail": detail, "proposed_by": proposed_by,
                "status": "pending_owner", "id": uuid.uuid4().hex[:10]}
        self.pending_owner.append(item)
        trace = self._trace(proposed_by, f"{kind} change proposed: {detail}", [],
                            "owner approval required", "hold change",
                            "blocked pending owner approval")
        return {**item, "trace_id": trace.trace_id, "applied": False}

    def owner_decide(self, item_id: str, approve: bool) -> dict[str, Any]:
        for item in self.pending_owner:
            if item.get("id") == item_id:
                item["status"] = "approved" if approve else "rejected"
                outcome = "applied after owner approval" if approve else "rejected by owner, not applied"
                if approve:
                    self.store.add_memory(
                        f"OWNER APPROVED {item['kind'].upper()}: {item['detail']}",
                        "owner-agent", {"synthetic": True, "item_id": item_id})
                trace = self._trace("owner-agent", f"{item['kind']} decision: {item['detail']}",
                                    [], "owner", "approve" if approve else "reject", outcome)
                return {**item, "applied": approve, "trace_id": trace.trace_id}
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
    steps.append(("2 support searches first, solves once, writes memory",
                  shop.support_solve("synthetic-customer-a", issue)))
    steps.append(("3 same issue, Synthetic Customer B: reuse, no intake restart",
                  shop.support_solve("synthetic-customer-b", issue)))
    steps.append(("4 receptionist price question: no invented price",
                  shop.receptionist_intake("synthetic-customer-b",
                                           "How much will it cost and can you book me tomorrow?")))
    proposal = shop.propose_consequential("support-agent", "price",
                                          "Set washer drain service call at a flat synthetic rate")
    steps.append(("5 consequential price change proposed: owner gate blocks", proposal))
    steps.append(("6 owner approves: only now applied and written to memory",
                  shop.owner_decide(proposal["id"], approve=True)))
    artifact = shop.export_traces()
    steps.append(("7 decision traces exported as artifact, round trip verified", artifact))
    for title, result in steps:
        emit(f"\n{title}")
        emit(json.dumps(result, indent=2))
    emit("\nDecision traces:")
    for trace in shop.traces:
        emit(json.dumps(asdict(trace), indent=2))
    repeat = next(r for title, r in steps if title.startswith("3 "))
    assert repeat["reused_prior_fix"] and repeat["intake_skipped"], "repeat issue did not reuse memory"
    emit("\nDEMO RESULT: repeat issue reused prior fix without restarting intake.")
    return {"store": store.label,
            "steps": [{"title": t, "result": r} for t, r in steps],
            "traces": [asdict(t) for t in shop.traces],
            "pending_owner": shop.pending_owner, "artifact": artifact,
            "repeat_reused": True}

def render_page(store_label: str, result: dict[str, Any] | None = None,
                error: str | None = None) -> str:
    esc = html.escape
    body = [f"<h1>Main Street Support Memory</h1>",
            f"<p>ContextCon theme: Never Solve It Twice. Store: <strong>{esc(store_label)}</strong>. "
            "Synthetic shop only.</p>",
            "<section><h2>Three agents, one governed context</h2><ul>"
            "<li><strong>Receptionist</strong> captures intake. Cannot quote price or confirm booking.</li>"
            "<li><strong>Support</strong> searches shared context before solving. Reuses prior fixes.</li>"
            "<li><strong>Owner</strong> approves price, booking, and policy changes.</li></ul></section>",
            '<form method="post" action="/run"><button type="submit">Run demo</button></form>']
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
            body.append(f"<section><h3>{esc(step['title'])}</h3><p>{esc(str(summary))}</p>"
                        + (f"<p>Evidence:</p><ul>{evidence}</ul>" if evidence else "")
                        + f"<details><summary>Structured detail</summary><pre>{esc(json.dumps(r, indent=2))}</pre></details></section>")
        body.append("<section><h2>Decision traces</h2>")
        for t in result["traces"]:
            body.append(f"<p><strong>{esc(t['proposed_by'])}</strong>: {esc(t['proposal'])} "
                        f"Authority: {esc(t['authority'])}. Action: {esc(t['action'])}. "
                        f"Outcome: {esc(t['outcome'])}.</p>")
        body.append("</section>")
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<title>Main Street Support Memory</title></head><body>"
            + "".join(body) + "</body></html>")


def serve(local_dev: bool, port: int) -> int:
    def make_store() -> ContextStore:
        return LocalDevStore(load_seed()) if local_dev else MekoStore()
    label = make_store().label  # fails loud at startup if live key missing

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._send(render_page(label))

        def do_POST(self) -> None:
            if self.path != "/run":
                self.send_error(404)
                return
            try:
                result = run_demo(make_store(), emit=lambda _line: None)
                self._send(render_page(label, result=result))
            except Exception as exc:  # fail loud on the page, no silent fallback
                self._send(render_page(label, error=f"{type(exc).__name__}: {exc}"))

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
    print(f"Serving on http://127.0.0.1:{port} store={label}")
    server.serve_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Main Street support memory (ContextCon slice)")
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
