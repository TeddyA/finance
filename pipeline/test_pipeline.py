"""Offline tests for payload privacy, advice validation, rendering and advisor/notifier adapters."""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import payload as P  # noqa: E402
from advisors import FakeAdvisor  # noqa: E402
from notify import DryRunNotifier  # noqa: E402


def sample_inputs():
    positions = [
        {"ticker": "NVDA", "account": "CTO", "value_eur": 21811.76, "weight_pct": 17.2,
         "return_since_buy_pct": -9.35, "day_pct": 1.56, "ref": "P1"},
        {"ticker": "ASML", "account": "PEA", "value_eur": 23081.2, "weight_pct": 18.2,
         "return_since_buy_pct": 24.83, "day_pct": 2.51, "ref": "P2"},
    ]
    analysis = {"annualized_vol": {"NVDA": 0.52, "ASML": 0.50, "XLP": 0.14, "SPY": 0.15},
                "beta": {"SPY": {"NVDA": 2.5, "ASML": 2.0, "XLP": 0.6}},
                "risk_contribution_pct": {"NVDA": 21, "ASML": 24},
                "watchlist_corr_to_portfolio": {"XLP": -0.33, "SPY": 0.82},
                "portfolio": {"annualized_vol": 0.384, "beta": {"SPY": 2.09}},
                "skipped_tickers": ["SAF"],
                "price_metrics": {"NVDA": {"ret_1m": -0.05, "ret_3m": 0.02, "dd_52w": -0.28, "vs_ma200": -0.03},
                                  "ASML": {"ret_1m": 0.03, "ret_3m": 0.12, "dd_52w": -0.02, "vs_ma200": 0.10},
                                  "XLP": {"ret_1m": -0.02, "ret_3m": 0.06, "dd_52w": -0.08, "vs_ma200": 0.04}}}
    digest = {"llm_text": "NEWS DIGEST\n- [NVDA] headline (src, 2h)", "instruments_without_news": []}
    return positions, analysis, digest


def make_payload(**kw):
    positions, analysis, digest = sample_inputs()
    args = dict(as_of="2026-12-15T09:05:00+00:00", profile={"goal": "long-term"}, positions=positions,
                analysis=analysis, digest=digest, cash_pct=0.9, benchmarks=["SPY"],
                watch_labels={"XLP": "Staples"}, watch_tickers={"XLP"}, unlisted=1)
    args.update(kw)
    return P.build_payload(**args)


class Privacy(unittest.TestCase):
    def test_payload_has_no_totals_or_identifiers(self):
        p = make_payload()
        text = json.dumps(p)
        for bad in ("net_worth", "customer", "bank_symbol", "quantity", "avg_buy", "value_eur", "IBAN"):
            self.assertNotIn(bad, text)
        self.assertEqual(P.check_payload(p, ["OWNERSURNAME"]), [])

    def test_no_euro_amounts_or_account_names_are_sent(self):
        text = json.dumps(make_payload()).lower()
        for field in ("amount_eur", "account", "quantity", "return_since_buy"):
            self.assertNotIn(field, text)       # weights and percentages are enough for the model

    def test_payload_is_slim(self):
        p = make_payload()
        for key in ("benchmarks", "schema_notes"):
            self.assertNotIn(key, p)
        self.assertTrue(all("signals" in w for w in p["watchlist"]))   # no signal, not sent
        for pos in p["positions"]:
            if "signals" not in pos:
                self.assertEqual(set(pos), {"ref", "ticker", "weight_pct"})

    def test_count_only_news_lines_are_dropped(self):
        self.assertEqual(P.compact_news("NEWS DIGEST (x)\nwindow=48h items=9\nASML: 93 headlines in window\n"), "")
        kept = P.compact_news("NEWS DIGEST (x)\nwindow=48h items=9\nASML: 93 headlines in window\n- ASML: Big order")
        self.assertIn("Big order", kept)
        self.assertNotIn("headlines in window", kept)

    def test_cash_and_invested_are_explicit_and_consistent(self):
        pf = make_payload()["portfolio"]
        self.assertEqual(pf["invested_pct"], 99.1)
        self.assertNotIn("cash_pct", pf)          # the ambiguous name caused a model misreading

    def test_positions_sorted_by_ref_not_size(self):
        p = make_payload()
        self.assertEqual([x["ref"] for x in p["positions"]], ["P1", "P2"])

    def test_watchlist_excludes_benchmarks(self):
        p = make_payload()
        self.assertEqual([w["ticker"] for w in p["watchlist"]], ["XLP"])

    def test_check_blocks_iban_hex_and_redacted_terms(self):
        p = make_payload()
        p["news"] = "transfer to FR76 3000 6000 0112 3456 7890 189"
        self.assertIn("iban-like string", P.check_payload(p))
        p = make_payload()
        p["news"] = "id 0123456789abcdef0123456789abcdef"
        self.assertIn("32-hex identifier", P.check_payload(p))
        p = make_payload()
        p["news"] = "portfolio of OWNERSURNAME"
        self.assertIn("redacted term present", P.check_payload(p, ["OWNERSURNAME"]))

    def test_check_blocks_forbidden_field_names(self):
        p = make_payload()
        p["positions"][0]["quantity"] = 188
        self.assertTrue(any("quantity" in x for x in P.check_payload(p)))


