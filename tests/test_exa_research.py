import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from exa_research import ExaResearch, ResearchError, minimize_query

QUERY = "front-load washer drain pump filter maintenance"


def ok_transport(captured):
    def transport(url, headers, body, timeout):
        captured.update(url=url, headers=headers,
                        payload=json.loads(body), timeout=timeout)
        return 200, {}, json.dumps({
            "results": [
                {"title": "Washer drain care", "url": "https://example.com/a",
                 "publishedDate": "2026-01-02T00:00:00.000Z"},
                {"title": "Pump filter guide", "url": "https://example.com/b"},
            ],
            "costDollars": {"total": 0.004},
        }).encode()
    return transport


class ExaResearchTest(unittest.TestCase):
    def test_no_key_graceful_disabled_no_call(self):
        calls = []
        lane = ExaResearch(env={}, transport=lambda *a: calls.append(a))
        receipt = lane.search(QUERY)
        self.assertEqual(receipt.status, "disabled")
        self.assertEqual(receipt.citations, ())
        self.assertEqual(calls, [])
        self.assertTrue(receipt.requires_owner_for_action)
        self.assertFalse(receipt.overrides_policy_safety_owner)
        self.assertFalse(receipt.auto_send)

    def test_success_citations_cost_and_caps_in_payload(self):
        captured = {}
        lane = ExaResearch(api_key="test-key", env={},
                           transport=ok_transport(captured))
        receipt = lane.search(QUERY, max_results=99)
        self.assertEqual(receipt.status, "ok")
        self.assertEqual(len(receipt.citations), 2)
        self.assertEqual(receipt.citations[0].url, "https://example.com/a")
        self.assertEqual(receipt.citations[0].published_date,
                         "2026-01-02T00:00:00.000Z")
        self.assertEqual(receipt.cost_dollars, 0.004)
        self.assertEqual(captured["payload"]["type"], "lite")
        self.assertLessEqual(captured["payload"]["numResults"], 3)
        self.assertEqual(captured["headers"]["x-api-key"], "test-key")
        self.assertNotIn("test-key", json.dumps(receipt.as_dict()))

    def test_error_and_malformed_fail_closed(self):
        lane = ExaResearch(api_key="k", env={},
                           transport=lambda *a: (500, {}, b"nope"))
        with self.assertRaises(ResearchError):
            lane.search(QUERY)
        lane = ExaResearch(api_key="k", env={},
                           transport=lambda *a: (200, {}, b"not json"))
        with self.assertRaises(ResearchError):
            lane.search(QUERY)
        lane = ExaResearch(
            api_key="k", env={},
            transport=lambda *a: (200, {}, json.dumps(
                {"results": [{"title": "x"}]}).encode()))
        with self.assertRaises(ResearchError):
            lane.search(QUERY)

    def test_call_cap_per_run(self):
        captured = {}
        lane = ExaResearch(api_key="k", env={"EXA_MAX_CALLS_PER_RUN": "1"},
                           transport=ok_transport(captured))
        lane.search(QUERY)
        with self.assertRaises(ResearchError):
            lane.search(QUERY)

    def test_identifier_stripping(self):
        cleaned = minimize_query(
            "washer drain pump help, email jane@example.com or call "
            "555-123-4567, ref 123456789")
        self.assertNotIn("jane@example.com", cleaned)
        self.assertNotIn("555", cleaned)
        self.assertNotIn("123456789", cleaned)
        self.assertIn("washer", cleaned)

    def test_private_and_out_of_scope_refusal(self):
        for bad in ("what is my customer address for washer repair",
                    "look up account number for dryer service",
                    "best stock to buy this week",
                    ""):
            with self.assertRaises(ResearchError, msg=bad):
                minimize_query(bad)

    def test_env_caps_hard_capped(self):
        lane = ExaResearch(api_key="k", env={
            "EXA_MAX_RESULTS": "100", "EXA_MAX_CALLS_PER_RUN": "100",
            "EXA_TIMEOUT_SECONDS": "999"})
        self.assertEqual(lane.max_results, 5)
        self.assertEqual(lane.max_calls, 3)
        self.assertEqual(lane.timeout, 30.0)


if __name__ == "__main__":
    unittest.main()
