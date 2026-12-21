import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main_street import (ContextStoreError, LocalDevStore, MekoStore, Shop,
                         load_seed, run_demo)

ISSUE = "My front-load washer is humming at the drain and there is standing water."


class RepeatIssueTest(unittest.TestCase):
    def test_second_agent_reuses_prior_fix_without_intake(self):
        shop = Shop(LocalDevStore(load_seed()))
        first = shop.support_solve("synthetic-customer-a", ISSUE)
        self.assertFalse(first["reused_prior_fix"])
        second = shop.support_solve("synthetic-customer-b", ISSUE)
        self.assertTrue(second["reused_prior_fix"])
        self.assertTrue(second["intake_skipped"])
        self.assertIn("drain pump filter", second["reply"])

    def test_demo_runs_in_local_dev(self):
        result = run_demo(LocalDevStore(load_seed()))
        repeat = next(s["result"] for s in result["steps"] if s["title"].startswith("3 "))
        self.assertTrue(repeat["reused_prior_fix"])
        self.assertGreaterEqual(len(result["traces"]), 5)


class OwnerGateTest(unittest.TestCase):
    def test_consequential_change_blocked_until_owner_approves(self):
        shop = Shop(LocalDevStore(load_seed()))
        proposal = shop.propose_consequential("support-agent", "price", "flat synthetic rate")
        self.assertFalse(proposal["applied"])
        self.assertEqual(proposal["status"], "pending_owner")
        decided = shop.owner_decide(proposal["id"], approve=True)
        self.assertTrue(decided["applied"])

    def test_owner_rejection_does_not_apply(self):
        shop = Shop(LocalDevStore(load_seed()))
        proposal = shop.propose_consequential("support-agent", "booking", "book synthetic slot")
        decided = shop.owner_decide(proposal["id"], approve=False)
        self.assertFalse(decided["applied"])
        self.assertEqual(decided["status"], "rejected")


class ReceptionistTest(unittest.TestCase):
    def test_no_invented_price_or_booking(self):
        shop = Shop(LocalDevStore(load_seed()))
        result = shop.receptionist_intake(
            "synthetic-customer-a", "How much will it cost and can you book me tomorrow?")
        self.assertIn("cannot quote a price or confirm a booking", result["reply"])
        self.assertNotIn("$", result["reply"])
        self.assertEqual(shop.pending_owner[0]["status"], "pending_owner")


