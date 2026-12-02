"""Mission Control: aggregation over agent folders and the kill endpoint's guards."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from crypto_agent.agent import TradingAgent
from crypto_agent.config import Config
from crypto_agent.mission_control import _is_local, make_handler, runs_state
from http.server import ThreadingHTTPServer


class TestMissionControl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        for name in ("1h", "4h_mf"):
            d = cls.root / name
            d.mkdir()
            cfg = {"timeframe": "1h", "start_cash": 100.0, "min_notional": 1.0,
                   "metafilter_path": "x" if name.endswith("_mf") else ""}
            (d / "config.json").write_text(json.dumps(cfg))
            c = Config(data_dir=str(d / "data"), start_cash=100.0, min_notional=1.0,
                       population_size=6, elite_count=2, evolve_every_steps=0,
                       consolidate_every_steps=0, history_bars=600, oos_bars=200)
            agent = TradingAgent(c)
            agent.brain.b1.record_equity(1_000, 100.0, 100.0, 0.0)
            agent.brain.b1.record_equity(2_000, 90.0, 90.0, 0.0)
            agent.brain.b1.set_state("paper.resets", 1)
            agent.brain.b1.set_state("paper.reset_log", [{"ts": 1500, "equity": 70.0, "reason": "dd"}])
            agent.close()
        (cls.root / "not_an_agent.txt").write_text("x")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.root))
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def req(self, path, method="GET", headers=None):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                   headers=headers or {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_state_counts_busts_in_lifetime_return(self):
        s = runs_state(self.root)
        names = [a["name"] for a in s["agents"]]
        self.assertEqual(names, ["1h", "4h_mf"])
        a = s["agents"][0]
        self.assertAlmostEqual(a["equity"], 90.0)
        # -10 on the current book plus the 30 lost in the one bust
        self.assertAlmostEqual(a["lifetime_pnl"], -40.0)
        self.assertAlmostEqual(a["return_pct"], -0.40)
        self.assertTrue(s["agents"][1]["metafilter"])

    def test_page_and_api_served_locally(self):
        code, body = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Mission Control", body)
        code, body = self.req("/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["agents"]), 2)

    def test_kill_guards(self):
        h = {"X-Mission-Control": "1"}
        self.assertEqual(self.req("/api/kill?agent=1h", "POST")[0], 403)              # no header
        self.assertEqual(self.req("/api/kill?agent=1h", "POST",
                                  {**h, "Origin": "http://evil.example"})[0], 403)   # foreign origin
        self.assertEqual(self.req("/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("/api/kill?agent=..", "POST", h)[0], 400)           # traversal
        self.assertEqual(self.req("/api/kill?agent=nope", "POST", h)[0], 400)
        self.assertEqual(self.req("/api/kill?agent=4h_mf", "POST", h)[0], 200)
        self.assertTrue((self.root / "4h_mf" / "data" / "KILL").exists())
        self.assertEqual(runs_state(self.root)["agents"][1]["status"], "killed")

    def test_is_local(self):
        for ok in ("127.0.0.1:8899", "localhost", "http://localhost:8899", "[::1]:80"):
            self.assertTrue(_is_local(ok), ok)
        for bad in ("evil.com", "127.0.0.1.evil.com", "http://localhost.evil.com"):
            self.assertFalse(_is_local(bad), bad)


if __name__ == "__main__":
    unittest.main()


class TestHeartbeat(unittest.TestCase):
    def test_hourly_agent_with_fresh_heartbeat_is_alive(self):
        import time as _t
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "1h"
            d.mkdir()
            (d / "config.json").write_text(json.dumps({"timeframe": "1h", "start_cash": 100.0}))
            c = Config(data_dir=str(d / "data"), population_size=6, elite_count=2,
                       evolve_every_steps=0, consolidate_every_steps=0)
            agent = TradingAgent(c)
            now = int(_t.time() * 1000)
            agent.brain.b1.record_equity(now - 2 * 3600_000, 100.0, 100.0, 0.0)  # bar time: 2h old
            agent.brain.b1.set_state("agent.heartbeat", now - 30_000)
            agent.close()
            from crypto_agent.mission_control import agent_state
            self.assertEqual(agent_state(d, now)["status"], "alive")
            self.assertEqual(agent_state(d, now + 20 * 60_000)["status"], "silent")

    def test_cycle_writes_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = TradingAgent(Config(data_dir=tmp, population_size=6, elite_count=2,
                                        evolve_every_steps=0, consolidate_every_steps=0,
                                        history_bars=600, oos_bars=200))
            try:
                agent.cycle()
                self.assertIsNotNone(agent.brain.b1.get_state("agent.heartbeat"))
            finally:
                agent.close()


class TestConnectionsClosed(unittest.TestCase):
    def test_read_only_connection_is_closed_after_use(self):
        import sqlite3
        from crypto_agent.mission_control import _ro
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "x.sqlite3"
            sqlite3.connect(db).close()
            with _ro(db) as conn:
                conn.execute("select 1")
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("select 1")
