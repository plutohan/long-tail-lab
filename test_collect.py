#!/usr/bin/env python3
"""Offline tests for collect.py: a fake network and a fake clock, no real API calls, no experiment data."""
import json, os, shutil, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as C

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


def pool(i, created_iso="2026-12-10T00:00:00Z", reserve="50000", price="0.001"):
    return {"attributes": {"address": f"POOL{i}", "base_token_price_usd": price, "reserve_in_usd": reserve,
                           "pool_created_at": created_iso},
            "relationships": {"base_token": {"data": {"id": f"solana_MINT{i}"}}}}


def token(i):
    return {"id": f"solana_MINT{i}", "type": "token", "attributes": {"address": f"MINT{i}", "symbol": f"T{i}", "decimals": 6}}


class FakeNet:
    """Two pools per list page. Sell quotes follow a per-mint script of 'ok:<usdc>', 'noroute' or 'error'."""

    def __init__(self, clock, sell_script=None, n_trades=5, trade_age_s=600):
        self.clock, self.calls = clock, []
        self.sell_script = sell_script or {}
        self.n_trades, self.trade_age_s = n_trades, trade_age_s

    def get(self, url):
        self.calls.append(url)
        if url.startswith(C.JUP):
            q = dict(p.split("=") for p in url.split("?")[1].split("&"))
            if q["inputMint"] == C.USDC:  # E2 buy
                return 200, {"outAmount": "20000000"}, None
            script = self.sell_script.get(q["inputMint"], ["ok:900"])
            step = script.pop(0) if len(script) > 1 else script[0]
            if step.startswith("ok:"):
                return 200, {"outAmount": str(int(float(step[3:]) * 1e6)), "priceImpactPct": "0.05"}, None
            if step == "noroute":
                return 400, {"error": "No routes found", "errorCode": "NO_ROUTES_FOUND"}, "no routes"
            return 429, None, "rate limited"
        path = url[len(C.GT):]
        if path.startswith("/trending_pools") or path.startswith("/new_pools"):
            page = int(path.split("page=")[1].split("&")[0])
            base = (0 if path.startswith("/trending") else 100) + page * 10
            return 200, {"data": [pool(base), pool(base + 1)], "included": [token(base), token(base + 1)]}, None
        if "/trades" in path:
            t = self.clock()
            data = [{"attributes": {"kind": "sell" if j % 2 else "buy",
                                    "block_timestamp": C.iso(t - self.trade_age_s * (j + 1) / self.n_trades)}}
                    for j in range(self.n_trades)]
            return 200, {"data": data}, None
        if path.startswith("/tokens/"):
            return 200, {"data": {"attributes": {"price_usd": "0.0009", "total_reserve_in_usd": "40000"}}}, None
        return 404, None, "unknown"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.clock = Clock(T0)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def col(self, net):
        return C.Collector(self.dir, T0, net, clock=self.clock)