class MekoFailLoudTest(unittest.TestCase):
    def test_missing_key_fails_loud(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ContextStoreError) as ctx:
                MekoStore()
        self.assertIn("MEKO_API_KEY is missing", str(ctx.exception))
        self.assertIn("Refusing silent fallback", str(ctx.exception))

    def test_missing_datapack_uses_account_default(self):
        # Verified live Dec 21, 2026: omitting datapack_id targets the
        # account default datapack. Empty datapack must omit the argument.
        with patch.dict(os.environ, {"MEKO_API_KEY": "test-key"}, clear=True):
            store = MekoStore()
        self.assertEqual(store._args({"query": "x"}), {"query": "x"})

    def test_malformed_meko_response_fails_loud(self):
        def bad_transport(url, headers, body):
            return 200, {}, b"this is not json"
        store = MekoStore(api_key="test-key", datapack="synthetic-datapack",
                          transport=bad_transport)
        with self.assertRaises(ContextStoreError) as ctx:
            store.search("washer drain", "support-agent")
        self.assertIn("Malformed Meko", str(ctx.exception))

    def test_meko_error_response_fails_loud(self):
        def error_transport(url, headers, body):
            payload = json.loads(body)
            if payload["method"] == "initialize":
                return 200, {}, json.dumps(
                    {"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode()
            if payload["method"].startswith("notifications/"):
                return 202, {}, b""
            return 200, {}, json.dumps(
                {"jsonrpc": "2.0", "id": payload["id"],
                 "error": {"code": -32000, "message": "free_tier_limit_reached"}}).encode()
        store = MekoStore(api_key="test-key", datapack="synthetic-datapack",
                          transport=error_transport)
        with self.assertRaises(ContextStoreError) as ctx:
            store.search("washer drain", "support-agent")
        self.assertIn("free_tier_limit_reached", str(ctx.exception))

    def test_meko_tool_call_shape(self):
        calls = []

        def ok_transport(url, headers, body):
            payload = json.loads(body)
            calls.append((headers, payload))
            if payload["method"].startswith("notifications/"):
                return 202, {}, b""
            if payload["method"] == "tools/call" and payload["params"]["name"] == "conversation_create":
                result = {"content": [{"type": "text", "text": json.dumps(
                    {"conversation_id": "synthetic-conversation"})}]}
            elif payload["method"] == "tools/call":
                result = {"content": [{"type": "text", "text": json.dumps(
                    {"results": {"memory": [{"memory": "SOLVED FIX [washer-drain-hum]: clear filter",
                                             "score": 0.9}],
                                 "knowledge_base": [], "conversation": []}})}]}
            else:
                result = {}
            return 200, {"Mcp-Session-Id": "synthetic-session"}, json.dumps(
                {"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode()

        store = MekoStore(api_key="test-key", datapack="synthetic-datapack",
                          transport=ok_transport)
        records = store.search("washer drain humming", "support-agent")
        self.assertEqual(len(records), 1)
        self.assertIn("clear filter", records[0].text)
        tool_calls = [p for _, p in calls if p["method"] == "tools/call"]
        self.assertEqual(tool_calls[0]["params"]["name"], "conversation_create")
        tool_call = tool_calls[1]
        self.assertEqual(tool_call["params"]["name"], "context_search")
        self.assertEqual(tool_call["params"]["arguments"]["datapack_id"], "synthetic-datapack")
        self.assertEqual(tool_call["params"]["arguments"]["conversation_id"], "synthetic-conversation")
        self.assertEqual(calls[0][0]["Authorization"], "Bearer test-key")
        self.assertIn("User-Agent", calls[0][0])


if __name__ == "__main__":
    unittest.main()


class KnowledgeArtifactFakeTest(unittest.TestCase):
    def _store(self, upload_state="completed", already=False):
        import base64 as b64
        import hashlib as hl
        self.calls = []
        self.uploads = []
        self.artifact = {}

        def transport(url, headers, body):
            payload = json.loads(body)
            self.calls.append(payload)
            if payload["method"].startswith("notifications/"):
                return 202, {}, b""
            if payload["method"] != "tools/call":
                result = {}
            else:
                name = payload["params"]["name"]
                args = payload["params"]["arguments"]
                if name == "conversation_create":
                    data = {"conversation_id": "synthetic-conversation"}
                elif name == "knowledgebase_upload_document":
                    assert args["size"] > 0 and len(args["content_hash"]) == 64
                    assert args["content_head_base64"]
                    data = ({"already_uploaded": True} if already else
                            {"upload_url": "https://example.invalid/presigned", "key": "doc-key"})
                elif name == "knowledgebase_document_status":
                    assert args["document_key"] == "doc-key"
                    data = {"state": upload_state}
                elif name == "knowledgebase_search":
                    data = {"results": [{"text": "POLICY owner approval price", "score": 0.9}]}
                elif name == "artifact_put":
                    raw = b64.b64decode(args["content_base64"])
                    self.artifact["hash"] = hl.sha256(raw).hexdigest()
                    self.artifact["raw"] = raw
                    data = {"content_hash": self.artifact["hash"]}
                elif name == "artifact_get":
                    assert args["content_hash"] == self.artifact["hash"]
                    data = {"content_base64": b64.b64encode(self.artifact["raw"]).decode()}
                else:
                    raise AssertionError(name)
                result = {"content": [{"type": "text", "text": json.dumps(data)}]}
            return 200, {}, json.dumps(
                {"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode()

        def upload_transport(url, headers, body):
            self.uploads.append((url, body))
            return 200, {}, b""

        return MekoStore(api_key="test-key", datapack="synthetic-datapack",
                         transport=transport, upload_transport=upload_transport,
                         sleep=lambda _s: None)

    def test_knowledge_upload_poll_and_search(self):
        store = self._store()
        out = store.upload_knowledge("synthetic-shop-knowledge.md", b"# policy owner approval\n", "support-agent")
        self.assertEqual(out["state"], "completed")
        self.assertEqual(len(self.uploads), 1)
        hits = store.search_knowledge("owner approval", "support-agent")
        self.assertEqual(hits[0].source, "knowledge_base")

    def test_knowledge_already_uploaded_no_post(self):
        store = self._store(already=True)
        out = store.upload_knowledge("x.md", b"policy\n", "support-agent")
        self.assertTrue(out["already_uploaded"])
        self.assertEqual(self.uploads, [])

    def test_knowledge_index_failure_fails_loud(self):
        store = self._store(upload_state="failed")
        with self.assertRaises(ContextStoreError):
            store.upload_knowledge("x.md", b"policy\n", "support-agent")

    def test_artifact_round_trip(self):
        store = self._store()
        put = store.put_artifact("decision-traces.json", b'{"synthetic": true}',
                                 "application/json", "owner-agent")
        self.assertEqual(store.get_artifact(put["content_hash"], "owner-agent"),
                         b'{"synthetic": true}')

    def test_local_demo_knowledge_and_artifact(self):
        from main_street import run_demo
        result = run_demo(LocalDevStore(load_seed()), emit=lambda _l: None)
        self.assertTrue(result["repeat_reused"])
        self.assertTrue(result["artifact"]["round_trip_verified"])

    def test_render_page_no_secret_and_agents(self):
        from main_street import render_page
        page = render_page("LOCAL DEV STORE (NOT MEKO)")
        self.assertIn("Receptionist", page)
        self.assertIn("Run demo", page)
        self.assertNotIn("MEKO_API_KEY", page)
