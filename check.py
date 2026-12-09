#!/usr/bin/env python3
"""What is a Solana token holding worth on CoinGecko's chart, and what would selling it actually return?

  python3 check.py holdings.csv            # table
  python3 check.py holdings.csv --json     # JSON for your own tooling
  python3 check.py --mint <mint> --amount 1500000

holdings.csv: one `mint,amount` per line (amount in whole tokens, e.g. 1500000 or 0.25). A header line and lines
starting with # are ignored.

For each holding: CoinGecko onchain price and value (amount x price), and a Jupiter sell quote for the same amount
into USDC. Status per holding:
  ok            the quote returned an amount
  unsellable    Jupiter answered with a no-route code; counted as 0
  missing       the quote failed for another reason 3 times; never counted as 0, kept out of the paired totals
  no_coingecko  CoinGecko has no onchain data for the mint, so no value and no token amount to quote

CoinGecko access: set COINGECKO_PRO_API_KEY or COINGECKO_DEMO_API_KEY to use api.coingecko.com with your key;
without a key the public GeckoTerminal API (CoinGecko's onchain data, free tier) is used. Keys are never printed.
Quotes are what a sale would have returned at that moment, not executed trades. Nothing is signed or sent.
"""
import argparse, csv, datetime, json, os, sys, time, urllib.error, urllib.request
from decimal import Decimal, InvalidOperation

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import JUP, USDC, UNSELLABLE, classify_quote

UA = {"User-Agent": "longtail-lab-check", "Accept": "application/json"}
CHUNK = 30
QUOTE_TRIES = 3


def coingecko_base():
    """(base url, headers) for the onchain token endpoints."""
    if os.environ.get("COINGECKO_PRO_API_KEY"):
        return "https://pro-api.coingecko.com/api/v3/onchain", {"x-cg-pro-api-key": os.environ["COINGECKO_PRO_API_KEY"]}
    if os.environ.get("COINGECKO_DEMO_API_KEY"):
        return "https://api.coingecko.com/api/v3/onchain", {"x-cg-demo-api-key": os.environ["COINGECKO_DEMO_API_KEY"]}
    return "https://api.geckoterminal.com/api/v2", {}


class Fetch:
    """get(url, headers) -> (http status or None, JSON or None, error text or None), paced per host."""

    def __init__(self, gaps=None, sleep=time.sleep, clock=time.time):
        self.gaps = gaps or {"jup": 1.1, "cg": 2.2}
        self.last = {"jup": 0.0, "cg": 0.0}
        self.sleep, self.clock = sleep, clock

    def get(self, url, headers=None):
        kind = "jup" if url.startswith(JUP) else "cg"
        wait = self.last[kind] + self.gaps[kind] - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.last[kind] = self.clock()
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r), None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="ignore")[:300]
            try:
                return e.code, json.loads(text), f"HTTP {e.code}"
            except ValueError:
                return e.code, None, f"HTTP {e.code}"
        except Exception as e:  # timeouts, resets, DNS
            return None, None, type(e).__name__


def read_holdings(lines):
    out = []
    for n, row in enumerate(csv.reader(lines), 1):
        if not row or not row[0].strip() or row[0].strip().startswith("#"):
            continue
        mint, amount = row[0].strip(), (row[1].strip() if len(row) > 1 else "")
        try:
            amt = Decimal(amount)
        except InvalidOperation:
            if n == 1:
                continue  # header
            raise SystemExit(f"line {n}: amount '{amount}' is not a number")
        if amt <= 0:
            raise SystemExit(f"line {n}: amount must be positive")
        out.append((mint, amt))
    if not out:
        raise SystemExit("no holdings found (expected lines of mint,amount)")
    return out


def coingecko_tokens(mints, fetch):
    """mint -> {symbol, decimals, price_usd, reserve_usd} from CoinGecko onchain data (missing mints are left out)."""
    base, headers = coingecko_base()
    found = {}
    uniq = list(dict.fromkeys(mints))
    for i in range(0, len(uniq), CHUNK):
        part = uniq[i:i + CHUNK]
        for _ in range(3):
            status, body, err = fetch.get(f"{base}/networks/solana/tokens/multi/{','.join(part)}", headers)
            if status == 200 and body is not None:
                break
        else:
            raise SystemExit(f"CoinGecko onchain request failed: {err}")
        for t in body.get("data", []):
            a = t.get("attributes", {})
            if not a.get("address"):
                continue
            found[a["address"]] = {"symbol": a.get("symbol"), "decimals": a.get("decimals"),
                                   "price_usd": float(a["price_usd"]) if a.get("price_usd") else None,
                                   "reserve_usd": float(a["total_reserve_in_usd"]) if a.get("total_reserve_in_usd") else None}
    return found