class TestClassify(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(C.classify_quote(200, {"outAmount": "1"}), "ok")
        self.assertEqual(C.classify_quote(400, {"errorCode": "NO_ROUTES_FOUND"}), "noroute")
        self.assertEqual(C.classify_quote(429, None), "error")
        self.assertEqual(C.classify_quote(None, None), "error")
        self.assertEqual(C.classify_quote(400, {"error": "failed"}), "error")


class TestQuotes(Base):
    def run_key(self, col, key, mint, due):
        self.clock.t = due
        for _ in range(10):
            if col.final(key):
                break
            n = len(col.attempts.get(key, []))
            first = col.attempts[key][0]["t"] if n else due
            self.clock.t = first + C.RETRY_OFFSETS[n]
            col.quote(key, mint, 1000, due)
        return col.attempts[key]

    def test_error_then_ok_is_not_zero(self):
        net = FakeNet(self.clock, {"M": ["error", "error", "ok:12.5"]})
        tries = self.run_key(self.col(net), "e1:M:60", "M", T0 + 3600)
        self.assertEqual([t["status"] for t in tries], ["error", "error", "ok"])
        self.assertEqual(tries[-1]["out"], 12.5)
        self.assertEqual([round(t["t"] - tries[0]["t"]) for t in tries], [0, 60, 180])

    def test_five_errors_is_missing_never_zero(self):
        net = FakeNet(self.clock, {"M": ["error"]})
        col = self.col(net)
        tries = self.run_key(col, "e1:M:60", "M", T0 + 3600)
        self.assertEqual(len(tries), 5)
        self.assertTrue(tries[-1]["missing"])
        self.assertIsNone(tries[-1]["out"])
        self.assertTrue(col.final("e1:M:60"))
        self.assertLessEqual(tries[-1]["t"] - tries[0]["t"], 900)

    def test_no_route_counts_as_zero_once(self):
        net = FakeNet(self.clock, {"M": ["noroute"]})
        tries = self.run_key(self.col(net), "e1:M:60", "M", T0 + 3600)
        self.assertEqual(len(tries), 1)
        self.assertEqual(tries[0]["out"], 0.0)


class TestE1(Base):
    def test_trap_bucket_and_trade_cap(self):
        net = FakeNet(self.clock, n_trades=144, trade_age_s=3600)
        col = self.col(net)
        col.e1_round(0)
        self.assertTrue(col.events)
        e = col.events[0]
        self.assertFalse(e["pressure_lower_bound"])
        self.assertEqual(e["sells3h"], 72)
        self.assertEqual(e["bucket"], "SELL")

        net2 = FakeNet(self.clock, n_trades=300, trade_age_s=3600)  # 300 trades, all within the last hour
        shutil.rmtree(self.dir); os.makedirs(self.dir)
        col2 = self.col(net2)
        col2.e1_round(0)
        e2 = col2.events[0]
        self.assertTrue(e2["pressure_lower_bound"])
        self.assertIsNone(e2["bucket"])

    def test_non_traps_dropped(self):
        net = FakeNet(self.clock, sell_script={f"MINT{i}": ["ok:990"] for i in range(200)})
        col = self.col(net)
        col.e1_round(0)
        self.assertEqual(col.events, [])
        seen = col._read("e1_seen.jsonl")
        self.assertTrue(seen and all(s["why"] == "not_trap" for s in seen))

    def test_late_round_is_skipped(self):
        net = FakeNet(self.clock)
        col = self.col(net)
        self.clock.t = T0 + C.E1_ROUNDS[3] + C.E1_ROUND_GRACE + 1
        col.e1_round(3)
        self.assertEqual(col._read("e1_rounds.jsonl")[-1].get("skipped_late"), True)
        self.assertEqual(col.events, [])


class TestResume(Base):
    def test_restart_repeats_nothing(self):
        net = FakeNet(self.clock)
        col = self.col(net)
        self.clock.t = T0 + 600  # rounds 0, 1, 2 and cohort 0 are due
        while col.step():
            pass
        rounds, cohorts, events = set(col.rounds), set(col.cohorts), len(col.events)
        self.assertEqual(rounds, {0, 1, 2})
        self.assertEqual(cohorts, {0})
        n_calls = len(net.calls)

        net2 = FakeNet(self.clock)
        col2 = self.col(net2)  # simulated crash and restart on the same data dir
        self.assertEqual(col2.rounds, rounds)
        self.assertEqual(set(col2.cohorts), cohorts)
        self.assertEqual(len(col2.events), events)
        self.assertFalse(col2.step())  # nothing new is due at the same moment
        self.assertEqual(net2.calls, [])
        self.assertGreater(n_calls, 0)

    def test_full_schedule_finishes(self):
        net = FakeNet(self.clock, sell_script={"MINT11": ["error", "ok:5"]})
        col = self.col(net)
        t_end = T0 + C.E2_COHORTS[-1] + C.E2_READ + 2000
        while self.clock.t < t_end and not col.done():
            if not col.step():
                self.clock.t += 30
        self.assertTrue(col.done(), col.status())
        self.assertEqual(len(col.cohorts), 3)
        self.assertEqual(len(col.rounds), 13)
        cg = col._read("e2_cg_value.jsonl")
        self.assertEqual(len(cg), sum(len(c["cards"]) for c in col.cohorts.values()))
        keys = [k for k, *_ in col.pending_quotes()]
        self.assertEqual(len(keys), len(set(keys)))


class TestMemo(unittest.TestCase):
    def tx(self, memo, err=None, bt=1_800_000_123):
        return {"blockTime": bt, "meta": {"err": err, "logMessages": [
            "Program MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr invoke [1]", f'Program log: Memo (len 90): "{memo}"']}}

    def test_hash_must_match(self):
        h = "ab" * 32
        self.assertEqual(C.t0_from_memo(self.tx(f"longtail-lab prereg v1 sha256:{h}"), h), 1_800_000_123.0)
        with self.assertRaises(SystemExit):
            C.t0_from_memo(self.tx("longtail-lab prereg v1 sha256:" + "cd" * 32), h)
        with self.assertRaises(SystemExit):
            C.t0_from_memo(self.tx(f"sha256:{h}", err={"InstructionError": [0, "x"]}), h)
        with self.assertRaises(SystemExit):
            C.t0_from_memo(None, h)

    def test_current_prereg_hash(self):
        self.assertEqual(C.prereg_hash(), "60242fa18e9ca8bf6bbe2090534894946dc3508e77f3b2477241feaa6d8dfcb7")


if __name__ == "__main__":
    unittest.main(verbosity=1)