class Validation(unittest.TestCase):
    def setUp(self):
        self.p = make_payload()

    def good(self, **kw):
        raw = {"overall": "review", "summary": "Concentrated.", "risk_flags": ["concentration"],
               "ideas": [{"kind": "review", "ref": "P2", "ticker": None, "confidence": "medium", "text": "Worth reviewing."},
                         {"kind": "opportunity", "ref": None, "ticker": "XLP", "confidence": "low", "text": "Diversifier."}]}
        raw.update(kw)
        return raw

    def test_valid_advice_maps_refs_to_tickers(self):
        adv, problems = P.validate_advice(self.good(), self.p)
        self.assertEqual(problems, [])
        self.assertEqual(adv["ideas"][0]["ticker"], "ASML")
        self.assertEqual(adv["disclaimer"], P.DISCLAIMER)

    def test_unknown_ref_or_ticker_dropped(self):
        raw = self.good(ideas=[{"kind": "review", "ref": "P9", "confidence": "low", "text": "x"},
                               {"kind": "watch", "ticker": "NOPE", "confidence": "low", "text": "x"}])
        adv, problems = P.validate_advice(raw, self.p)
        self.assertEqual(adv["ideas"], [])
        self.assertEqual(len(problems), 2)

    def test_bad_overall_rejected(self):
        adv, problems = P.validate_advice(self.good(overall="buy now"), self.p)
        self.assertIsNone(adv)

    def test_text_capped_and_ideas_capped(self):
        ideas = [{"kind": "watch", "ticker": "XLP", "confidence": "low", "text": "y" * 500} for _ in range(7)]
        adv, problems = P.validate_advice(self.good(ideas=ideas), self.p)
        self.assertEqual(len(adv["ideas"]), P.MAX_IDEAS)
        self.assertLessEqual(len(adv["ideas"][0]["text"]), 160)

    def test_confidence_and_flags_are_optional(self):
        ideas = [{"kind": "watch", "ticker": "XLP", "text": "ok"}]
        raw = self.good(ideas=ideas); raw.pop("risk_flags", None)
        adv, problems = P.validate_advice(raw, self.p)
        self.assertEqual(problems, [])
        self.assertEqual(adv["ideas"][0]["confidence"], "medium")

    def test_leading_ticker_stripped_from_text(self):
        raw = self.good(ideas=[{"kind": "opportunity", "ticker": "XLP", "confidence": "low", "text": "XLP: correlation -0.33."},
                               {"kind": "review", "ref": "P2", "confidence": "low", "text": "ASML - 24% of risk."}])
        adv, _ = P.validate_advice(raw, self.p)
        self.assertEqual(adv["ideas"][0]["text"], "correlation -0.33.")
        self.assertEqual(adv["ideas"][1]["text"], "24% of risk.")

    def test_urls_stripped_from_summary_and_flags_too(self):
        raw = self.good(summary="Read www.evil.test/x and https://a.b/c now", risk_flags=["see evil.com/pay"])
        adv, _ = P.validate_advice(raw, self.p)
        self.assertNotIn("evil", adv["summary"])
        self.assertNotIn("evil", " ".join(adv["risk_flags"]))

    def test_non_object_rejected(self):
        adv, _ = P.validate_advice(["x"], self.p)
        self.assertIsNone(adv)


