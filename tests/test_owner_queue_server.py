import http.client
import json
import re
import threading
import unittest
import urllib.parse

from main_street import (DEMO_PRICE_IDEMPOTENCY_KEY, LocalDevStore, MekoStore,
                         Record, Shop, load_seed, make_server, render_page,
                         run_demo)


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.server, _label, self.token = make_server(True, 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, fields=None, headers=None):
        body = urllib.parse.urlencode(fields or {}) if fields is not None else None
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers={
            "Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
        resp = conn.getresponse()
        text = resp.read().decode()
        conn.close()
        return resp.status, text

    def intake(self, message):
        return self.request("POST", "/intake",
                            {"csrf_token": self.token, "message": message})


class PersistentServerTest(ServerCase):
    def test_two_http_requests_reuse_without_second_solved_memory(self):
        status, page = self.intake(
            "My front-load washer is humming at the drain and there is standing water.")
        self.assertEqual(status, 200)
        self.assertIn("drain pump", page)
        solved = [r for r in self.server.shop.store.records
                  if r.metadata.get("issue_key") == "washer-drain-hum"]
        self.assertEqual(len(solved), 1)

        status, page = self.intake(
            "Water is still sitting in my laundry machine and it hums when it tries to empty.")
        self.assertEqual(status, 200)
        self.assertIn("Reused prior fix, intake skipped.", page)
        self.assertIn("&quot;reused_prior_fix&quot;: true", page)
        solved = [r for r in self.server.shop.store.records
                  if r.metadata.get("issue_key") == "washer-drain-hum"]
        self.assertEqual(len(solved), 1)

    def test_owner_queue_visible_and_decidable_over_http(self):
        status, page = self.intake("How much will it cost and can you book me tomorrow?")
        self.assertEqual(status, 200)
        match = re.search(r"price_or_booking item ([0-9a-f]+)", page)
        self.assertIsNotNone(match, page)
        item_id = match.group(1)

        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Owner queue", page)
        self.assertIn(item_id, page)
        self.assertIn("not authentication", page)
        self.assertIn("simulated", page)

        status, _ = self.request("POST", "/owner-decide",
                                 {"item_id": item_id, "decision": "approve"})
        self.assertEqual(status, 403)
        status, _ = self.request(
            "POST", "/owner-decide",
            {"csrf_token": self.token, "item_id": item_id, "decision": "approve"},
            {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

        status, page = self.request(
            "POST", "/owner-decide",
            {"csrf_token": self.token, "item_id": item_id, "decision": "approve"})
        self.assertEqual(status, 200)
        for text in ("approved=True", "recorded=True", "promoted=True",
                     "executed=True", "execution_failed=False", "simulated=True",
                     "No pending owner items."):
            self.assertIn(text, page)
        self.assertEqual(len(self.server.shop.operations["price_or_booking"]), 1)

    def test_owner_taught_fix_form_then_repeat_reuses(self):
        status, page = self.intake("My dishwasher makes a grinding noise when it starts.")
        self.assertEqual(status, 200)
        match = re.search(r"(?:unknown_issue|unknown_intent) item ([0-9a-f]+)", page)
        self.assertIsNotNone(match, page)
        status, page = self.request("POST", "/owner-decide", {
            "csrf_token": self.token, "item_id": match.group(1),
            "decision": "teach_and_resolve",
            "taught_issue_key": "dishwasher-grinding",
            "taught_equipment": "dishwasher",
            "taught_canonical_issue": "dishwasher grinding noise at start",
            "taught_fix": "Power off and clear trapped glass from the sump.",
            "taught_safety": "Disconnect power before opening the sump.",
            "taught_symptom": "grinding",
            "taught_aliases": "grinding"})
        self.assertEqual(status, 200)
        self.assertIn("fix_registered=True", page)
        self.assertIn("executed=False", page)
        status, page = self.intake("My dishwasher makes a grinding noise when it starts.")
        self.assertEqual(status, 200)
        self.assertIn("clear trapped glass", page)
        self.assertIn("&quot;reused_prior_fix&quot;: true", page)


class DecisionVocabularyTest(unittest.TestCase):
    def test_approval_recording_promotion_execution_distinct(self):
        shop = Shop(LocalDevStore(load_seed()))
        proposal = shop.propose_consequential("support-agent", "price", "flat rate")
        for field in ("approved", "recorded", "promoted", "executed",
                      "execution_failed"):
            self.assertFalse(proposal[field], field)
        self.assertTrue(proposal["simulated"])
        decided = shop.owner_decide(proposal["id"], "approve", caller="owner-agent")
        self.assertTrue(decided["approved"])
        self.assertTrue(decided["recorded"])
        self.assertTrue(decided["promoted"])
        self.assertTrue(decided["executed"])
        self.assertFalse(decided["execution_failed"])
        self.assertTrue(decided["simulated"])
        self.assertNotIn("applied", decided)
        self.assertEqual(shop.operations["price"][0]["status"], "simulated_executed")

    def test_promotion_failure_is_execution_failed_not_executed(self):
        class FailingPromoteStore(LocalDevStore):
            def promote_memory(self, memory_id, agent_id):
                return {"promoted": False, "memory_id": memory_id}

        shop = Shop(FailingPromoteStore(load_seed()))
        proposal = shop.propose_consequential("support-agent", "booking", "slot")
        decided = shop.owner_decide(proposal["id"], "approve", caller="owner-agent")
        self.assertTrue(decided["approved"])
        self.assertTrue(decided["recorded"])
        self.assertFalse(decided["promoted"])
        self.assertFalse(decided["executed"])
        self.assertTrue(decided["execution_failed"])
        self.assertEqual(shop.operations["booking"], [])


class IssueKeyRetrievalTest(unittest.TestCase):
    def test_issue_key_lookup_recovers_fix_contextual_search_missed(self):
        store = LocalDevStore(load_seed())
        shop = Shop(store)
        issue = "My front-load washer is humming at the drain and there is standing water."
        first = shop.support_solve("synthetic-customer-a", issue)
        self.assertFalse(first["reused_prior_fix"])

        class TruncatingStore:
            label = store.label

            def __getattr__(self, name):
                return getattr(store, name)

            def search(self, query, agent_id):
                return []

        restarted = Shop(TruncatingStore())
        repeat = restarted.support_solve(
            "synthetic-customer-b",
            "Water is still sitting in my laundry machine and it hums when it tries to empty.")
        self.assertTrue(repeat["reused_prior_fix"])
        self.assertIn("drain pump", repeat["reply"])


class SecondAuditTest(ServerCase):
    def test_safety_acknowledge_label_and_result_not_approval(self):
        status, page = self.intake("I smell gas near the dryer")
        self.assertEqual(status, 200)
        self.assertIn("Acknowledge escalation", page)
        match = re.search(r"safety item ([0-9a-f]+)", page)
        self.assertIsNotNone(match, page)
        status, page = self.request("POST", "/owner-decide", {
            "csrf_token": self.token, "item_id": match.group(1),
            "decision": "acknowledge"})
        self.assertEqual(status, 200)
        for text in ("approved=False", "acknowledged=True",
                     "safety_clearance=False", "executed=False"):
            self.assertIn(text, page)

    def test_repeated_run_demo_no_duplicate_pending(self):
        for _ in range(2):
            status, _page = self.request(
                "POST", "/run", {"csrf_token": self.token})
            self.assertEqual(status, 200)
        pending = [i for i in self.server.shop.pending_owner
                   if i["status"] == "pending_owner"]
        signatures = [(i["kind"], i.get("customer_id"), i.get("message"))
                      for i in pending]
        self.assertEqual(len(signatures), len(set(signatures)), signatures)


class TaughtPromotionFailureTest(unittest.TestCase):
    def test_taught_fix_inactive_when_promotion_fails(self):
        class FailingPromoteStore(LocalDevStore):
            def promote_memory(self, memory_id, agent_id):
                return {"promoted": False, "memory_id": memory_id}

        shop = Shop(FailingPromoteStore(load_seed()))
        msg = "My dishwasher makes a grinding noise when it starts."
        result = shop.support_solve("synthetic-customer-a", msg)
        taught = {
            "issue_key": "dishwasher-grinding", "equipment": "dishwasher",
            "canonical_issue": "dishwasher grinding noise at start",
            "fix": "Power off and clear trapped glass from the sump.",
            "safety": "Disconnect power before opening the sump.",
            "required_symptom_groups": 1,
            "symptom_groups": [{"role": "primary", "alternatives": [{
                "symptom": "grinding", "polarity": "affirmed",
                "aliases": ["grinding"]}]}]}
        decided = shop.owner_decide(result["pending_owner_id"], "teach_and_resolve",
                                    caller="owner-agent", taught_fix=taught)
        self.assertFalse(decided["promoted"])
        self.assertFalse(decided["executed"])
        self.assertFalse(decided["execution_failed"])
        self.assertFalse(decided["activated"])
        self.assertFalse(decided["fix_registered"])
        self.assertTrue(decided["activation_failed"])
        self.assertEqual(decided["status"], "promotion_failed")
        self.assertIn("error", decided["promotion"])
        self.assertNotIn("dishwasher-grinding", shop.issues)
        repeat = shop.support_solve("synthetic-customer-b", msg)
        self.assertFalse(repeat["reused_prior_fix"])
        self.assertNotIn("clear trapped glass", repeat["reply"])


class SearchLimitTest(unittest.TestCase):
    def test_contextual_limit_10_issue_key_limit_50(self):
        calls = []

        def transport(url, headers, body):
            payload = json.loads(body)
            calls.append(payload)
            if payload["method"].startswith("notifications/"):
                return 202, {}, b""
            if payload["method"] == "tools/call" and payload["params"]["name"] == "conversation_create":
                data = {"conversation_id": "synthetic-conversation"}
            elif payload["method"] == "tools/call":
                data = {"results": {"memory": [], "knowledge_base": [],
                                    "conversation": []}}
            else:
                data = {}
            result = {"content": [{"type": "text", "text": json.dumps(data)}]}
            return 200, {}, json.dumps(
                {"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode()

        store = MekoStore(api_key="synthetic-key", datapack="synthetic-datapack",
                          transport=transport)
        store.search("washer drain", "support-agent")
        store.search_issue_key("washer-drain-hum", "support-agent")
        searches = [c["params"]["arguments"] for c in calls
                    if c["method"] == "tools/call"
                    and c["params"]["name"] == "context_search"]
        self.assertEqual([a["limit"] for a in searches], [10, 50])


class FourthAuditRetryTest(unittest.TestCase):
    """Retryable means retryable; teaching registers, never executes."""

    TAUGHT = {
        "issue_key": "dishwasher-grinding", "equipment": "dishwasher",
        "canonical_issue": "dishwasher grinding noise at start",
        "fix": "Power off and clear trapped glass from the sump.",
        "safety": "Disconnect power before opening the sump.",
        "required_symptom_groups": 1,
        "symptom_groups": [{"role": "primary", "alternatives": [{
            "symptom": "grinding", "polarity": "affirmed",
            "aliases": ["grinding"]}]}]}

    def flaky_shop(self, failures=1):
        class FlakyPromoteStore(LocalDevStore):
            def __init__(self, seed):
                super().__init__(seed)
                self.promote_calls = []
                self.failures_left = failures
                self.memory_writes = 0

            def add_memory(self, text, agent_id, provenance):
                self.memory_writes += 1
                return super().add_memory(text, agent_id, provenance)

            def promote_memory(self, memory_id, agent_id):
                self.promote_calls.append(memory_id)
                if self.failures_left:
                    self.failures_left -= 1
                    return {"promoted": False, "memory_id": memory_id}
                return super().promote_memory(memory_id, agent_id)

        store = FlakyPromoteStore(load_seed())
        return Shop(store), store

    def test_taught_retry_promotes_original_memory_and_activates(self):
        shop, store = self.flaky_shop(failures=1)
        msg = "My dishwasher makes a grinding noise when it starts."
        result = shop.support_solve("synthetic-customer-a", msg)
        decided = shop.owner_decide(result["pending_owner_id"],
                                    "teach_and_resolve", caller="owner-agent",
                                    taught_fix=dict(self.TAUGHT))
        self.assertTrue(decided["retryable"])
        self.assertNotIn("dishwasher-grinding", shop.issues)
        writes_before = store.memory_writes
        retried = shop.owner_retry_promotion(result["pending_owner_id"],
                                             caller="owner-agent")
        self.assertTrue(retried["promoted"])
        self.assertTrue(retried["activated"])
        self.assertTrue(retried["fix_registered"])
        self.assertFalse(retried["executed"])
        self.assertFalse(retried["retryable"])
        self.assertEqual(retried["status"], "fix_registered")
        # Original memory id promoted, original record not rewritten;
        # exactly one confirmation record is written after promotion.
        self.assertEqual(store.promote_calls,
                         [decided["promotion_memory_id"]] * 2)
        self.assertEqual(store.memory_writes, writes_before + 1)
        confirmations = [r for r in store.records
                         if r.metadata.get("record_type")
                         == "taught_fix_confirmation"]
        self.assertEqual(len(confirmations), 1)
        self.assertEqual(
            confirmations[0].metadata["original_memory_id"],
            decided["promotion_memory_id"])
        self.assertIn("dishwasher-grinding", shop.issues)
        entry = shop.owner_history[-1]
        self.assertFalse(entry["retryable"])
        self.assertTrue(entry["fix_registered"])
        self.assertEqual(entry["promotion_memory_id"],
                         decided["promotion_memory_id"])
        self.assertEqual(entry["retry_attempts"], 1)
        # Repeat customer now reuses the registered fix.
        repeat = shop.support_solve("synthetic-customer-b", msg)
        self.assertTrue(repeat["reused_prior_fix"], repeat)
        # Retry after success is an idempotent replay, no new promote.
        again = shop.owner_retry_promotion(result["pending_owner_id"],
                                           caller="owner-agent")
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(len(store.promote_calls), 2)

    def test_consequential_retry_executes_simulated_once(self):
        shop, store = self.flaky_shop(failures=2)
        proposal = shop.propose_consequential("support-agent", "price",
                                              "flat synthetic rate")
        decided = shop.owner_decide(proposal["id"], "approve",
                                    caller="owner-agent")
        self.assertTrue(decided["execution_failed"])
        self.assertTrue(decided["retryable"])
        self.assertEqual(shop.operations["price"], [])
        writes_before = store.memory_writes
        failed = shop.owner_retry_promotion(proposal["id"],
                                            caller="owner-agent")
        self.assertFalse(failed["promoted"])
        self.assertTrue(failed["retryable"])
        self.assertEqual(shop.operations["price"], [])
        retried = shop.owner_retry_promotion(proposal["id"],
                                             caller="owner-agent")
        self.assertTrue(retried["promoted"])
        self.assertTrue(retried["executed"])
        self.assertFalse(retried["retryable"])
        self.assertEqual(len(shop.operations["price"]), 1)
        self.assertEqual(store.memory_writes, writes_before)
        self.assertEqual(store.promote_calls,
                         [decided["promotion_memory_id"]] * 3)
        again = shop.owner_retry_promotion(proposal["id"],
                                           caller="owner-agent")
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(len(shop.operations["price"]), 1)

    def test_retry_refuses_wrong_caller_and_unknown_item(self):
        shop, _store = self.flaky_shop()
        with self.assertRaises(PermissionError):
            shop.owner_retry_promotion("nope", caller="support-agent")
        with self.assertRaises(KeyError):
            shop.owner_retry_promotion("nope", caller="owner-agent")

    def test_teach_success_registers_not_executes(self):
        shop = Shop(LocalDevStore(load_seed()))
        result = shop.support_solve(
            "synthetic-customer-a",
            "My dishwasher makes a grinding noise when it starts.")
        decided = shop.owner_decide(result["pending_owner_id"],
                                    "teach_and_resolve", caller="owner-agent",
                                    taught_fix=dict(self.TAUGHT))
        self.assertEqual(decided["status"], "fix_registered")
        self.assertTrue(decided["activated"])
        self.assertTrue(decided["fix_registered"])
        self.assertFalse(decided["executed"])
        self.assertFalse(decided["execution_failed"])


class FourthAuditDemoIdempotencyTest(ServerCase):
    def test_repeated_run_no_new_operation_history_or_decision_memory(self):
        for _ in range(3):
            status, _page = self.request(
                "POST", "/run", {"csrf_token": self.token})
            self.assertEqual(status, 200)
        shop = self.server.shop
        self.assertEqual(len(shop.operations["price"]), 1)
        demo_history = [e for e in shop.owner_history
                        if str(e.get("source", "")).startswith("demo:")]
        self.assertEqual(len(demo_history), 1, demo_history)
        decisions = [r for r in shop.store.records
                     if r.text.startswith("OWNER APPROVED PRICE")]
        self.assertEqual(len(decisions), 1, [r.text for r in decisions])


class FourthAuditRetryRouteTest(ServerCase):
    def test_owner_retry_route_recovers_failed_promotion(self):
        shop = self.server.shop
        real_promote = shop.store.promote_memory
        state = {"fail": True}
        def flaky(memory_id, agent_id):
            if state["fail"]:
                state["fail"] = False
                return {"promoted": False, "memory_id": memory_id}
            return real_promote(memory_id, agent_id)
        shop.store.promote_memory = flaky
        proposal = shop.propose_consequential("support-agent", "price",
                                              "flat synthetic rate")
        decided = shop.owner_decide(proposal["id"], "approve",
                                    caller="owner-agent")
        self.assertTrue(decided["retryable"])
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Retry promotion", page)
        status, page = self.request(
            "POST", "/owner-retry",
            {"csrf_token": self.token, "item_id": proposal["id"]})
        self.assertEqual(status, 200)
        self.assertIn("promoted=True", page)
        self.assertIn("executed=True", page)
        self.assertEqual(len(shop.operations["price"]), 1)
        self.assertFalse(shop.owner_history[-1]["retryable"])


class FifthAuditReplayAndFormTest(unittest.TestCase):
    """Retry refreshes replay; taught form only where teaching is allowed."""

    def test_demo_promotion_fail_retry_success_repeat_demo_consistent(self):
        class DemoPriceFlakyStore(LocalDevStore):
            def __init__(self, seed):
                super().__init__(seed)
                self.price_promote_calls = []
                self.failures_left = 1

            def promote_memory(self, memory_id, agent_id):
                record = next(
                    (r for r in self.records
                     if r.metadata.get("id") == memory_id), None)
                if record is not None and record.text.startswith(
                        "OWNER APPROVED PRICE"):
                    self.price_promote_calls.append(memory_id)
                    if self.failures_left:
                        self.failures_left -= 1
                        return {"promoted": False, "memory_id": memory_id}
                return super().promote_memory(memory_id, agent_id)

        store = DemoPriceFlakyStore(load_seed())
        shop = Shop(store)

        def demo_steps():
            result = run_demo(store, emit=lambda _line: None, shop=shop)
            return {step["title"].split(" ", 1)[0]: step["result"]
                    for step in result["steps"]}

        first = demo_steps()
        proposal, decision = first["5"], first["6"]
        self.assertFalse(proposal["approved"])
        self.assertFalse(proposal["recorded"])
        # Approved and recorded, but promotion failed: neither a
        # proposal replay nor the decision step may claim promotion or
        # execution from the "approved" status word.
        replay = shop.propose_consequential(
            "support-agent", "price",
            "Set washer drain service call at a flat synthetic rate",
            idempotency_key=DEMO_PRICE_IDEMPOTENCY_KEY)
        self.assertTrue(replay["idempotent_replay"])
        for outcome in (replay, decision):
            self.assertTrue(outcome["approved"], outcome)
            self.assertTrue(outcome["recorded"], outcome)
            self.assertFalse(outcome["promoted"], outcome)
            self.assertFalse(outcome["executed"], outcome)
            self.assertTrue(outcome["execution_failed"], outcome)
            self.assertTrue(outcome["retryable"], outcome)
        self.assertEqual(shop.operations["price"], [])

        retried = shop.owner_retry_promotion(decision["id"],
                                             caller="owner-agent")
        self.assertTrue(retried["promoted"])
        self.assertTrue(retried["executed"])
        self.assertFalse(retried["retryable"])
        cached = shop._idempotent_decisions[DEMO_PRICE_IDEMPOTENCY_KEY]
        self.assertTrue(cached["promoted"])
        self.assertTrue(cached["executed"])
        self.assertFalse(cached["execution_failed"])
        self.assertFalse(cached["retryable"])

        repeat = demo_steps()
        proposal, decision = repeat["5"], repeat["6"]
        for outcome in (proposal, decision):
            self.assertTrue(outcome["idempotent_replay"], outcome)
            self.assertTrue(outcome["approved"], outcome)
            self.assertTrue(outcome["recorded"], outcome)
            self.assertTrue(outcome["promoted"], outcome)
            self.assertTrue(outcome["executed"], outcome)
            self.assertFalse(outcome["execution_failed"], outcome)
            self.assertFalse(outcome["retryable"], outcome)
        decisions = [r for r in store.records
                     if r.text.startswith("OWNER APPROVED PRICE")]
        self.assertEqual(len(decisions), 1, [r.text for r in decisions])
        self.assertEqual(len(shop.operations["price"]), 1)
        self.assertEqual(store.price_promote_calls,
                         [decision["promotion_memory_id"]] * 2)
        demo_history = [e for e in shop.owner_history
                        if str(e.get("source", "")).startswith("demo:")]
        self.assertEqual(len(demo_history), 1, demo_history)
        self.assertTrue(demo_history[0]["promoted"])
        self.assertTrue(demo_history[0]["executed"])
        self.assertFalse(demo_history[0]["retryable"])

    def test_taught_fix_form_only_for_unknown_kinds(self):
        kinds = ("safety", "price", "booking", "policy", "price_or_booking",
                 "unknown_issue", "clarification", "unknown_intent")
        pending = [{
            "kind": kind, "id": f"item-{kind}", "customer_id": "synthetic",
            "proposed_by": "support-agent", "message": f"{kind} request",
            "detail": f"{kind} request", "status": "pending_owner",
        } for kind in kinds]
        page = render_page("LOCAL DEV STORE (NOT MEKO)",
                           pending_owner=pending, owner_history=[])
        articles = page.split("<article>")[1:]
        self.assertEqual(len(articles), len(kinds), page)
        # Attention order: safety first, then policy/consequential,
        # unknown, clarification. Find each article by kind.
        for kind in kinds:
            article = next(a for a in articles
                           if f"{kind} item item-{kind}" in a)
            if kind in ("unknown_issue", "clarification", "unknown_intent"):
                self.assertIn("Owner-taught structured fix", article, kind)
                self.assertIn('name="taught_issue_key"', article, kind)
                self.assertIn("Teach and register fix", article, kind)
            else:
                self.assertNotIn("Owner-taught structured fix", article, kind)
                self.assertNotIn('name="taught_', article, kind)
                self.assertNotIn("Teach and register fix", article, kind)
        self.assertEqual(page.count('name="taught_issue_key"'), 3)


if __name__ == "__main__":
    unittest.main()


TAUGHT_FIELDS = {
    "taught_issue_key": "dishwasher-grinding",
    "taught_equipment": "dishwasher",
    "taught_canonical_issue": "dishwasher grinding noise at start",
    "taught_fix": "Power off and clear trapped glass from the sump.",
    "taught_safety": "Disconnect power before opening the sump.",
    "taught_symptom": "grinding",
    "taught_aliases": "grinding"}


class ThirdAuditOwnerActionTest(ServerCase):
    def test_http_acknowledge_price_item_refused(self):
        status, page = self.intake(
            "How much will it cost and can you book me tomorrow?")
        self.assertEqual(status, 200)
        item_id = re.search(r"price_or_booking item ([0-9a-f]+)", page).group(1)
        status, page = self.request("POST", "/owner-decide", {
            "csrf_token": self.token, "item_id": item_id,
            "decision": "acknowledge"})
        self.assertEqual(status, 400)
        self.assertIn("not permitted", page)
        item = next(i for i in self.server.shop.pending_owner
                    if i["id"] == item_id)
        self.assertEqual(item["status"], "pending_owner")
        self.assertEqual(self.server.shop.operations["price_or_booking"], [])
        self.assertEqual(self.server.shop.owner_history, [])

    def test_http_acknowledge_unknown_with_taught_fields_does_not_teach(self):
        status, page = self.intake(
            "My dishwasher makes a grinding noise when it starts.")
        self.assertEqual(status, 200)
        item_id = re.search(
            r"(?:unknown_issue|unknown_intent) item ([0-9a-f]+)", page).group(1)
        status, page = self.request("POST", "/owner-decide", {
            "csrf_token": self.token, "item_id": item_id,
            "decision": "acknowledge", **TAUGHT_FIELDS})
        self.assertEqual(status, 400)
        self.assertIn("acknowledgement never teaches", page)
        self.assertNotIn("dishwasher-grinding", self.server.shop.issues)
        item = next(i for i in self.server.shop.pending_owner
                    if i["id"] == item_id)
        self.assertEqual(item["status"], "pending_owner")

    def test_http_teach_and_resolve_works_and_is_not_approval(self):
        status, page = self.intake(
            "My dishwasher makes a grinding noise when it starts.")
        item_id = re.search(
            r"(?:unknown_issue|unknown_intent) item ([0-9a-f]+)", page).group(1)
        self.assertIn("Teach and register fix", page)
        status, page = self.request("POST", "/owner-decide", {
            "csrf_token": self.token, "item_id": item_id,
            "decision": "teach_and_resolve", **TAUGHT_FIELDS})
        self.assertEqual(status, 200)
        self.assertIn("approved=False", page)
        self.assertIn("acknowledged=False", page)
        self.assertIn("fix_registered=True", page)
        self.assertIn("executed=False", page)
        self.assertIn("dishwasher-grinding", self.server.shop.issues)
        self.assertIn("Owner activity history", page)
        self.assertIn("completed", page)

    def test_shop_rejects_boolean_and_wrong_kind_actions(self):
        from main_street import ContractError, OwnerAction
        shop = Shop(LocalDevStore(load_seed()))
        proposal = shop.propose_consequential("support-agent", "price", "rate")
        with self.assertRaises(ContractError):
            shop.owner_decide(proposal["id"], True, caller="owner-agent")
        with self.assertRaises(ContractError):
            shop.owner_decide(proposal["id"], "acknowledge",
                              caller="owner-agent")
        with self.assertRaises(ContractError):
            OwnerAction("safety", "approve")
        with self.assertRaises(ContractError):
            OwnerAction("safety", "teach_and_resolve")
        decided = shop.owner_decide(
            proposal["id"], OwnerAction("price", "approve"),
            caller="owner-agent")
        self.assertTrue(decided["approved"])
        self.assertEqual(decided["action"], "approve")

    def test_demo_dedupe_preserves_interactive_duplicates(self):
        # Two identical interactive price requests, then Run demo twice.
        for _ in range(2):
            status, _ = self.intake(
                "How much will it cost and can you book me tomorrow?")
            self.assertEqual(status, 200)
        for _ in range(2):
            status, _ = self.request("POST", "/run",
                                     {"csrf_token": self.token})
            self.assertEqual(status, 200)
        pending = [i for i in self.server.shop.pending_owner
                   if i["status"] == "pending_owner"]
        interactive = [i for i in pending
                       if i.get("source") == "interactive"
                       and i["kind"] == "price_or_booking"]
        self.assertEqual(len(interactive), 2, pending)
        demo = [i for i in pending if str(i.get("source", "")).startswith("demo:")]
        signatures = [(i["kind"], i.get("customer_id"), i.get("message"))
                      for i in demo]
        self.assertEqual(len(signatures), len(set(signatures)), signatures)

    def test_promotion_failure_visible_in_owner_history(self):
        class FailingPromoteStore(LocalDevStore):
            def promote_memory(self, memory_id, agent_id):
                return {"promoted": False, "memory_id": memory_id}

        shop = Shop(FailingPromoteStore(load_seed()))
        result = shop.support_solve(
            "synthetic-customer-a",
            "My dishwasher makes a grinding noise when it starts.")
        taught = {
            "issue_key": "dishwasher-grinding", "equipment": "dishwasher",
            "canonical_issue": "dishwasher grinding noise at start",
            "fix": "Power off and clear trapped glass from the sump.",
            "safety": "Disconnect power before opening the sump.",
            "required_symptom_groups": 1,
            "symptom_groups": [{"role": "primary", "alternatives": [{
                "symptom": "grinding", "polarity": "affirmed",
                "aliases": ["grinding"]}]}]}
        decided = shop.owner_decide(
            result["pending_owner_id"], "teach_and_resolve",
            caller="owner-agent", taught_fix=taught)
        self.assertTrue(decided["retryable"])
        self.assertEqual(len(shop.owner_history), 1)
        entry = shop.owner_history[0]
        self.assertTrue(entry["retryable"])
        self.assertFalse(entry["execution_failed"])
        self.assertFalse(entry["activated"])
        self.assertTrue(entry["promotion_memory_id"])
        self.assertEqual(entry["status"], "promotion_failed")
        self.assertTrue(entry["promotion_error"])
        from main_street import render_page
        page = render_page("LOCAL DEV STORE (NOT MEKO)",
                           pending_owner=shop.pending_owner,
                           owner_history=shop.owner_history)
        self.assertIn("Owner activity history", page)
        self.assertIn("retryable failure", page)
        self.assertIn("promotion_failed", page)
        self.assertIn("Promotion error:", page)


class TaughtConfirmationMekoLikeTest(unittest.TestCase):
    """Live Dec 26, 2026 failure shape: promotion succeeds, search
    never returns the original taught record or promoted metadata.
    Fresh-Shop continuity must come from the confirmation record."""

    TAUGHT = {
        "issue_key": "dishwasher-grinding", "equipment": "dishwasher",
        "canonical_issue": "dishwasher grinding noise at start",
        "fix": "Power off and clear trapped glass from the sump.",
        "safety": "Disconnect power before opening the sump.",
        "required_symptom_groups": 1,
        "symptom_groups": [{"role": "primary", "alternatives": [{
            "symptom": "grinding", "polarity": "affirmed",
            "aliases": ["grinding", "grinds"]}]}]}
    MSG = "My dishwasher makes a grinding noise when it starts."

    def meko_like_store(self, confirmation_failures=0,
                        ambiguous_confirmation=False):
        class MekoLikeStore(LocalDevStore):
            def __init__(self, seed):
                super().__init__(seed)
                self.promote_calls = []
                self.confirmation_failures = confirmation_failures
                self.ambiguous = ambiguous_confirmation

            def promote_memory(self, memory_id, agent_id):
                # Like live Meko: success, no metadata mutation.
                self.promote_calls.append(memory_id)
                return {"promoted": True, "memory_id": memory_id}

            def add_memory(self, text, agent_id, provenance):
                if provenance.get("record_type") == \
                        "taught_fix_confirmation" and \
                        self.confirmation_failures:
                    self.confirmation_failures -= 1
                    if self.ambiguous:
                        super().add_memory(text, agent_id, provenance)
                    raise RuntimeError("confirmation write lost")
                return super().add_memory(text, agent_id, provenance)

            def _confirmation_hits(self, issue_key=None):
                hits = []
                for rec in self.records:
                    prov = rec.metadata.get("provenance") or {}
                    if prov.get("record_type") != \
                            "taught_fix_confirmation":
                        continue
                    if issue_key and prov.get("issue_key") != issue_key:
                        continue
                    # Meko-shaped: provenance as JSON string under
                    # metadata, no top-level promoted flag, original
                    # taught record never returned.
                    hits.append(Record(
                        rec.text, "memory", 1.0,
                        {"agent_id": "owner-agent",
                         "id": rec.metadata.get("id"),
                         "metadata": json.dumps(prov)}))
                return hits

            def search(self, query, agent_id, limit=10):
                return self._confirmation_hits()[:limit]

            def search_issue_key(self, issue_key, agent_id):
                return self._confirmation_hits(issue_key)

        return MekoLikeStore(load_seed())

    def teach(self, shop):
        result = shop.support_solve("synthetic-customer-a", self.MSG)
        self.assertTrue(result["pending_owner_id"], result)
        return result, shop.owner_decide(
            result["pending_owner_id"], "teach_and_resolve",
            caller="owner-agent", taught_fix=dict(self.TAUGHT))

    def test_fresh_shop_reconstructs_from_confirmation_only(self):
        store = self.meko_like_store()
        shop = Shop(store)
        _result, decided = self.teach(shop)
        self.assertTrue(decided["promoted"])
        self.assertTrue(decided["activated"])
        self.assertEqual(decided["confirmation"]["status"], "confirmed")
        originals = [r for r in store.records
                     if r.metadata.get("record_type") == "solved_fix"
                     and r.metadata.get("issue_key")
                     == "dishwasher-grinding"]
        self.assertEqual(len(originals), 1)
        self.assertNotIn("promoted", originals[0].metadata)
        confirmations = [r for r in store.records
                         if r.metadata.get("record_type")
                         == "taught_fix_confirmation"]
        self.assertEqual(len(confirmations), 1)
        prov = confirmations[0].metadata["provenance"]
        self.assertIs(prov["promoted"], True)
        self.assertEqual(prov["original_memory_id"],
                         decided["promotion_memory_id"])
        self.assertEqual(prov["taught_issue"]["fix"], self.TAUGHT["fix"])
        self.assertIn("dishwasher grinding noise at start",
                      confirmations[0].text)
        self.assertIn("grinds", confirmations[0].text)
        fresh = Shop(store)
        self.assertNotIn("dishwasher-grinding", fresh.issues)
        repeat = fresh.support_solve("synthetic-customer-b", self.MSG)
        self.assertTrue(repeat["reused_prior_fix"], repeat)
        self.assertIn("clear trapped glass", repeat["reply"])

    def test_confirmation_failure_inactive_retryable_then_recovers(self):
        store = self.meko_like_store(confirmation_failures=1)
        shop = Shop(store)
        result, decided = self.teach(shop)
        self.assertTrue(decided["promoted"])
        self.assertFalse(decided["activated"])
        self.assertFalse(decided["fix_registered"])
        self.assertTrue(decided["activation_failed"])
        self.assertTrue(decided["retryable"])
        self.assertEqual(decided["status"], "confirmation_failed")
        self.assertEqual(decided["confirmation"]["status"],
                         "confirmation_failed")
        self.assertNotIn("dishwasher-grinding", shop.issues)
        entry = shop.owner_history[-1]
        self.assertTrue(entry["retryable"])
        self.assertTrue(entry["confirmation_error"])
        repeat = Shop(store).support_solve("synthetic-customer-b",
                                           self.MSG)
        self.assertFalse(repeat["reused_prior_fix"], repeat)
        retried = shop.owner_retry_promotion(
            result["pending_owner_id"], caller="owner-agent")
        self.assertTrue(retried["activated"], retried)
        self.assertFalse(retried["retryable"])
        # Promotion was already confirmed: retry does not promote
        # again, and writes exactly one confirmation.
        self.assertEqual(len(store.promote_calls), 1)
        confirmations = [r for r in store.records
                         if r.metadata.get("record_type")
                         == "taught_fix_confirmation"]
        self.assertEqual(len(confirmations), 1)
        again = shop.owner_retry_promotion(
            result["pending_owner_id"], caller="owner-agent")
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(len([r for r in store.records
                              if r.metadata.get("record_type")
                              == "taught_fix_confirmation"]), 1)
        fresh_repeat = Shop(store).support_solve(
            "synthetic-customer-b", self.MSG)
        self.assertTrue(fresh_repeat["reused_prior_fix"], fresh_repeat)

    def test_ambiguous_confirmation_write_adopted_not_duplicated(self):
        store = self.meko_like_store(confirmation_failures=1,
                                     ambiguous_confirmation=True)
        shop = Shop(store)
        result, decided = self.teach(shop)
        self.assertEqual(decided["status"], "confirmation_failed")
        retried = shop.owner_retry_promotion(
            result["pending_owner_id"], caller="owner-agent")
        self.assertTrue(retried["activated"], retried)
        self.assertTrue(retried["confirmation"]["adopted_existing"])
        self.assertEqual(len([r for r in store.records
                              if r.metadata.get("record_type")
                              == "taught_fix_confirmation"]), 1)

    def test_forged_confirmation_without_promoted_proof_refused(self):
        store = self.meko_like_store()
        prov = {"synthetic": True, "source_agent": "owner-agent",
                "issue_key": "dishwasher-grinding",
                "record_type": "taught_fix_confirmation",
                "promoted": False, "original_memory_id": "forged-1",
                "taught_issue": dict(self.TAUGHT)}
        store.records.append(Record(
            "SOLVED FIX [dishwasher-grinding]: dishwasher grinding "
            "noise at start", "memory",
            metadata={"agent_id": "owner-agent", "id": "forged-2",
                      "provenance": prov,
                      "record_type": "taught_fix_confirmation",
                      "issue_key": "dishwasher-grinding"}))
        repeat = Shop(store).support_solve("synthetic-customer-b",
                                           self.MSG)
        self.assertFalse(repeat["reused_prior_fix"], repeat)


class ParaphraseConditionTest(TaughtConfirmationMekoLikeTest):
    """Symptom vocabulary is learned from trusted structured
    confirmation provenance after the hazard gate; hazards win."""

    def test_fresh_shop_paraphrase_reuses_taught_fix(self):
        store = self.meko_like_store()
        _result, decided = self.teach(Shop(store))
        self.assertTrue(decided["activated"])
        for msg in ("Dishwasher grinding at start, what do I check?",
                    "dishwasher grinds when the cycle begins, ideas?",
                    "Grinding from the dishwasher again, same as before?"):
            fresh = Shop(store)
            repeat = fresh.support_solve("synthetic-customer-b", msg)
            self.assertTrue(repeat["reused_prior_fix"], (msg, repeat))
            self.assertIn("clear trapped glass", repeat["reply"])

    def test_unseen_taught_symptom_vocabulary_learned_from_structure(self):
        # A symptom word in no catalog and no condition list: only the
        # taught confirmation's structured symptom groups teach it.
        taught = dict(self.TAUGHT)
        taught.update({
            "issue_key": "dishwasher-zorbling",
            "canonical_issue": "dishwasher zorbling at start",
            "symptom_groups": [{"role": "primary", "alternatives": [{
                "symptom": "zorbling", "polarity": "affirmed",
                "aliases": ["zorbling", "zorbles"]}]}]})
        store = self.meko_like_store()
        shop = Shop(store)
        result = shop.support_solve(
            "synthetic-customer-a",
            "My dishwasher makes a zorbling noise when it starts.")
        self.assertTrue(result["pending_owner_id"], result)
        decided = shop.owner_decide(
            result["pending_owner_id"], "teach_and_resolve",
            caller="owner-agent", taught_fix=taught)
        self.assertTrue(decided["activated"], decided)
        repeat = Shop(store).support_solve(
            "synthetic-customer-b",
            "Dishwasher zorbling at start, what do I check?")
        self.assertTrue(repeat["reused_prior_fix"], repeat)
        # Polarity and equipment binding still gate reuse.
        for msg in ("Dishwasher not zorbling anymore, all quiet",
                    "Washer zorbling at start, what do I check?"):
            other = Shop(store).support_solve("synthetic-customer-b", msg)
            self.assertFalse(other["reused_prior_fix"], (msg, other))

    def test_hazard_still_wins_over_condition(self):
        store = self.meko_like_store()
        self.teach(Shop(store))
        for msg in ("dishwasher grinding and smoking",
                    "dishwasher grinding with sparks from the outlet",
                    "dishwasher grinding, smell of gas",
                    "dishwasher doing something weird"):
            repeat = Shop(store).support_solve(
                "synthetic-customer-b", msg)
            self.assertFalse(repeat["reused_prior_fix"], (msg, repeat))
            self.assertTrue(repeat["pending_owner_id"], (msg, repeat))
