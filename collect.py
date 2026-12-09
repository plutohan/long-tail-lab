#!/usr/bin/env python3
"""Long Tail Lab collector: runs PREREG-v1 (E1 and E2) from time zero T0, the block time of the memo that
carries the pre-registration hash.

  python3 collect.py start --sig <memo tx signature>   # checks the memo carries sha256(PREREG-v1.md), T0 = its block time
  python3 collect.py run --t0 2026-12-10T09:00:00Z      # same, with T0 given directly (runs until about T0 + 72.5 h)
  python3 collect.py status

Resumable: every action is appended to JSONL files in data/, and on restart the schedule is rebuilt from them,
so a crash or a reboot never repeats an E1 round, an E2 cohort or a final quote. Keep the machine awake
(for example `caffeinate -i python3 collect.py run --t0 ...`): a round missed while asleep is logged as skipped.
"""
import argparse, datetime, json, os, sys, time, urllib.error, urllib.request

GT = "https://api.geckoterminal.com/api/v2/networks/solana"
JUP = "https://lite-api.jup.ag/swap/v1/quote"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL = "So11111111111111111111111111111111111111112"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
SKIP_MINTS = {USDC, SOL, USDT}
UA = {"User-Agent": "research-script", "Accept": "application/json"}

RETRY_OFFSETS = (0, 60, 180, 420, 900)      # missing-data rule: 5 attempts over 15 minutes
E1_ROUNDS = tuple(i * 300 for i in range(13))  # polls at T0, T0+5 min, ..., T0+60 min
E1_ROUND_GRACE = 300                         # a round more than 5 min late is skipped, not run outside its slot
E1_HORIZONS_MIN = (60, 180, 1440)
E2_COHORTS = (0, 86400, 172800)              # T0, T0+24 h, T0+48 h
E2_READ = 86400                              # each cohort is read 24 h after it was taken
LATE = 1800                                  # PREREG: cohorts and E2 reads within 30 minutes
STAKE_USDC = 20
COHORT_SIZE = 10
TRAP_RATIO = 0.97
TRADE_CAP = 300


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_t0(s):
    if s.replace(".", "", 1).isdigit():
        return float(s)
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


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


RPC = "https://api.mainnet-beta.solana.com"
PREREG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREREG-v1.md")


def prereg_hash(path=PREREG):
    import hashlib
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def t0_from_memo(tx, want_hash):
    """tx: getTransaction result. Returns the block time if a memo log line carries the hash, else raises."""
    if not tx or tx.get("meta") is None or tx["meta"].get("err") is not None:
        raise SystemExit("memo transaction not found or failed")
    logs = [l for l in tx["meta"].get("logMessages") or [] if "Memo" in l]
    if not any(f"sha256:{want_hash}" in l for l in logs):
        raise SystemExit(f"memo does not carry sha256:{want_hash}; memo logs: {logs}")
    if not tx.get("blockTime"):
        raise SystemExit("transaction has no block time yet")
    return float(tx["blockTime"])


def fetch_tx(sig):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                       "params": [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "finalized"}]}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json", **UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("result")


def classify_quote(status, body):
    """ok (with outAmount), noroute (Jupiter says NO_ROUTES_FOUND, counts as 0) or error (retry, then MISSING)."""
    if status == 200 and isinstance(body, dict) and body.get("outAmount") is not None:
        return "ok"
    if isinstance(body, dict) and body.get("errorCode") == "NO_ROUTES_FOUND":
        return "noroute"
    return "error"


