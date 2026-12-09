#!/usr/bin/env python3
"""Long Tail Lab collector: runs PREREG-v1 (E1 and E2) from time zero T0.

The memo that pre-registers the plan reads `longtail-lab prereg v1 sha256:<hash of PREREG-v1.md> t0:<YYYY-MM-DDTHH:MMZ>`;
T0 is the time written there and must be at least 15 minutes after the memo's block time.

  python3 collect.py start --sig <memo tx signature>   # verifies hash and T0 from the memo, then runs until about T0 + 72.5 h
  python3 collect.py status

Resumable: every action is appended to JSONL files in data/, and on restart the schedule is rebuilt from them,
so a crash or a reboot never repeats an E1 round, an E2 cohort or a final quote. Keep the machine awake
(`caffeinate -i python3 collect.py start --sig ...`): an E1 round missed while asleep is logged as skipped.
"""
import argparse, datetime, hashlib, json, os, re, sys, time, urllib.error, urllib.request

GT = "https://api.geckoterminal.com/api/v2/networks/solana"
JUP = "https://lite-api.jup.ag/swap/v1/quote"
RPC = "https://api.mainnet-beta.solana.com"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL = "So11111111111111111111111111111111111111112"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
SKIP_MINTS = {USDC, SOL, USDT}
UA = {"User-Agent": "research-script", "Accept": "application/json"}
HERE = os.path.dirname(os.path.abspath(__file__))
PREREG = os.path.join(HERE, "PREREG-v1.md")

UNSELLABLE = {"NO_ROUTES_FOUND", "COULD_NOT_FIND_ANY_ROUTE", "TOKEN_NOT_TRADABLE", "ROUTE_PLAN_DOES_NOT_CONSUME_ALL_THE_AMOUNT"}
RETRY_OFFSETS = (0, 60, 180, 420, 900)         # outcome quotes: 5 attempts over 15 minutes, then MISSING
QUICK_GAPS = (0, 20, 20)                       # entry and buy quotes: 3 attempts within 1 minute
E1_ROUNDS = tuple(i * 300 for i in range(13))  # polls at T0, T0+5 min, ..., T0+60 min
E1_ROUND_GRACE = 300                           # a round more than 5 min late is skipped
E1_HORIZONS_MIN = (60, 180, 1440)
E2_COHORTS = (0, 86400, 172800)                # T0, T0+24 h, T0+48 h
E2_READ = 86400                                # each cohort is read 24 h after it was taken
LATE = 1800                                    # 30-minute window for cohorts, reads and outcome quotes
COHORT_PRIORITY = 600                          # a cohort 10 min into its window goes before E1 rounds
PAGE_RETRY = 300                               # an incomplete cohort retries failed pages every 5 min
CG_TRIES = 5
STAKE_USDC = 20
COHORT_SIZE = 10
TRAP_RATIO = 0.97
TRADE_CAP = 300
MIN_LEAD = 900                                 # T0 must be at least 15 min after the memo's block time
START_GRACE = 300                              # `start` refuses once T0 + 5 min has passed, unless --force


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def prereg_hash(path=PREREG):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def t0_from_memo(tx, want_hash):
    """tx: a getTransaction result. Returns T0 from the memo after checking hash, success and the 15-minute lead."""
    if not tx or tx.get("meta") is None or tx["meta"].get("err") is not None:
        raise SystemExit("memo transaction not found or failed")
    logs = [l for l in tx["meta"].get("logMessages") or [] if "Memo" in l]
    hit = [l for l in logs if f"sha256:{want_hash}" in l]
    if not hit:
        raise SystemExit(f"memo does not carry sha256:{want_hash}; memo logs: {logs}")
    m = re.search(r"t0:(\d{4}-\d\d-\d\dT\d\d:\d\dZ)", hit[0])
    if not m:
        raise SystemExit("memo has no t0:YYYY-MM-DDTHH:MMZ")
    if not tx.get("blockTime"):
        raise SystemExit("transaction has no block time yet")
    t0 = ts(m.group(1).replace("Z", ":00Z"))
    if t0 < tx["blockTime"] + MIN_LEAD:
        raise SystemExit(f"t0 {iso(t0)} is less than 15 minutes after the memo block time {iso(tx['blockTime'])}")
    return t0


def fetch_tx(sig, rpc=RPC):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                       "params": [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "finalized"}]}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", **UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("result")