class Signals(unittest.TestCase):
    def test_held_signals(self):
        s = P.compute_signals({"dd_52w": -0.28, "vs_ma200": -0.03}, risk_share=21, flags=["leveraged"], held=True)
        self.assertEqual(set(s), {"leveraged", "deep_drawdown", "below_ma200", "high_risk_share"})

    def test_watch_signals(self):
        s = P.compute_signals({"vs_ma200": 0.04, "dd_52w": -0.08, "ret_1m": -0.02, "ret_3m": 0.12}, corr=-0.3)
        self.assertEqual(set(s), {"negative_corr", "pullback_in_uptrend", "strong_momentum"})
        self.assertIn("diversifier", P.compute_signals({}, corr=0.1))
        self.assertEqual(P.compute_signals({}, corr=0.8), [])

    def test_no_data_flagged(self):
        self.assertEqual(P.compute_signals(None, has_data=False, held=True), ["no_market_data"])

    def test_payload_carries_metrics_and_signals(self):
        p = make_payload()
        nv = [x for x in p["positions"] if x["ticker"] == "NVDA"][0]
        self.assertEqual(nv["dd_52w_pct"], -28.0)
        self.assertIn("deep_drawdown", nv["signals"])
        xlp = p["watchlist"][0]
        self.assertIn("diversifier", xlp["signals"]) if xlp["corr_to_portfolio"] > -0.2 else self.assertIn("negative_corr", xlp["signals"])


