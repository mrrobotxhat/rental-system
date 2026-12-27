import unittest
from money import DayPlan, Shift, settle


class SettlementTests(unittest.TestCase):
    def test_flat_day_multiple_shifts(self):
        day = "2026-12-01"
        result = settle(
            [Shift("A", day, app=500000), Shift("A", day, app=700000, outside=200000)],
            {day: DayPlan(day, "flat", 600000, "A")}, [], [], {},
        )["A"]
        self.assertEqual(result.owner_share, 700000)
        self.assertEqual(result.driver_share, 700000)
        self.assertEqual(result.flat_total, 600000)
        self.assertEqual(result.owner_receivable, 1300000)
        self.assertEqual(result.driver_net, 100000)

    def test_flat_fee_assigned_driver(self):
        day = "2026-12-01"
        result = settle([Shift("A", day, app=100), Shift("B", day, app=200)],
                        {day: DayPlan(day, "flat", 60, "B")}, [], [], {})
        self.assertEqual(result["A"].flat_total, 0)
        self.assertEqual(result["B"].flat_total, 60)

    def test_odd_revenue_conserved(self):
        result = settle([Shift("A", "2026-12-01", app=101)], {}, [], [], {})["A"]
        self.assertEqual(result.owner_share, 50)
        self.assertEqual(result.driver_share, 51)

    def test_payment_does_not_reduce_earnings_twice(self):
        result = settle([Shift("A", "2026-12-01", app=100)], {}, [], [], {"A": 50})["A"]
        self.assertEqual(result.owner_receivable, 0)
        self.assertEqual(result.driver_net, 50)


if __name__ == "__main__":
    unittest.main()
