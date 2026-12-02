"""Event & news radar."""
import json
import math
import tempfile
import unittest
from datetime import datetime, timezone

from crypto_agent.brain.hippocampus import Hippocampus
from crypto_agent.config import Config
from crypto_agent.radar import (CALENDAR_URL, FEEDS, NewsScorer, Radar, event_block,
                                parse_calendar, parse_feed)

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>SEC approves spot ETF</title><pubDate>Fri, 27 Nov 2026 14:00:00 GMT</pubDate></item>
<item><title>Exchange &amp; hack drains funds</title><pubDate>Fri, 27 Nov 2026 15:00:00 GMT</pubDate></item>
<item><title></title></item>
</channel></rss>"""

CAL = json.dumps([
    {"title": "FOMC Statement", "country": "USD", "date": "2026-12-09T14:00:00-05:00", "impact": "High"},
    {"title": "German PMI", "country": "EUR", "date": "2026-12-09T03:30:00-05:00", "impact": "High"},
    {"title": "Retail Sales", "country": "USD", "date": "2026-12-09T08:30:00-05:00", "impact": "Low"},
])

TINY_MODEL = {
    "kind": "tfidf_lr", "ngram": [1, 2], "token_pattern": r"(?u)\b[\w$%.-]{2,}\b",
    "sublinear_tf": True, "intercept": -2.0,
    "terms": {"hack": [2.0, 3.0], "etf": [1.5, 1.0], "drains": [2.0, 1.0], "hack drains": [3.0, 2.0]},
    "block_logit": 1.0, "caution_logit": 0.0,
}


def ms(iso):
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


class TestParsing(unittest.TestCase):
    def test_feed_parses_titles_and_dates_and_skips_empty(self):
        items = parse_feed(RSS, "x")
        self.assertEqual([i["title"] for i in items], ["SEC approves spot ETF", "Exchange & hack drains funds"])
        self.assertEqual(items[0]["ts"], ms("2026-11-27T14:00:00+00:00"))

    def test_malformed_and_entity_bombs_return_nothing(self):
        self.assertEqual(parse_feed("<rss><broken", "x"), [])
        self.assertEqual(parse_feed('<!DOCTYPE x [<!ENTITY a "aaaa">]><rss/>', "x"), [])

    def test_calendar_window_only_blocks_high_impact_listed_countries(self):
        events = parse_calendar(CAL)
        fomc = ms("2026-12-09T19:00:00+00:00")
        self.assertIsNotNone(event_block(events, fomc - 20 * 60_000, 30, 60, ["USD"]))
        self.assertIsNotNone(event_block(events, fomc + 59 * 60_000, 30, 60, ["USD"]))
        self.assertIsNone(event_block(events, fomc - 31 * 60_000, 30, 60, ["USD"]))
        # EUR high impact ignored when only USD matters; low impact never blocks
        self.assertIsNone(event_block(events, ms("2026-12-09T08:30:00+00:00"), 30, 60, ["USD"]))
        self.assertIsNone(event_block(events, ms("2026-12-09T13:30:00+00:00"), 30, 60, ["USD"]))


class TestScorer(unittest.TestCase):
    def test_tfidf_logit_by_hand(self):
        s = NewsScorer(TINY_MODEL)
        # "hack drains funds": grams hack, drains, funds, hack drains, drains funds
        w = {"hack": 2.0, "drains": 2.0, "hack drains": 3.0}
        norm = math.sqrt(sum(v * v for v in w.values()))
        expect = -2.0 + (2.0 * 3.0 + 2.0 * 1.0 + 3.0 * 2.0) / norm
        self.assertAlmostEqual(s.logit("Hack drains funds"), expect, places=9)
        self.assertAlmostEqual(s.logit("nothing relevant"), -2.0)

    def test_matches_sklearn_exactly_when_available(self):
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            from sklearn.linear_model import LogisticRegression
        except ImportError:
            self.skipTest("sklearn not installed")
        docs = ["bitcoin hack drains exchange", "etf approved by sec", "price flat today",
                "massive hack on bridge", "sec delays etf decision", "quiet weekend markets"] * 5
        y = [1, 1, 0, 1, 1, 0] * 5
        tf = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, token_pattern=TINY_MODEL["token_pattern"])
        X = tf.fit_transform(docs)
        lr = LogisticRegression().fit(X, y)
        spec = dict(TINY_MODEL, intercept=float(lr.intercept_[0]),
                    terms={k: [float(tf.idf_[i]), float(lr.coef_[0][i])] for k, i in tf.vocabulary_.items()})
        s = NewsScorer(spec)
        for d in ["new hack drains bridge", "etf decision by sec today", "unseen words only"]:
            self.assertAlmostEqual(s.logit(d), float(lr.decision_function(tf.transform([d]))[0]), places=9)


class TestRadar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Hippocampus(f"{self.tmp.name}/b1.sqlite3")
        model = f"{self.tmp.name}/news.json"
        with open(model, "w") as fh:
            json.dump(TINY_MODEL, fh)
        self.cfg = Config(data_dir=self.tmp.name, radar_enabled=True, news_model_path=model)
        self.pages = {CALENDAR_URL: CAL, **{u: RSS for u in FEEDS.values()}}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def fetch(self, url):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    def test_event_window_blocks_and_headline_risk_blocks(self):
        r = Radar(self.cfg, self.store, fetch=self.fetch)
        r.refresh(now=ms("2026-11-27T15:10:00+00:00") / 1000)
        view = r.assess(ms("2026-11-27T15:10:00+00:00"))
        self.assertIn("headline risk", view.block)       # the hack headline
        self.assertEqual(view.headlines[0]["title"], "Exchange & hack drains funds")
        fomc = r.assess(ms("2026-12-09T18:45:00+00:00"))
        self.assertIn("FOMC", fomc.block)

    def test_fail_open_when_feeds_are_down(self):
        self.pages = {k: ConnectionError("down") for k in self.pages}
        r = Radar(self.cfg, self.store, fetch=self.fetch)
        r.refresh(now=1_800_000_000)
        view = r.assess(1_800_000_000_000)
        self.assertIsNone(view.block)
        self.assertTrue(view.blind)

    def test_state_survives_restart(self):
        r = Radar(self.cfg, self.store, fetch=self.fetch)
        r.refresh(now=ms("2026-11-27T15:10:00+00:00") / 1000)
        again = Radar(self.cfg, self.store, fetch=lambda u: (_ for _ in ()).throw(AssertionError("no refetch")))
        self.assertEqual(len(again.headlines), 2)
        self.assertEqual(len(again.events), 3)

    def test_calendar_only_mode_without_news_model(self):
        cfg = Config(data_dir=self.tmp.name, radar_enabled=True)
        r = Radar(cfg, self.store, fetch=self.fetch)
        r.refresh(now=1_800_000_000)
        self.assertIsNone(r.scorer)
        self.assertEqual(r.assess(ms("2026-11-27T15:10:00+00:00")).headlines, [])


if __name__ == "__main__":
    unittest.main()


class TestAgentUsesRadar(unittest.TestCase):
    def test_block_vetoes_and_caution_halves_size(self):
        from crypto_agent.agent import TradingAgent
        from crypto_agent.core.types import Signal
        from crypto_agent.radar import RadarView
        from crypto_agent.strategy import rules
        from tests.test_overnight_fixes import gbm
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=tmp, evolve_every_steps=0, consolidate_every_steps=0,
                         population_size=6, elite_count=2)
            agent = TradingAgent(cfg)
            try:
                genome = agent.champion
                candles = gbm(600, 0.01, seed=1)
                frame = rules.compute_frame(genome, candles)
                sig = Signal(1, 0.9, "long test", {"score": 0.9}, "uptrend_mid_vol")

                class Stub:
                    def __init__(self, view): self.view = view
                    def assess(self, now_ms=None): return self.view
                    def refresh(self, now=None): pass

                agent.radar = Stub(RadarView(block="USD FOMC Statement at 19:00 UTC"))
                res = agent._consider_entry(cfg.symbol, genome, frame, len(candles) - 1, sig, 10_000.0)
                self.assertEqual(res.action, "veto:radar")

                seen = {}
                real = agent.risk.check_entry
                def spy(**kw):
                    seen.update(kw)
                    return real(**kw)
                agent.risk.check_entry = spy
                agent.radar = Stub(RadarView(size_mult=0.5))
                agent._consider_entry(cfg.symbol, genome, frame, len(candles) - 1, sig, 10_000.0)
                bias_mult = agent.brain.advice(cfg.symbol, sig).size_mult
                self.assertAlmostEqual(seen["size_mult"], bias_mult * 0.5)
            finally:
                agent.close()
