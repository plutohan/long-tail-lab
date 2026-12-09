#!/usr/bin/env python3
"""Offline tests for collect.py: a fake network and a fake clock, no real API calls, no experiment data."""
import json, os, shutil, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as C

T0 = 1_800_000_000.0


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t
    def sleep(self, s): self.t += s


def pool(i, created_iso="2026-12-10T00:00:00Z", reserve="50000", price="0.001"):
    return {"attributes": {"address": f"POOL{i}", "base_token_price_usd": price, "reserve_in_usd": reserve,
                           "pool_created_at": created_iso},
            "relationships": {"base_token": {"data": {"id": f"solana_MINT{i}"}}}}


def token(i):
    return {"id": f"solana_MINT{i}", "type": "token", "attributes": {"address": f"MINT{i}", "symbol": f"T{i}", "decimals": 6}}


class FakeNet:
    """Two pools per list page. Sell quotes follow a per-mint script: 'ok:<usdc>', an unsellable code, or 'error'."""

    def __init__(self, clock, sell_script=None, n_trades=5, trade_age_s=600, fail_pages=0, fail_cg=0):
        self.clock, self.calls = clock, []
        self.sell_script = sell_script or {}
        self.n_trades, self.trade_age_s = n_trades, trade_age_s
        self.fail_pages, self.fail_cg = fail_pages, fail_cg  # how many list-page / token calls fail before working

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
            if step in C.UNSELLABLE:
                return 400, {"error": step.lower(), "errorCode": step}, step
            return 429, None, "rate limited"
        path = url[len(C.GT):]
        if path.startswith("/trending_pools") or path.startswith("/new_pools"):
            if self.fail_pages > 0:
                self.fail_pages -= 1
                return 503, None, "unavailable"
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
            if self.fail_cg > 0:
                self.fail_cg -= 1
                return 500, None, "oops"
            return 200, {"data": {"attributes": {"price_usd": "0.0009", "total_reserve_in_usd": "40000"}}}, None
        return 404, None, "unknown"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.clock = Clock(T0)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def col(self, net):
        return C.Collector(self.dir, T0, net, clock=self.clock, sleep=self.clock.sleep)

    def run_until(self, col, t_end):
        while self.clock.t < t_end and not col.done():
            if not col.step():
                self.clock.t += 30