class Net:
    """Real network. get() returns (http_status or None, parsed JSON or None, error text or None)."""

    def __init__(self, gt_gap=2.2, jup_gap=1.1):
        self.gap = {"gt": gt_gap, "jup": jup_gap}
        self.last = {"gt": 0.0, "jup": 0.0}

    def get(self, url):
        kind = "jup" if url.startswith(JUP) else "gt"
        wait = self.last[kind] + self.gap[kind] - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last[kind] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return r.status, json.load(r), None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="ignore")[:300]
            try:
                return e.code, json.loads(text), text
            except ValueError:
                return e.code, None, text
        except Exception as e:  # timeouts, resets, DNS
            return None, None, f"{type(e).__name__}: {e}"[:300]


def classify_quote(status, body):
    """ok (with outAmount), unsellable (a routing error code, counts as 0) or error (retry, then MISSING)."""
    if status == 200 and isinstance(body, dict) and body.get("outAmount") is not None:
        return "ok"
    if isinstance(body, dict) and body.get("errorCode") in UNSELLABLE:
        return "unsellable"
    return "error"


class Collector:
    def __init__(self, data_dir, t0, net, clock=time.time, sleep=time.sleep):
        self.dir, self.t0, self.net, self.clock, self.sleep = data_dir, t0, net, clock, sleep
        os.makedirs(data_dir, exist_ok=True)
        self.rounds = {r["round"] for r in self._read("e1_rounds.jsonl")}
        self.events, mints = [], set()
        for e in self._read("e1_events.jsonl"):
            if e["mint"] not in mints:
                self.events.append(e)
                mints.add(e["mint"])
        self.seen = {r["mint"] for r in self._read("e1_seen.jsonl")} | mints
        self.cohorts = {c["cohort"]: c for c in self._read("e2_cohorts.jsonl")}
        self.page_tries = {}  # cohort -> {"pages": {page: body}, "next": time}, for a cohort still waiting on pages
        self.attempts = {}
        for q in self._read("quotes.jsonl"):
            self.attempts.setdefault(q["key"], []).append(q)
        self.cg = {}
        for r in self._read("e2_cg_value.jsonl"):
            self.cg.setdefault(r["key"], []).append(r)

    # ---------- storage ----------
    def _read(self, name):
        p = os.path.join(self.dir, name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(line) for line in f if line.strip()]

    def _append(self, name, rec):
        with open(os.path.join(self.dir, name), "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _gt(self, path, tries=3, log_as=None):
        status = err = None
        for _ in range(tries):
            status, body, err = self.net.get(GT + path)
            if status == 200 and body is not None:
                return body
        if log_as:
            self._append("failed_pages.jsonl", {"iso": iso(self.clock()), "for": log_as, "path": path, "http": status, "err": err})
        return None

    def _quick_quote(self, url):
        """Entry and buy quotes are taken at observation time: 3 attempts within 1 minute."""
        for gap in QUICK_GAPS:
            if gap:
                self.sleep(gap)
            status, body, err = self.net.get(url)
            kind = classify_quote(status, body)
            if kind != "error":
                return kind, body
        return "error", None

    # ---------- E1 ----------
    def e1_round(self, k):
        t = self.clock()
        if t > self.t0 + E1_ROUNDS[k] + E1_ROUND_GRACE:
            self._append("e1_rounds.jsonl", {"round": k, "iso": iso(t), "skipped_late": True})
            self.rounds.add(k)
            return
        pages = [f"/trending_pools?page={p}&include=base_token" for p in (1, 2, 3)]
        pages += [f"/new_pools?page={p}&include=base_token" for p in (1, 2)]
        n_new = n_traps = n_failed = 0
        for path in pages:
            d = self._gt(path, log_as=f"e1 round {k}")
            if not d:
                n_failed += 1
                continue
            toks = {x["id"]: x["attributes"] for x in d.get("included", []) if x.get("type") == "token"}
            for pool in d.get("data", []):
                ta = toks.get(pool["relationships"]["base_token"]["data"]["id"])
                if not ta or ta.get("address") in SKIP_MINTS or ta.get("address") in self.seen:
                    continue
                mint = ta["address"]
                self.seen.add(mint)
                n_new += 1
                kept, why = self._e1_observe(k, pool, ta)
                n_traps += kept
                self._append("e1_seen.jsonl", {"mint": mint, "round": k, "kept": kept, "why": why})
        self._append("e1_rounds.jsonl", {"round": k, "iso": iso(self.clock()), "new_tokens": n_new, "traps": n_traps,
                                         "failed_pages": n_failed})
        self.rounds.add(k)

    def _e1_observe(self, k, pool, ta):
        a = pool["attributes"]
        try:
            price, reserve, dec = float(a["base_token_price_usd"]), float(a["reserve_in_usd"] or 0), int(ta["decimals"])
        except (KeyError, TypeError, ValueError):
            return False, "bad_fields"
        if price <= 0 or reserve <= 0:
            return False, "bad_fields"
        raw = int(1000 / price * 10 ** dec)
        kind, body = self._quick_quote(f"{JUP}?inputMint={ta['address']}&outputMint={USDC}&amount={raw}&slippageBps=300")
        if kind == "error":
            return False, "entry_quote_missing"
        if kind == "unsellable":
            return False, "unsellable_at_entry"
        out0 = int(body["outAmount"]) / 1e6
        if out0 / 1000 >= TRAP_RATIO:
            return False, "not_trap"
        t = self.clock()
        thr = max(200, int(reserve * 0.01))
        tr = self._gt(f"/pools/{a['address']}/trades?trade_volume_in_usd_greater_than={thr}")
        trades = (tr or {}).get("data", [])
        stamps = [ts(x["attributes"]["block_timestamp"]) for x in trades]
        window = [x for x, s in zip(trades, stamps) if t - 10800 <= s <= t]
        sells = sum(1 for x in window if x["attributes"]["kind"] == "sell")
        buys = sum(1 for x in window if x["attributes"]["kind"] == "buy")
        oldest = min(stamps) if stamps else None
        capped = len(trades) >= TRADE_CAP and oldest is not None and oldest > t - 10800
        ev = {"t": t, "iso": iso(t), "round": k, "sym": ta.get("symbol"), "mint": ta["address"], "pool": a["address"],
              "reserve_usd": reserve, "price_usd": price, "decimals": dec, "raw": raw, "out0": out0, "ratio0": out0 / 1000,
              "impact0": body.get("priceImpactPct"), "trades_ok": tr is not None, "trades_returned": len(trades),
              "oldest_trade": iso(oldest) if oldest else None, "pressure_lower_bound": capped,
              "sells3h": sells, "buys3h": buys,
              "bucket": None if (capped or tr is None) else ("SELL" if sells >= 10 else "HOLD" if sells <= 2 else "ASK")}
        self.events.append(ev)
        self._append("e1_events.jsonl", ev)
        return True, "trap"

    # ---------- E2 ----------
    def e2_cohort_try(self, c):
        """Load the 5 list pages; form the cohort when all loaded, or flagged once the 30-minute window is over.
        Returns True when the cohort was formed."""
        due = self.t0 + E2_COHORTS[c]
        st = self.page_tries.setdefault(c, {"pages": {}, "next": 0.0})
        for p in range(1, 6):
            if p not in st["pages"]:
                d = self._gt(f"/trending_pools?page={p}&duration=24h&include=base_token", log_as=f"e2 cohort {c}")
                if d:
                    st["pages"][p] = d
        complete = len(st["pages"]) == 5
        if not complete and self.clock() < due + LATE:
            st["next"] = self.clock() + PAGE_RETRY
            return False
        t = self.clock()
        rows = {}
        for d in st["pages"].values():
            toks = {x["id"]: x["attributes"] for x in d.get("included", []) if x.get("type") == "token"}
            for pool in d.get("data", []):
                a = pool["attributes"]
                ta = toks.get(pool["relationships"]["base_token"]["data"]["id"])
                if not ta or ta.get("address") in SKIP_MINTS or not a.get("pool_created_at") or not a.get("base_token_price_usd"):
                    continue
                row = {"mint": ta["address"], "sym": ta.get("symbol"), "decimals": ta.get("decimals"), "pool": a["address"],
                       "age_h": round((t - ts(a["pool_created_at"])) / 3600, 2), "reserve_usd": float(a.get("reserve_in_usd") or 0),
                       "price_usd": float(a["base_token_price_usd"])}
                if row["mint"] not in rows or row["reserve_usd"] > rows[row["mint"]]["reserve_usd"]:
                    rows[row["mint"]] = row
        cards, skipped = [], []
        for r in sorted(rows.values(), key=lambda r: r["age_h"]):
            if len(cards) >= COHORT_SIZE:
                break
            kind, body = self._quick_quote(f"{JUP}?inputMint={USDC}&outputMint={r['mint']}&amount={STAKE_USDC * 10**6}&slippageBps=300")
            if kind != "ok":
                skipped.append({"sym": r["sym"], "mint": r["mint"], "why": "unsellable" if kind == "unsellable" else "buy quote missing"})
                continue
            cards.append(dict(r, buy_out=int(body["outAmount"])))
        tc = self.clock()
        rec = {"cohort": c, "t": tc, "iso": iso(tc), "late": tc > due + LATE, "pages_loaded": sorted(st["pages"]),
               "incomplete_pages": not complete, "unique_tokens": len(rows), "cards": cards, "skipped": skipped}
        self._append("e2_cohorts.jsonl", rec)
        self.cohorts[c] = rec
        del self.page_tries[c]
        return True

    # ---------- outcome quotes with the missing-data rule ----------
    def pending_quotes(self):
        """(key, due time, mint, raw amount) for every outcome quote the pre-registration asks for."""
        for e in self.events:
            for h in E1_HORIZONS_MIN:
                yield f"e1:{e['mint']}:{h}", e["t"] + h * 60, e["mint"], e["raw"]
        for c, rec in sorted(self.cohorts.items()):
            for card in rec["cards"]:
                yield f"e2:{c}:{card['mint']}", rec["t"] + E2_READ, card["mint"], card["buy_out"]

    def final(self, key):
        tries = self.attempts.get(key, [])
        return bool(tries) and (tries[-1]["status"] in ("ok", "unsellable") or len(tries) >= len(RETRY_OFFSETS))

    def quote(self, key, mint, raw, due):
        tries = self.attempts.setdefault(key, [])
        t = self.clock()
        status, body, err = self.net.get(f"{JUP}?inputMint={mint}&outputMint={USDC}&amount={raw}&slippageBps=300")
        kind = classify_quote(status, body)
        rec = {"key": key, "attempt": len(tries) + 1, "t": t, "iso": iso(t), "late": (t > due + LATE) if not tries else None,
               "status": kind, "http": status, "code": body.get("errorCode") if isinstance(body, dict) else None,
               "out": int(body["outAmount"]) / 1e6 if kind == "ok" else (0.0 if kind == "unsellable" else None),
               "impact": body.get("priceImpactPct") if kind == "ok" else None,
               "err": None if kind == "ok" else (err or (json.dumps(body)[:200] if body else None))}
        if kind == "error" and len(tries) + 1 >= len(RETRY_OFFSETS):
            rec["missing"] = True
        tries.append(rec)
        self._append("quotes.jsonl", rec)

    def cg_pending(self):
        """E2 reads whose CoinGecko value is still owed: after the first sell attempt, up to CG_TRIES fetches."""
        for key, due, mint, raw in self.pending_quotes():
            if not key.startswith("e2:") or not self.attempts.get(key):
                continue
            got = self.cg.get(key, [])
            if any(r["cg_value_usd"] is not None for r in got) or len(got) >= CG_TRIES:
                continue
            yield key, mint, raw

    def cg_value(self, key, mint, raw):
        c = int(key.split(":")[1])
        card = next(x for x in self.cohorts[c]["cards"] if x["mint"] == mint)
        d = self._gt(f"/tokens/{mint}", tries=1)
        a = (d or {}).get("data", {}).get("attributes", {})
        price = float(a["price_usd"]) if a.get("price_usd") else None
        value = price * raw / 10 ** int(card["decimals"]) if price is not None and card.get("decimals") is not None else None
        t = self.clock()
        rec = {"key": key, "attempt": len(self.cg.get(key, [])) + 1, "t": t, "iso": iso(t), "price_usd": price,
               "cg_value_usd": value, "reserve_usd": float(a["total_reserve_in_usd"]) if a.get("total_reserve_in_usd") else None}
        self.cg.setdefault(key, []).append(rec)
        self._append("e2_cg_value.jsonl", rec)

    # ---------- scheduler ----------
    def step(self):
        """Do the single most urgent due action. Returns True if it did something."""
        now = self.clock()
        cohorts_due = [c for c, off in enumerate(E2_COHORTS) if c not in self.cohorts and now >= self.t0 + off
                       and now >= self.page_tries.get(c, {}).get("next", 0)]
        for c in cohorts_due:
            if now >= self.t0 + E2_COHORTS[c] + COHORT_PRIORITY:
                self.e2_cohort_try(c)
                return True
        for k, off in enumerate(E1_ROUNDS):
            if k not in self.rounds and now >= self.t0 + off:
                self.e1_round(k)
                return True
        for c in cohorts_due:
            self.e2_cohort_try(c)
            return True
        for key, due, mint, raw in self.pending_quotes():
            if self.final(key):
                continue
            n = len(self.attempts.get(key, []))
            first = self.attempts[key][0]["t"] if n else due
            if now >= first + RETRY_OFFSETS[n]:
                self.quote(key, mint, raw, due)
                return True
        for key, mint, raw in self.cg_pending():
            last = self.cg.get(key, [])
            if not last or now >= last[-1]["t"] + 60:
                self.cg_value(key, mint, raw)
                return True
        return False

    def done(self):
        return (len(self.rounds) == len(E1_ROUNDS) and len(self.cohorts) == len(E2_COHORTS)
                and all(self.final(k) for k, *_ in self.pending_quotes()) and not list(self.cg_pending()))

    def status(self):
        keys = list(self.pending_quotes())
        fin = sum(1 for k, *_ in keys if self.final(k))
        miss = sum(1 for k, *_ in keys if self.final(k) and self.attempts[k][-1]["status"] == "error")
        skipped = sum(1 for r in self._read("e1_rounds.jsonl") if r.get("skipped_late"))
        return (f"T0 {iso(self.t0)} | E1 rounds {len(self.rounds)}/{len(E1_ROUNDS)} (skipped late {skipped}), traps {len(self.events)} | "
                f"E2 cohorts {len(self.cohorts)}/{len(E2_COHORTS)} | quotes final {fin}/{len(keys)}, missing {miss}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["start", "status"])
    ap.add_argument("--sig", help="memo transaction signature")
    ap.add_argument("--rpc", default=RPC)
    ap.add_argument("--force", action="store_true", help="start even if T0 + 5 min has passed (late rounds are skipped)")
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    args = ap.parse_args()
    os.makedirs(args.data, exist_ok=True)
    t0_file = os.path.join(args.data, "t0.json")
    if args.cmd == "status":
        if not os.path.exists(t0_file):
            sys.exit("not started")
        print(Collector(args.data, json.load(open(t0_file))["t0"], Net()).status())
        return
    if os.path.exists(t0_file):
        meta = json.load(open(t0_file))
        if args.sig and args.sig != meta["sig"]:
            sys.exit(f"data/ already belongs to memo {meta['sig']}")
        t0 = meta["t0"]
        print(f"resuming T0 {iso(t0)}", flush=True)
    else:
        if not args.sig:
            sys.exit("start needs --sig")
        h = prereg_hash()
        tx = None
        last_err = None
        for _ in range(36):  # a just-sent transaction takes a while to finalize; the public RPC also rate-limits
            try:
                tx = fetch_tx(args.sig, args.rpc)
            except Exception as e:
                tx, last_err = None, f"{type(e).__name__}: {e}"
            if tx:
                break
            time.sleep(5)
        if not tx:
            sys.exit(f"memo transaction {args.sig} not found after 3 minutes ({last_err or 'not finalized yet'}). "
                     f"Do not sign again. Retry: caffeinate -i python3 collect.py start --sig {args.sig}")
        t0 = t0_from_memo(tx, h)
        if time.time() > t0 + START_GRACE and not args.force:
            sys.exit(f"T0 {iso(t0)} passed more than 5 minutes ago: early E1 rounds would be skipped. Use --force to accept that.")
        json.dump({"t0": t0, "iso": iso(t0), "sig": args.sig, "sha256": h}, open(t0_file, "w"))
        print(f"memo ok: sha256:{h}, T0 {iso(t0)}", flush=True)
    col = Collector(args.data, t0, Net())
    if time.time() < t0:
        print(f"waiting for T0 {iso(t0)}", flush=True)
    last = 0.0
    while not col.done():
        did = col.step()
        if time.time() - last > 600:
            print(iso(time.time()), col.status(), flush=True)
            last = time.time()
        if not did:
            time.sleep(10)
    print("all tasks final:", col.status(), flush=True)


if __name__ == "__main__":
    main()
