import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main_street import LocalDevStore, Shop, load_seed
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
        closed = s.confirm_customer_outcome(p["id"], "", "confirmed")
        self.assertEqual(closed["status"], "closed")


if __name__ == "__main__":
    unittest.main()
