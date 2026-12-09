#!/usr/bin/env python3
"""Offline tests for check.py: a fake network, no real API calls."""
import os, sys, unittest
from decimal import Decimal
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check as K
from collect import USDC


class FakeFetch:
    def __init__(self, tokens, quotes):
        self.tokens, self.quotes, self.urls = tokens, quotes, []

    def sleep(self, s):
        pass

    def get(self, url, headers=None):
        self.urls.append((url, headers))
        if "/tokens/multi/" in url:
            mints = url.rsplit("/", 1)[1].split(",")
            data = [{"attributes": dict(self.tokens[m], address=m)} for m in mints if m in self.tokens]
            return 200, {"data": data}, None
        q = dict(p.split("=") for p in url.split("?")[1].split("&"))
        script = self.quotes[q["inputMint"]]
        step = script.pop(0) if len(script) > 1 else script[0]
        if step.startswith("ok:"):
            assert q["amount"] == step.split(":")[2], (q["amount"], step)
            return 200, {"outAmount": str(int(float(step.split(":")[1]) * 1e6)), "priceImpactPct": "0.12"}, None
        if step in K.UNSELLABLE:
            return 400, {"errorCode": step}, "HTTP 400"
        return 429, None, "HTTP 429"


TOK = {
    "AAA": {"symbol": "AAA", "decimals": 6, "price_usd": "0.002", "total_reserve_in_usd": "50000"},
    "BBB": {"symbol": "BBB", "decimals": 9, "price_usd": "1.5", "total_reserve_in_usd": "900"},
    "CCC": {"symbol": "CCC", "decimals": 6, "price_usd": "0.01", "total_reserve_in_usd": "20000"},
    USDC: {"symbol": "USDC", "decimals": 6, "price_usd": "1.0", "total_reserve_in_usd": "1"},
}


class T(unittest.TestCase):
    def setUp(self):
        for k in ("COINGECKO_PRO_API_KEY", "COINGECKO_DEMO_API_KEY"):
            os.environ.pop(k, None)

    def test_read_holdings(self):
        h = K.read_holdings(["mint,amount", "# comment", "", "AAA,1500000", "BBB, 0.25"])
        self.assertEqual(h, [("AAA", Decimal("1500000")), ("BBB", Decimal("0.25"))])
        with self.assertRaises(SystemExit):
            K.read_holdings(["AAA,1", "BBB,lots"])
        with self.assertRaises(SystemExit):
            K.read_holdings(["AAA,-1"])

    def test_statuses_and_paired_totals(self):
        quotes = {"AAA": ["error", "ok:2400:1000000000000"],   # 1,000,000 tokens x 6 decimals; retried, then ok
                  "BBB": ["COULD_NOT_FIND_ANY_ROUTE"],
                  "CCC": ["error"]}                            # stays missing
        f = FakeFetch(TOK, quotes)
        r = K.check([("AAA", Decimal(1_000_000)), ("BBB", Decimal(2)), ("CCC", Decimal(500)), ("ZZZ", Decimal(1)),
                     (USDC, Decimal(10))], f)
        by = {x["mint"]: x for x in r["rows"]}
        self.assertEqual(by["AAA"]["status"], "ok")
        self.assertEqual(by["AAA"]["cg_value_usd"], 2000.0)
        self.assertEqual(by["AAA"]["quote_usdc"], 2400.0)
        self.assertEqual(by["AAA"]["gap_pct"], 20.0)
        self.assertEqual(by["BBB"]["status"], "unsellable")
        self.assertEqual(by["BBB"]["quote_usdc"], 0.0)
        self.assertEqual(by["BBB"]["code"], "COULD_NOT_FIND_ANY_ROUTE")
        self.assertEqual(by["CCC"]["status"], "missing")
        self.assertIsNone(by["CCC"]["quote_usdc"])
        self.assertEqual(by["ZZZ"]["status"], "no_coingecko")
        self.assertEqual(by[USDC]["quote_usdc"], 10.0)
        s = r["summary"]
        self.assertEqual(s["paired"], 3)                       # AAA, BBB, USDC; CCC missing and ZZZ unknown are out
        self.assertEqual(s["cg_value_usd"], 2000 + 3 + 10)
        self.assertEqual(s["quote_usdc"], 2400 + 0 + 10)
        self.assertEqual(s["missing"], ["CCC"])
        self.assertEqual(s["unsellable"], ["BBB"])
        self.assertEqual(s["source"], "geckoterminal-public")
        self.assertEqual(sum(1 for u, _ in f.urls if "inputMint=CCC" in u), K.QUOTE_TRIES)
        self.assertFalse(any("inputMint=" + USDC in u for u, _ in f.urls))
        txt = K.table(r)
        self.assertIn("0 (no route)", txt)
        self.assertIn("missing quotes, not counted: CCC", txt)

    def test_raw_amount_uses_decimals(self):
        f = FakeFetch(TOK, {"BBB": ["ok:0.3:250000000"]})       # 0.25 tokens x 9 decimals
        r = K.check([("BBB", Decimal("0.25"))], f)
        self.assertEqual(r["rows"][0]["status"], "ok")

    def test_demo_key_goes_in_header_not_url(self):
        os.environ["COINGECKO_DEMO_API_KEY"] = "secret-demo"
        try:
            f = FakeFetch(TOK, {"AAA": ["ok:1:1000000"]})
            r = K.check([("AAA", Decimal(1))], f)
            url, headers = f.urls[0]
            self.assertTrue(url.startswith("https://api.coingecko.com/api/v3/onchain/networks/solana/tokens/multi/"))
            self.assertNotIn("secret-demo", url)
            self.assertEqual(headers, {"x-cg-demo-api-key": "secret-demo"})
            self.assertEqual(r["summary"]["source"], "coingecko-api")
            self.assertNotIn("secret-demo", K.table(r))
        finally:
            del os.environ["COINGECKO_DEMO_API_KEY"]


if __name__ == "__main__":
    unittest.main(verbosity=1)