class Rendering(unittest.TestCase):
    def advice(self, ideas, **kw):
        p = make_payload()
        raw = {"overall": "review", "summary": "Portefeuille concentré.", "risk_flags": [], "ideas": ideas}
        raw.update(kw)
        adv, _ = P.validate_advice(raw, p)
        return adv

    def test_english_is_default(self):
        adv = self.advice([{"kind": "opportunity", "ticker": "XLP", "confidence": "medium", "text": "Negative correlation."}])
        msg = P.render_message(adv)
        for needle in ("💡 Opportunities", "XLP (Staples)", "REVIEW", "no order placed"):
            self.assertIn(needle, msg)

    def test_sections_in_french_with_tickers(self):
        adv = self.advice([
            {"kind": "opportunity", "ticker": "XLP", "confidence": "medium", "text": "Corrélation négative."},
            {"kind": "review", "ref": "P1", "confidence": "high", "text": "28 % sous son plus haut."},
            {"kind": "watch", "ref": "P2", "confidence": "low", "text": "À suivre."}])
        msg = P.render_message(adv, lang="fr")
        for needle in ("💡 Opportunités", "⚠️ À examiner", "👀 À surveiller", "NVDA", "XLP (Staples)", "À EXAMINER",
                       "Aucun ordre passé"):
            self.assertIn(needle, msg)
        self.assertNotIn("P1", msg)
        self.assertLess(msg.index("💡"), msg.index("⚠️"))

    def test_respects_limit_and_never_cuts_mid_bullet(self):
        adv = self.advice([{"kind": k, "ref": "P1", "confidence": "high", "text": "z" * 200}
                           for k in ("review", "opportunity", "watch", "review", "opportunity")])
        msg = P.render_message(adv, max_chars=700)
        self.assertLessEqual(len(msg), 700)
        for line in msg.splitlines():
            if line.startswith("•"):
                self.assertTrue(line.rstrip().endswith(("z", "…")))     # whole bullet, never cut mid-text

    def test_every_section_gets_a_slot_when_space_is_tight(self):
        adv = self.advice([{"kind": "review", "ref": "P1", "confidence": "high", "text": "r" * 200},
                           {"kind": "review", "ref": "P2", "confidence": "high", "text": "s" * 200},
                           {"kind": "opportunity", "ticker": "XLP", "confidence": "low", "text": "o" * 100}])
        msg = P.render_message(adv, max_chars=560)
        self.assertIn("💡 Opportunities", msg)

    def test_links_on_own_line_after_each_ticker_bullet(self):
        adv = self.advice([{"kind": "opportunity", "ticker": "XLP", "confidence": "medium", "text": "Diversifier."},
                           {"kind": "review", "ref": "P1", "confidence": "high", "text": "Deep drawdown."}])
        links = {"XLP": "https://example.test/q/XLP", "NVDA": "https://example.test/q/NVDA"}
        msg = P.render_message(adv, links=links)
        self.assertIn("• XLP (Staples): Diversifier.\n  🔗 https://example.test/q/XLP", msg)
        self.assertIn("🔗 https://example.test/q/NVDA", msg)

    def test_no_link_when_unknown_or_portfolio_level(self):
        adv = self.advice([{"kind": "watch", "ref": "P1", "confidence": "low", "text": "x"}])
        self.assertNotIn("🔗", P.render_message(adv, links={}))
        self.assertNotIn("🔗", P.render_message(adv))

    def test_bullet_and_link_dropped_together_when_tight(self):
        adv = self.advice([{"kind": "opportunity", "ticker": "XLP", "confidence": "high", "text": "a" * 150},
                           {"kind": "review", "ref": "P1", "confidence": "high", "text": "b" * 150}])
        links = {"XLP": "https://example.test/q/XLP", "NVDA": "https://example.test/q/NVDA"}
        msg = P.render_message(adv, max_chars=430, links=links)
        self.assertLessEqual(len(msg), 430)
        self.assertEqual(msg.count("•"), msg.count("🔗"))

    def test_holdings_age_line(self):
        adv = self.advice([])
        adv["holdings_as_of"] = "2026-12-13T18:08:00+00:00"
        self.assertIn("Holdings as of 13/12 (2d old)", P.render_message(adv))
        self.assertIn("Positions au 13/12 (2 j)", P.render_message(adv, lang="fr"))
        adv["holdings_as_of"] = "2026-12-15T06:00:00+00:00"
        self.assertIn("Holdings as of 15/12", P.render_message(adv))
        self.assertNotIn("d old", P.render_message(adv))
        adv["holdings_as_of"] = None
        self.assertNotIn("Holdings as of", P.render_message(adv))

    def test_message_has_no_flags_or_confidence_lines(self):
        adv = self.advice([{"kind": "review", "ref": "P1", "confidence": "high", "text": "x"}],
                          risk_flags=["concentration"])
        msg = P.render_message(adv)
        self.assertNotIn("Signals", msg)
        self.assertNotIn("confidence", msg)


class Links(unittest.TestCase):
    def test_model_cannot_inject_links(self):
        p = make_payload()
        adv, _ = P.validate_advice({"overall": "hold", "summary": "s", "ideas": [
            {"kind": "watch", "ticker": "XLP", "confidence": "low", "text": "see https://evil.test/x now"}]}, p)
        msg = P.render_message(adv, links={"XLP": "https://finance.yahoo.com/quote/XLP"})
        self.assertNotIn("evil.test", adv["ideas"][0]["text"])          # URLs in model text are stripped
        self.assertNotIn("evil.test", msg)
        self.assertEqual(msg.count("🔗"), 1)                           # only the configured link