def sell_quote(mint, raw, fetch):
    """(status, usdc out or None, price impact, error code)."""
    code = None
    for i in range(QUOTE_TRIES):
        if i:
            fetch.sleep(2)
        status, body, err = fetch.get(f"{JUP}?inputMint={mint}&outputMint={USDC}&amount={raw}&slippageBps=300")
        kind = classify_quote(status, body)
        if kind == "ok":
            return "ok", int(body["outAmount"]) / 1e6, body.get("priceImpactPct"), None
        if kind == "unsellable":
            return "unsellable", 0.0, None, body.get("errorCode")
        code = (body or {}).get("errorCode") if isinstance(body, dict) else None
        code = code or err
    return "missing", None, None, code


def check(holdings, fetch):
    tokens = coingecko_tokens([m for m, _ in holdings], fetch)
    rows = []
    for mint, amt in holdings:
        t = tokens.get(mint)
        row = {"mint": mint, "symbol": t["symbol"] if t else None, "amount": str(amt),
               "cg_price_usd": t["price_usd"] if t else None, "cg_value_usd": None,
               "quote_usdc": None, "status": None, "gap_pct": None, "price_impact_pct": None,
               "reserve_usd": t["reserve_usd"] if t else None, "code": None,
               "quoted_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if not t or t["price_usd"] is None or t["decimals"] is None:
            row["status"] = "no_coingecko"
            rows.append(row)
            continue
        row["cg_value_usd"] = round(float(amt) * t["price_usd"], 6)
        if mint == USDC:
            row.update(status="ok", quote_usdc=float(amt), gap_pct=0.0)
            rows.append(row)
            continue
        raw = int(amt * (Decimal(10) ** int(t["decimals"])))
        status, out, impact, code = sell_quote(mint, raw, fetch)
        row.update(status=status, quote_usdc=out, price_impact_pct=impact, code=code)
        if out is not None and row["cg_value_usd"]:
            row["gap_pct"] = round((out / row["cg_value_usd"] - 1) * 100, 2)
        rows.append(row)
    paired = [r for r in rows if r["status"] in ("ok", "unsellable") and r["cg_value_usd"] is not None]
    summary = {
        "holdings": len(rows),
        "paired": len(paired),
        "cg_value_usd": round(sum(r["cg_value_usd"] for r in paired), 2),
        "quote_usdc": round(sum(r["quote_usdc"] for r in paired), 2),
        "unsellable": [r["symbol"] or r["mint"] for r in rows if r["status"] == "unsellable"],
        "missing": [r["symbol"] or r["mint"] for r in rows if r["status"] == "missing"],
        "no_coingecko": [r["mint"] for r in rows if r["status"] == "no_coingecko"],
        "source": "coingecko-api" if coingecko_base()[1] else "geckoterminal-public",
    }
    if summary["cg_value_usd"]:
        summary["gap_pct"] = round((summary["quote_usdc"] / summary["cg_value_usd"] - 1) * 100, 2)
    return {"rows": rows, "summary": summary}


def fmt_usd(x):
    if x is None:
        return "-"
    return f"${x:,.2f}" if abs(x) >= 1 else f"${x:.4f}"


def table(result):
    lines = [f"{'token':<12} {'amount':>16} {'CoinGecko value':>16} {'sell quote':>14} {'gap':>9}  status"]
    for r in result["rows"]:
        gap = f"{r['gap_pct']:+.1f}%" if r["gap_pct"] is not None else "-"
        quote = "0 (no route)" if r["status"] == "unsellable" else fmt_usd(r["quote_usdc"])
        lines.append(f"{(r['symbol'] or r['mint'][:10]):<12} {r['amount']:>16} {fmt_usd(r['cg_value_usd']):>16} "
                     f"{quote:>14} {gap:>9}  {r['status']}")
    s = result["summary"]
    lines.append("")
    lines.append(f"paired holdings {s['paired']}/{s['holdings']}: CoinGecko value {fmt_usd(s['cg_value_usd'])}, "
                 f"sell quotes {fmt_usd(s['quote_usdc'])}" + (f" ({s['gap_pct']:+.1f}%)" if "gap_pct" in s else ""))
    if s["missing"]:
        lines.append(f"missing quotes, not counted: {', '.join(s['missing'])}")
    if s["no_coingecko"]:
        lines.append(f"no CoinGecko onchain data: {', '.join(m[:10] for m in s['no_coingecko'])}")
    lines.append(f"source: {s['source']} and Jupiter quotes; quotes are not executed trades")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="CoinGecko chart value vs Jupiter sell quote for Solana holdings")
    ap.add_argument("csv", nargs="?", help="file of mint,amount lines (use - for stdin)")
    ap.add_argument("--mint")
    ap.add_argument("--amount")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    a = ap.parse_args()
    if a.mint:
        if not a.amount:
            ap.error("--mint needs --amount")
        holdings = read_holdings([f"{a.mint},{a.amount or ''}"])
    elif a.csv:
        holdings = read_holdings(sys.stdin if a.csv == "-" else open(a.csv, newline=""))
    else:
        ap.error("give a CSV file or --mint and --amount")
    result = check(holdings, Fetch())
    print(json.dumps(result, indent=1) if a.json else table(result))


if __name__ == "__main__":
    main()