class Collector:
    def __init__(self, data_dir, t0, net, clock=time.time):
        self.dir, self.t0, self.net, self.clock = data_dir, t0, net, clock
        os.makedirs(data_dir, exist_ok=True)
        self.rounds = {r["round"] for r in self._read("e1_rounds.jsonl")}
        self.seen = {r["mint"] for r in self._read("e1_seen.jsonl")}
        self.events = self._read("e1_events.jsonl")
        self.cohorts = {c["cohort"]: c for c in self._read("e2_cohorts.jsonl")}
        self.attempts = {}
        for q in self._read("quotes.jsonl"):
            self.attempts.setdefault(q["key"], []).append(q)
        self.cg_done = {r["key"] for r in self._read("e2_cg_value.jsonl")}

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

    def _gt(self, path, tries=3):
        for _ in range(tries):
            status, body, err = self.net.get(GT + path)
            if status == 200 and body is not None:
                return body
        return None

    def _quick_quote(self, url, tries=3):
        """Entry and buy quotes are taken at observation time, so they get a few quick tries only."""
        for _ in range(tries):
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
        n_new = n_traps = 0
        for path in pages:
            d = self._gt(path)
            if not d:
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
        self._append("e1_rounds.jsonl", {"round": k, "iso": iso(self.clock()), "new_tokens": n_new, "traps": n_traps})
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
        if kind == "noroute":
            return False, "no_route_at_entry"
        out0 = int(body["outAmount"]) / 1e6
        if out0 / 1000 >= TRAP_RATIO:
            return False, "not_trap"
        t = self.clock()
        thr = max(200, int(reserve * 0.01))
        tr = self._gt(f"/pools/{a['address']}/trades?trade_volume_in_usd_greater_than={thr}")
        trades = (tr or {}).get("data", [])
        stamps = [datetime.datetime.fromisoformat(x["attributes"]["block_timestamp"].replace("Z", "+00:00")).timestamp()
                  for x in trades]
        sells = sum(1 for x, s in zip(trades, stamps) if t - 10800 <= s <= t and x["attributes"]["kind"] == "sell")
        buys = sum(1 for x, s in zip(trades, stamps) if t - 10800 <= s <= t and x["attributes"]["kind"] == "buy")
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
    def e2_cohort(self, c):
        t = self.clock()
        rows = {}
        for p in range(1, 6):
            d = self._gt(f"/trending_pools?page={p}&duration=24h&include=base_token")
            if not d:
                continue
            toks = {x["id"]: x["attributes"] for x in d.get("included", []) if x.get("type") == "token"}
            for pool in d.get("data", []):
                a = pool["attributes"]
                ta = toks.get(pool["relationships"]["base_token"]["data"]["id"])
                if not ta or ta.get("address") in SKIP_MINTS or not a.get("pool_created_at") or not a.get("base_token_price_usd"):
                    continue
                created = datetime.datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00")).timestamp()
                row = {"mint": ta["address"], "sym": ta.get("symbol"), "decimals": ta.get("decimals"), "pool": a["address"],
                       "age_h": round((t - created) / 3600, 2), "reserve_usd": float(a.get("reserve_in_usd") or 0),
                       "price_usd": float(a["base_token_price_usd"])}
                if row["mint"] not in rows or row["reserve_usd"] > rows[row["mint"]]["reserve_usd"]:
                    rows[row["mint"]] = row
        cards, skipped = [], []
        for r in sorted(rows.values(), key=lambda r: r["age_h"]):
            if len(cards) >= COHORT_SIZE:
                break
            kind, body = self._quick_quote(f"{JUP}?inputMint={USDC}&outputMint={r['mint']}&amount={STAKE_USDC * 10**6}&slippageBps=300")
            if kind != "ok":
                skipped.append({"sym": r["sym"], "mint": r["mint"], "why": "no buy route" if kind == "noroute" else "buy quote missing"})
                continue
            cards.append(dict(r, buy_out=int(body["outAmount"])))
        rec = {"cohort": c, "t": t, "iso": iso(t), "late": t > self.t0 + E2_COHORTS[c] + LATE,
               "unique_tokens": len(rows), "cards": cards, "skipped": skipped}
        self._append("e2_cohorts.jsonl", rec)
        self.cohorts[c] = rec

    # ---------- quotes with the missing-data rule ----------
    def pending_quotes(self):
        """(key, due time, mint, raw amount) for every outcome quote the pre-registration asks for."""
        for e in self.events:
            for h in E1_HORIZONS_MIN:
                yield f"e1:{e['mint']}:{h}", e["t"] + h * 60, e["mint"], e["raw"]
        for c, rec in self.cohorts.items():
            for card in rec["cards"]:
                yield f"e2:{c}:{card['mint']}", rec["t"] + E2_READ, card["mint"], card["buy_out"]

    def final(self, key):
        tries = self.attempts.get(key, [])
        return bool(tries) and (tries[-1]["status"] in ("ok", "noroute") or len(tries) >= len(RETRY_OFFSETS))

    def quote(self, key, mint, raw, due):
        tries = self.attempts.setdefault(key, [])
        t = self.clock()
        status, body, err = self.net.get(f"{JUP}?inputMint={mint}&outputMint={USDC}&amount={raw}&slippageBps=300")
        kind = classify_quote(status, body)
        rec = {"key": key, "attempt": len(tries) + 1, "t": t, "iso": iso(t), "late": t > due + LATE if len(tries) == 0 else None,
               "status": kind, "http": status,
               "out": int(body["outAmount"]) / 1e6 if kind == "ok" else (0.0 if kind == "noroute" else None),
               "impact": body.get("priceImpactPct") if kind == "ok" else None,
               "err": None if kind == "ok" else (err or json.dumps(body)[:200] if body else err)}
        if kind == "error" and len(tries) + 1 >= len(RETRY_OFFSETS):
            rec["missing"] = True
        tries.append(rec)
        self._append("quotes.jsonl", rec)
        if key.startswith("e2:") and key not in self.cg_done and len(tries) == 1:
            self._e2_cg_value(key, mint, raw)

    def _e2_cg_value(self, key, mint, raw):
        c = int(key.split(":")[1])
        card = next(x for x in self.cohorts[c]["cards"] if x["mint"] == mint)
        d = self._gt(f"/tokens/{mint}")
        a = (d or {}).get("data", {}).get("attributes", {})
        price = float(a["price_usd"]) if a.get("price_usd") else None
        value = price * raw / 10 ** int(card["decimals"]) if price is not None and card.get("decimals") is not None else None
        self._append("e2_cg_value.jsonl", {"key": key, "iso": iso(self.clock()), "price_usd": price, "cg_value_usd": value,
                                            "reserve_usd": float(a["total_reserve_in_usd"]) if a.get("total_reserve_in_usd") else None})
        self.cg_done.add(key)

    # ---------- scheduler ----------
    def step(self):
        """Do the single most urgent due action. Returns True if it did something."""
        now = self.clock()
        for k, off in enumerate(E1_ROUNDS):
            if k not in self.rounds and now >= self.t0 + off:
                self.e1_round(k)
                return True
        for c, off in enumerate(E2_COHORTS):
            if c not in self.cohorts and now >= self.t0 + off:
                self.e2_cohort(c)
                return True
        for key, due, mint, raw in self.pending_quotes():
            if self.final(key):
                continue
            n = len(self.attempts.get(key, []))
            first = self.attempts[key][0]["t"] if n else due
            if now >= first + RETRY_OFFSETS[n]:
                self.quote(key, mint, raw, due)
                return True
        return False

    def done(self):
        return (len(self.rounds) == len(E1_ROUNDS) and len(self.cohorts) == len(E2_COHORTS)
                and all(self.final(k) for k, *_ in self.pending_quotes()))

    def status(self):
        keys = list(self.pending_quotes())
        fin = sum(1 for k, *_ in keys if self.final(k))
        miss = sum(1 for k, *_ in keys if self.final(k) and self.attempts[k][-1]["status"] == "error")
        return (f"T0 {iso(self.t0)} | E1 rounds {len(self.rounds)}/{len(E1_ROUNDS)}, traps {len(self.events)} | "
                f"E2 cohorts {len(self.cohorts)}/{len(E2_COHORTS)} | quotes final {fin}/{len(keys)}, missing {miss}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["start", "run", "status"])
    ap.add_argument("--sig", help="memo transaction signature (start)")
    ap.add_argument("--t0", help="memo block time, ISO 8601 UTC or unix seconds (stored in data/t0.json on first run)")
    ap.add_argument("--data", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    args = ap.parse_args()
    os.makedirs(args.data, exist_ok=True)
    t0_file = os.path.join(args.data, "t0.json")
    if args.cmd == "start":
        if not args.sig:
            sys.exit("start needs --sig")
        h = prereg_hash()
        t0 = t0_from_memo(fetch_tx(args.sig), h)
        print(f"memo ok: sha256:{h} at {iso(t0)}", flush=True)
        args.t0, args.cmd = str(t0), "run"
        if not os.path.exists(t0_file):
            json.dump({"t0": t0, "iso": iso(t0), "sig": args.sig, "sha256": h}, open(t0_file, "w"))
    if os.path.exists(t0_file):
        t0 = json.load(open(t0_file))["t0"]
        if args.t0 and abs(parse_t0(args.t0) - t0) > 1:
            sys.exit(f"data/ already belongs to T0 {iso(t0)}; refusing a different --t0")
    elif args.t0:
        t0 = parse_t0(args.t0)
        json.dump({"t0": t0, "iso": iso(t0)}, open(t0_file, "w"))
    else:
        sys.exit("--t0 is required on the first run")
    col = Collector(args.data, t0, Net())
    if args.cmd == "status":
        print(col.status())
        return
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