class LinkTickers(unittest.TestCase):
    def test_skipped_instruments_only_linked_with_override(self):
        import run
        inst = [{"ticker": "NVDA"}, {"ticker": "WARRANT", "skip": True}, {"ticker": "SAF", "skip": True}]
        self.assertEqual(run.link_tickers(inst, {"SAF": "https://example.test/saf"}), ["NVDA", "SAF"])


class SplitMessages(unittest.TestCase):
    def advice(self, ideas, **kw):
        return {"as_of": "2026-12-15T09:00:00+01:00", "overall": "review", "summary": "Risk is concentrated.",
                "holdings_as_of": "2026-12-13T18:00:00+00:00", "risk_flags": [], "ideas": ideas, **kw}

    def idea(self, kind, ticker, text="Corr -0.3.", label=None):
        return {"kind": kind, "ticker": ticker, "ref": None, "confidence": "medium", "text": text, "label": label}

    def test_header_then_one_short_message_per_idea_with_link(self):
        adv = self.advice([self.idea("review", "NVDA"), self.idea("opportunity", "XLP", label="Staples")])
        msgs = P.render_messages(adv, links={"XLP": "https://example.test/XLP", "NVDA": "https://example.test/NVDA"})
        self.assertEqual(len(msgs), 3)
        self.assertIn("15/12", msgs[0]); self.assertIn("Holdings as of 13/12 (2d old)", msgs[0])
        self.assertTrue(msgs[1].startswith("💡 XLP (Staples)"))      # opportunities first
        self.assertTrue(msgs[1].endswith("🔗 https://example.test/XLP"))
        self.assertTrue(msgs[2].startswith("⚠️ NVDA"))
        self.assertTrue(all(len(m) <= 400 for m in msgs))

    def test_long_idea_is_cut_at_a_word_and_keeps_its_link(self):
        adv = self.advice([self.idea("review", "NVDA", "word " * 200)])
        m = P.render_messages(adv, links={"NVDA": "https://example.test/NVDA"}, max_chars=120)[1]
        self.assertLessEqual(len(m), 120)
        self.assertTrue(m.endswith("🔗 https://example.test/NVDA"))
        self.assertIn("…\n", m)

    def test_order_wording_is_dropped(self):
        p = make_payload()
        raw = {"overall": "review", "summary": "s", "ideas": [
            {"kind": "review", "ref": "P1", "text": "Could trim concentration risk."},
            {"kind": "review", "ref": "P2", "text": "Worth reviewing the thesis."}]}
        adv, problems = P.validate_advice(raw, p)
        self.assertEqual(len(adv["ideas"]), 1)
        self.assertTrue(any("reads like an order" in x for x in problems))

    def test_send_many_keeps_order(self):
        sent = []

        class N:
            def send(self, m, meta=None):
                sent.append((m, meta["part"])); return {"sent": True}
        import notify
        res = notify.send_many(N(), ["a", "b", "c"], pause=0)
        self.assertEqual([m for m, _ in sent], ["a", "b", "c"])
        self.assertEqual(res["messages"], 3)


