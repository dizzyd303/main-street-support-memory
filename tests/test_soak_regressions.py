import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main_street import LocalDevStore, Shop, classify_safety, load_seed
from exa_research import ResearchError, minimize_query


def shop():
    return Shop(LocalDevStore(load_seed()))


class SoakRegressionTest(unittest.TestCase):
    def test_fixture_asserted_fine_no_fabricated_water_hazard(self):
        for msg in (
            "Washer outlet is fine, machine hums and water stands",
            "Dryer plug looks normal, drum turns but stays cold",
            "Fridge socket dry, just warm inside",
        ):
            s = shop()
            s.support_solve("c1", msg)
            kinds = [p["kind"] for p in s.pending_owner]
            self.assertNotIn("safety", kinds, msg)
            self.assertNotIn("safety_escalation", kinds, msg)

    def test_fixture_fine_does_not_mask_real_hazard(self):
        s = shop()
        r = s.support_solve(
            "c1", "Washer outlet is fine but cord is smoking")
        self.assertTrue(r.get("pending_owner_id"))
        self.assertFalse(r.get("reused_prior_fix"))

    def test_grouped_card_digits_refused_exa(self):
        for q in ("card 4111 1111 1111 1111 fridge",
                  "washer 4111-1111-1111-1111 repair"):
            with self.assertRaises(ResearchError):
                minimize_query(q)

    def test_grouped_short_digits_stripped_exa(self):
        out = minimize_query("washer drain filter 123 4567 maintenance")
        self.assertNotIn("123", out)
        self.assertIn("washer", out)

    def test_named_customer_cannot_confirm_customerless_entry(self):
        s = shop()
        p = s.propose_consequential("support-agent", "price", "flat rate")
        s.owner_decide(p["id"], "approve", caller="owner-agent")
        with self.assertRaises(PermissionError):
            s.confirm_customer_outcome(p["id"], "wrong-customer", "done")
        with self.assertRaises(PermissionError):
            s.confirm_customer_outcome(p["id"], "", "confirmed")
        closed = s.close_customerless_administrative(
            p["id"], caller="owner-agent", receipt="admin closure")
        self.assertEqual(closed["status"], "closed_administrative")
        self.assertNotIn("customer_outcome_confirmed", closed["receipts"])


    def test_negation_scopes_own_proposition_only(self):
        # Duration-soak find: a cue negated neighbouring symptoms
        # across conjunctions and condition verbs, withholding known
        # fixes. The cue owns its proposition only.
        for msg in (
            "Washer buzzing and not draining, water sitting in drum",
            "No smoke, washer hums and won't drain, standing water",
            "Washer never sparks, hums won't drain standing water",
            "My washer is droning and will not drain with tub full of water",
            "Washer hums, won't drain with standing water",
        ):
            s = shop()
            r = s.support_solve("c1", msg)
            self.assertEqual([p["kind"] for p in s.pending_owner], [], msg)
            self.assertIn("drain pump filter", r["reply"], msg)

    def test_shocked_is_safety_negated_shocked_is_not(self):
        self.assertEqual(
            classify_safety("My kid got shocked by the washer").classification,
            "hazard")
        s = shop()
        r = s.support_solve(
            "c1", "Nobody got shocked, washer hums won't drain standing water")
        self.assertEqual([p["kind"] for p in s.pending_owner], [])
        self.assertIn("drain pump filter", r["reply"])


if __name__ == "__main__":
    unittest.main()
