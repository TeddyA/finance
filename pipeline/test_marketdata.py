"""Offline tests for marketdata.py. Synthetic data only, no network, no real holdings."""
import io
import json
import math
import os
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(__file__))
import marketdata as m  # noqa: E402


def series(seed, n=200, drift=0.0003, vol=0.01, base=None):
    rnd = random.Random(seed)
    p, out = 100.0, []
    for i in range(n):
        p *= math.exp(drift + rnd.gauss(0, vol) + (base[i] if base else 0))
        out.append([f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", p])
    return out


def market_shocks(n=200, seed=1):
    rnd = random.Random(seed)
    return [rnd.gauss(0, 0.01) for _ in range(n)]


def run(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = m.main(argv)
    return code, json.loads(buf.getvalue())


class Analytics(unittest.TestCase):
    def test_returns(self):
        r = m.to_returns([["d1", 100], ["d2", 110], ["d3", 99]])
        self.assertAlmostEqual(r["d2"], math.log(1.1))
        self.assertEqual(set(r), {"d2", "d3"})

    def test_beta_and_correlation(self):
        shocks = market_shocks()
        mk = m.to_returns(series(1, base=shocks, vol=0.0, drift=0))
        hi = m.to_returns(series(2, base=[2 * s for s in shocks], vol=0.0, drift=0))  # beta 2
        lo = m.to_returns(series(3, base=shocks, vol=0.02, drift=0))
        res = m.analyze_returns({"MKT": mk, "HI": hi, "LO": lo}, {"HI": 1, "LO": 1}, ["MKT"], min_obs=50)
        self.assertAlmostEqual(res["beta"]["MKT"]["HI"], 2.0, places=2)
        self.assertGreater(res["correlation"]["MKT"]["HI"], 0.99)
        self.assertLess(res["correlation"]["MKT"]["LO"], res["correlation"]["MKT"]["HI"])

    def test_risk_contribution_sums_to_100(self):
        shocks = market_shocks()
        rets = {n: m.to_returns(series(i, base=shocks)) for i, n in enumerate("ABC")}
        res = m.analyze_returns(rets, {"A": 5, "B": 3, "C": 2}, [], min_obs=50)
        self.assertAlmostEqual(sum(res["risk_contribution_pct"].values()), 100.0, delta=0.5)

    def test_too_few_observations(self):
        rets = {"A": m.to_returns(series(1, n=20)), "B": m.to_returns(series(2, n=20))}
        with self.assertRaises(m.ToolError) as c:
            m.analyze_returns(rets, {}, [], min_obs=60)
        self.assertEqual(c.exception.code, "DATA")

    def test_eur_conversion_drops_missing_fx_days(self):
        out = m.to_eur([["d1", 110], ["d2", 120]], [["d1", 1.1]])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "d1")
        self.assertAlmostEqual(out[0][1], 100.0)


class PriceMetrics(unittest.TestCase):
    def test_trend_metrics(self):
        bars = [[f"d{i}", 100 + i] for i in range(260)]          # steady uptrend
        m_ = m.price_metrics(bars)
        self.assertGreater(m_["ret_3m"], 0)
        self.assertGreater(m_["vs_ma200"], 0)
        self.assertEqual(m_["dd_52w"], 0.0)                      # at the high

    def test_drawdown_and_short_series(self):
        bars = [[f"d{i}", 200 if i < 100 else 150] for i in range(260)]
        self.assertAlmostEqual(m.price_metrics(bars)["dd_52w"], -0.25, places=3)
        self.assertEqual(m.price_metrics([["d", 1]] * 10), {})


class Limiter(unittest.TestCase):
    def test_daily_cap(self):
        with tempfile.TemporaryDirectory() as d:
            lim = m.Limiter(d, per_minute=8, daily_cap=2)
            lim.acquire(); lim.acquire()
            with self.assertRaises(m.ToolError) as c:
                lim.acquire()
            self.assertEqual(c.exception.code, "DAILY_BUDGET")
            self.assertEqual(lim.status()["calls_today"], 2)

    def test_state_is_shared_between_instances(self):
        with tempfile.TemporaryDirectory() as d:
            m.Limiter(d, 8, 100).acquire()
            self.assertEqual(m.Limiter(d, 8, 100).status()["calls_last_minute"], 1)


class Cli(unittest.TestCase):
    def test_describe_is_machine_readable(self):
        code, out = run(["describe"])
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        names = {c["name"] for c in out["data"]["commands"]}
        self.assertEqual(names, set(m.COMMANDS))

    def test_fetch_dry_run_makes_no_calls_and_no_key_needed(self):
        with tempfile.TemporaryDirectory() as d:
            inst = os.path.join(d, "i.json")
            with open(inst, "w") as f:
                json.dump({"instruments": [{"bank_symbol": "X", "ticker": "AAA", "currency": "USD"}],
                           "benchmarks": [{"ticker": "BBB", "currency": "USD"}]}, f)
            code, out = run(["fetch", "--instruments", inst, "--cache", d, "--dry-run"])
            self.assertEqual(code, 0)
            self.assertEqual(out["data"]["calls"], 3)  # AAA, BBB, EUR/USD
            self.assertEqual(out["data"]["limiter"]["calls_today"], 0)

    def test_errors_are_json_with_codes(self):
        code, out = run(["analyze", "--instruments", "/nonexistent.json"])
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "FILE")

    def test_per_minute_above_provider_limit_rejected(self):
        code, out = run(["budget", "--per-minute", "9"])
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])


if __name__ == "__main__":
    unittest.main()