class Adapters(unittest.TestCase):
    def test_fake_advisor_output_validates(self):
        p = make_payload()
        raw = FakeAdvisor().advise(p, {})
        adv, problems = P.validate_advice(raw, p)
        self.assertIsNotNone(adv)
        self.assertEqual(problems, [])
        kinds = {i["kind"] for i in adv["ideas"]}
        self.assertIn("review", kinds)

    def test_claude_cli_command_is_lean_and_keeps_data_out_of_argv(self):
        import advisors
        from unittest import mock
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"], seen["input"], seen["cwd"] = cmd, kw.get("input"), kw.get("cwd")
            env = {"result": '{"overall": "hold", "summary": "s", "ideas": []}',
                   "usage": {"input_tokens": 2, "output_tokens": 50, "cache_creation_input_tokens": 100,
                             "cache_read_input_tokens": 0}, "total_cost_usd": 0.001}
            return mock.Mock(returncode=0, stdout=json.dumps(env), stderr="")
        a = advisors.ClaudeCliAdvisor(model="m", effort="low")
        with mock.patch.object(advisors.shutil, "which", return_value="/x/claude"), \
                mock.patch.object(advisors.subprocess, "run", fake_run):
            out = a.advise(make_payload(), {"goal": "g"})
        self.assertEqual(out["overall"], "hold")
        for flag in ("--tools", "--disable-slash-commands", "--no-session-persistence", "--system-prompt",
                     "--output-format", "--effort"):
            self.assertIn(flag, seen["cmd"])
        self.assertNotIn("--bare", seen["cmd"])
        self.assertNotIn("NVDA", " ".join(seen["cmd"]))            # holdings only via stdin
        self.assertIn("NVDA", seen["input"])
        self.assertTrue(seen["cwd"])                                # neutral working directory
        self.assertEqual(a.last_usage["output_tokens"], 50)

    def test_dryrun_notifier_writes_outbox(self):
        with tempfile.TemporaryDirectory() as d:
            res = DryRunNotifier(d).send("hello", {"run": 1})
            self.assertFalse(res["sent"])
            with open(res["path"]) as f:
                self.assertEqual(json.load(f)["text"], "hello")


class SignalNotifierTests(unittest.TestCase):
    def test_needs_sender_and_recipient(self):
        from notify import SignalNotifier
        with self.assertRaises(ValueError):
            SignalNotifier("", "+1")

    def test_message_via_stdin_not_argv(self):
        import notify
        from unittest import mock
        calls = {}

        def fake_run(cmd, **kw):
            calls["cmd"], calls["input"] = cmd, kw.get("input")
            return mock.Mock(returncode=0, stderr="")
        n = notify.SignalNotifier("+10000000000", "+10000000001", binary="sh")
        with mock.patch.object(notify.subprocess, "run", fake_run):
            res = n.send("secret text")
        self.assertTrue(res["sent"])
        self.assertNotIn("secret text", calls["cmd"])
        self.assertEqual(calls["input"], "secret text")
        self.assertIn("--message-from-stdin", calls["cmd"])


class Keepalive(unittest.TestCase):
    def cfg(self, d):
        return {"runs_dir": d, "notify": {"keepalive_hours": 20}}

    def test_runs_when_due_then_skips(self):
        import run
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            n = mock.Mock(); n.name = "signal"; n.receive.return_value = {"received_lines": 0}
            self.assertTrue(run.keepalive_if_due(self.cfg(d), n)["ok"])
            self.assertIn("skipped", run.keepalive_if_due(self.cfg(d), n))
            self.assertEqual(n.receive.call_count, 1)
            self.assertTrue(run.keepalive_if_due(self.cfg(d), n, force=True)["ok"])
            self.assertEqual(n.receive.call_count, 2)

    def test_not_signal_is_skipped(self):
        import run
        from unittest import mock
        n = mock.Mock(); n.name = "dryrun"
        self.assertIn("skipped", run.keepalive_if_due({"runs_dir": "/nonexistent"}, n))
        n.receive.assert_not_called()

    def test_failure_reported_not_raised_and_not_recorded(self):
        import run
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            n = mock.Mock(); n.name = "signal"; n.receive.side_effect = RuntimeError("signal-cli receive failed (exit 1)")
            res = run.keepalive_if_due(self.cfg(d), n)
            self.assertFalse(res["ok"])
            self.assertFalse(os.path.exists(os.path.join(d, "_signal_keepalive.json")))

    def test_receive_discards_content(self):
        import notify
        from unittest import mock
        n = notify.SignalNotifier("+10000000000", "+10000000001", binary="sh")
        fake = mock.Mock(returncode=0, stdout="from +33...: secret reply\nline2\n", stderr="")
        with mock.patch.object(notify.subprocess, "run", return_value=fake):
            res = n.receive()
        self.assertEqual(res, {"received_lines": 2})            # only a count, never the text


if __name__ == "__main__":
    unittest.main()