class TestClassify(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(C.classify_quote(200, {"outAmount": "1"}), "ok")
        for code in C.UNSELLABLE:
            self.assertEqual(C.classify_quote(400, {"errorCode": code}), "unsellable")
        self.assertEqual(C.classify_quote(429, None), "error")
        self.assertEqual(C.classify_quote(None, None), "error")
        self.assertEqual(C.classify_quote(400, {"error": "failed"}), "error")
        self.assertEqual(C.classify_quote(400, {"errorCode": "CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD"}), "error")


class TestQuotes(Base):
    def run_key(self, col, key, mint, due):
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

    def test_every_unsellable_code_is_zero_once(self):
        for code in sorted(C.UNSELLABLE):
            net = FakeNet(self.clock, {"M": [code]})
            tries = self.run_key(self.col(net), f"e1:M:{code}", "M", T0 + 3600)
            self.assertEqual(len(tries), 1, code)
            self.assertEqual(tries[0]["out"], 0.0)
            self.assertEqual(tries[0]["code"], code)


class TestE1(Base):
    def test_trap_bucket_and_trade_cap(self):
        net = FakeNet(self.clock, n_trades=144, trade_age_s=3600)
        col = self.col(net)
        col.e1_round(0)
        e = col.events[0]
        self.assertFalse(e["pressure_lower_bound"])
        self.assertEqual(e["sells3h"], 72)
        self.assertEqual(e["bucket"], "SELL")

        shutil.rmtree(self.dir); os.makedirs(self.dir)
        col2 = self.col(FakeNet(self.clock, n_trades=300, trade_age_s=3600))  # 300 trades, all within the last hour
        col2.e1_round(0)
        e2 = col2.events[0]
        self.assertTrue(e2["pressure_lower_bound"])
        self.assertIsNone(e2["bucket"])

    def test_non_traps_and_unsellable_entries_dropped(self):
        script = {f"MINT{i}": ["ok:990"] for i in range(200)}
        script["MINT10"] = ["TOKEN_NOT_TRADABLE"]
        col = self.col(FakeNet(self.clock, sell_script=script))
        col.e1_round(0)
        self.assertEqual(col.events, [])
        why = {s["mint"]: s["why"] for s in col._read("e1_seen.jsonl")}
        self.assertEqual(why["MINT10"], "unsellable_at_entry")
        self.assertEqual(why["MINT11"], "not_trap")

    def test_entry_quote_gets_three_tries_within_a_minute(self):
        col = self.col(FakeNet(self.clock, sell_script={"MINT10": ["error", "error", "ok:900"]}))
        start = self.clock.t
        col.e1_round(0)
        self.assertIn("MINT10", {e["mint"] for e in col.events})
        self.assertLessEqual(self.clock.t - start, 60 + 1)

    def test_late_round_is_skipped(self):
        col = self.col(FakeNet(self.clock))
        self.clock.t = T0 + C.E1_ROUNDS[3] + C.E1_ROUND_GRACE + 1
        col.e1_round(3)
        self.assertEqual(col._read("e1_rounds.jsonl")[-1].get("skipped_late"), True)
        self.assertEqual(col.events, [])

    def test_failed_pages_are_logged(self):
        col = self.col(FakeNet(self.clock, fail_pages=3))  # first page fails all three tries
        col.e1_round(0)
        self.assertEqual(col._read("e1_rounds.jsonl")[-1]["failed_pages"], 1)
        self.assertEqual(len(col._read("failed_pages.jsonl")), 1)

    def test_crash_between_event_and_seen_does_not_duplicate(self):
        col = self.col(FakeNet(self.clock))
        col.e1_round(0)
        mints = {e["mint"] for e in col.events}
        # simulate a crash right after the last event append: drop its seen line
        seen = col._read("e1_seen.jsonl")
        last_trap = [s for s in seen if s["kept"]][-1]
        with open(os.path.join(self.dir, "e1_seen.jsonl"), "w") as f:
            for s in seen:
                if s is not last_trap:
                    f.write(json.dumps(s) + "\n")
        col2 = self.col(FakeNet(self.clock))
        self.assertIn(last_trap["mint"], col2.seen)
        self.clock.t = T0 + 300
        col2.e1_round(1)
        self.assertEqual(len(col2.events), len(mints))
        keys = [k for k, *_ in col2.pending_quotes()]
        self.assertEqual(len(keys), len(set(keys)))


class TestE2(Base):
    def test_incomplete_pages_retry_then_flag(self):
        net = FakeNet(self.clock, fail_pages=100)  # list pages keep failing
        col = self.col(net)
        self.assertFalse(col.e2_cohort_try(0))
        self.assertNotIn(0, col.cohorts)
        net.fail_pages = 0
        self.clock.t += C.PAGE_RETRY
        self.assertTrue(col.e2_cohort_try(0))
        self.assertFalse(col.cohorts[0]["incomplete_pages"])
        self.assertEqual(len(col.cohorts[0]["cards"]), C.COHORT_SIZE)

    def test_pages_still_missing_after_window_form_a_flagged_cohort(self):
        net = FakeNet(self.clock, fail_pages=3)  # only page 1 fails, once (3 tries)
        col = self.col(net)
        self.assertFalse(col.e2_cohort_try(0))
        net.fail_pages = 10 ** 6
        self.clock.t = T0 + C.LATE + 1
        self.assertTrue(col.e2_cohort_try(0))
        self.assertTrue(col.cohorts[0]["incomplete_pages"])
        self.assertTrue(col.cohorts[0]["late"])
        self.assertEqual(col.cohorts[0]["pages_loaded"], [2, 3, 4, 5])

    def test_cohort_goes_first_ten_minutes_into_its_window(self):
        col = self.col(FakeNet(self.clock))
        self.clock.t = T0 + C.COHORT_PRIORITY  # every E1 round up to here is due too
        col.step()
        self.assertIn(0, col.cohorts)

    def test_cg_value_is_retried(self):
        col = self.col(FakeNet(self.clock, fail_cg=2))
        self.run_until(col, T0 + C.E2_COHORTS[-1] + C.E2_READ + 4000)
        self.assertTrue(col.done(), col.status())
        for key, mint, raw in [(k, m, r) for k, _, m, r in col.pending_quotes() if k.startswith("e2:")]:
            self.assertTrue(any(r["cg_value_usd"] is not None for r in col.cg[key]), key)
        self.assertEqual(sum(1 for r in col._read("e2_cg_value.jsonl") if r["cg_value_usd"] is None), 2)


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

        net2 = FakeNet(self.clock)
        col2 = self.col(net2)  # simulated crash and restart on the same data dir
        self.assertEqual(col2.rounds, rounds)
        self.assertEqual(set(col2.cohorts), cohorts)
        self.assertEqual(len(col2.events), events)
        self.assertFalse(col2.step())
        self.assertEqual(net2.calls, [])

    def test_full_schedule_finishes(self):
        col = self.col(FakeNet(self.clock, sell_script={"MINT11": ["error", "ok:5"]}))
        self.run_until(col, T0 + C.E2_COHORTS[-1] + C.E2_READ + 4000)
        self.assertTrue(col.done(), col.status())
        self.assertEqual(len(col.cohorts), 3)
        self.assertEqual(len(col.rounds), 13)
        keys = [k for k, *_ in col.pending_quotes()]
        self.assertEqual(len(keys), len(set(keys)))


class TestMemo(unittest.TestCase):
    H = "ab" * 32

    def tx(self, memo, err=None, bt=1_800_000_000):
        return {"blockTime": bt, "meta": {"err": err, "logMessages": [
            "Program MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr invoke [1]", f'Program log: Memo (len 99): "{memo}"']}}

    def test_hash_t0_and_lead(self):
        bt = C.ts("2026-12-10T08:30:00Z")
        ok = self.tx(f"longtail-lab prereg v1 sha256:{self.H} t0:2026-12-10T09:00Z", bt=bt)
        self.assertEqual(C.t0_from_memo(ok, self.H), C.ts("2026-12-10T09:00:00Z"))
        for bad in (self.tx(f"longtail-lab prereg v1 sha256:{'cd' * 32} t0:2026-12-10T09:00Z", bt=bt),       # wrong hash
                    self.tx(f"longtail-lab prereg v1 sha256:{self.H}", bt=bt),                              # no t0
                    self.tx(f"longtail-lab prereg v1 sha256:{self.H} t0:2026-12-10T08:40Z", bt=bt),       # lead < 15 min
                    self.tx(f"sha256:{self.H} t0:2026-12-10T09:00Z", err={"InstructionError": [0, "x"]}, bt=bt),
                    None):
            with self.assertRaises(SystemExit):
                C.t0_from_memo(bad, self.H)

    def test_current_prereg_hash(self):
        self.assertEqual(C.prereg_hash(), "644758f2816aa06bbd328d00ccd84100654a142bd328294ea5459d7a0afc0e37")


if __name__ == "__main__":
    unittest.main(verbosity=1)
