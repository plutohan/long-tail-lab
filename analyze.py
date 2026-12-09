#!/usr/bin/env python3
"""Long Tail Lab analysis for PREREG-v1, computed from the collector's logs in data/.

  python3 analyze.py [--data data] [--json]

MISSING quotes are excluded from both sides of each comparison (paired exclusion); totals are also given with every
MISSING quote set to 0 and set to its entry value, as bounds. Unsellable quotes count as 0.
"""
import argparse, json, os, statistics

HERE = os.path.dirname(os.path.abspath(__file__))
E1_H = (60, 180, 1440)
STRATUM_RESERVE = 20_000
STAKE = 20.0


def read(d, name):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(line) for line in f if line.strip()]


def finals(quotes):
    """key -> {"kind": ok|unsellable|missing|pending, "out": float or None, "late": bool}"""
    by = {}
    for q in quotes:
        by.setdefault(q["key"], []).append(q)
    out = {}
    for k, tries in by.items():
        last = tries[-1]
        if last["status"] in ("ok", "unsellable"):
            kind = last["status"]
        elif last.get("missing"):
            kind = "missing"
        else:
            kind = "pending"
        out[k] = {"kind": kind, "out": last["out"] if kind in ("ok", "unsellable") else None, "late": bool(tries[0].get("late"))}
    return out


def med(xs):
    return statistics.median(xs) if xs else None


def e1(events, fin, h, keep=lambda e: True, drop_late=False):
    rows, missing, pending, late_dropped = [], [], [], []
    for e in events:
        if not keep(e):
            continue
        f = fin.get(f"e1:{e['mint']}:{h}")
        if f is None or f["kind"] == "pending":
            pending.append(e["sym"])
            continue
        if drop_late and f["late"]:
            late_dropped.append(e["sym"])
            continue
        if f["kind"] == "missing":
            missing.append(e)
            continue
        rows.append((e, f["out"]))
    sell_now = sum(e["out0"] for e, _ in rows)
    hold = sum(o for _, o in rows)
    miss_entry = sum(e["out0"] for e in missing)
    rel = {b: [(o - e["out0"]) / e["out0"] for e, o in rows if e["bucket"] == b] for b in ("HOLD", "ASK", "SELL")}
    bucketed = [(e, o) for e, o in rows if e["bucket"]]
    rule = lambda ask_sell: sum(e["out0"] if (e["bucket"] == "SELL" or (e["bucket"] == "ASK" and ask_sell)) else o
                                for e, o in bucketed)
    hold_med = med(rel["HOLD"])
    return {
        "horizon_min": h, "n": len(rows), "missing": [e["sym"] for e in missing], "pending": pending, "late_dropped": late_dropped,
        "sell_all_at_entry": round(sell_now, 2), "hold_all": round(hold, 2),
        "hold_all_bounds": [round(hold, 2), round(hold + miss_entry, 2)],  # MISSING as 0 / as entry value
        "sell_all_at_entry_incl_missing": round(sell_now + miss_entry, 2),
        "bucket_n": {b: len(v) for b, v in rel.items()},
        "bucket_median_rel": {b: (round(med(v), 4) if v else None) for b, v in rel.items()},
        "rule_ask_sold": round(rule(True), 2), "rule_ask_held": round(rule(False), 2),
        "rule_scope": f"{len(bucketed)} bucketed traps (trade-capped or trades-missing traps excluded)",
        "replication_succeeds": (hold < sell_now and hold_med is not None and hold_med < 0) if rows else None,
    }


def e2(cohorts, fin, cg, drop_late=False):
    cgv = {}
    for r in cg:
        if r["cg_value_usd"] is not None and r["key"] not in cgv:
            cgv[r["key"]] = r
    per, totals, missing, pending, late_dropped, far = [], {}, [], [], [], []
    for c, rec in sorted(cohorts.items()):
        got = []
        for card in rec["cards"]:
            key = f"e2:{c}:{card['mint']}"
            f = fin.get(key)
            if f is None or f["kind"] == "pending":
                pending.append(card["sym"])
                continue
            if drop_late and (f["late"] or rec.get("late")):
                late_dropped.append(card["sym"])
                continue
            if f["kind"] == "missing":
                missing.append(card["sym"])
                continue
            got.append(f["out"])
            per.append(f["out"] / STAKE)
            v = cgv.get(key)
            if v is not None:
                q = f["out"]
                away = (abs(v["cg_value_usd"] - q) / q > 0.5) if q > 0 else v["cg_value_usd"] > 0
                if away:
                    far.append({"sym": card["sym"], "cohort": c, "quote": round(q, 4), "cg_value": round(v["cg_value_usd"], 4),
                                "reserve_usd": v.get("reserve_usd")})
        n_missing = sum(1 for card in rec["cards"] if fin.get(f"e2:{c}:{card['mint']}", {}).get("kind") == "missing")
        totals[c] = {"cards": len(rec["cards"]), "valued": len(got), "total": round(sum(got), 2), "stake": STAKE * len(got),
                     "bounds_missing_0_or_stake": [round(sum(got), 2), round(sum(got) + STAKE * n_missing, 2)],
                     "late": rec.get("late"), "incomplete_pages": rec.get("incomplete_pages")}
    m = med(per)
    return {"n": len(per), "median_value_per_stake": round(m, 4) if m is not None else None, "cohorts": totals,
            "missing": missing, "pending": pending, "late_dropped": late_dropped, "cg_far_from_quote": far,
            "expectation_met": (m is not None and m < 1 and all(t["total"] < t["stake"] for t in totals.values() if t["valued"]))
            if per else None}


def analyze(d):
    events = read(d, "e1_events.jsonl")
    fin = finals(read(d, "quotes.jsonl"))
    cohorts = {c["cohort"]: c for c in read(d, "e2_cohorts.jsonl")}
    cg = read(d, "e2_cg_value.jsonl")
    big = lambda e: e["reserve_usd"] >= STRATUM_RESERVE
    return {
        "E1": {
            "traps": len(events),
            "primary": e1(events, fin, 180),
            "secondary": {"+60": e1(events, fin, 60), "+24h": e1(events, fin, 1440),
                          "stratum_20k_+180": e1(events, fin, 180, keep=big)},
            "sensitivity_without_late_+180": e1(events, fin, 180, drop_late=True),
        },
        "E2": {"primary": e2(cohorts, fin, cg), "sensitivity_without_late": e2(cohorts, fin, cg, drop_late=True)},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = analyze(a.data)
    if a.json:
        print(json.dumps(r, indent=1))
        return
    p = r["E1"]["primary"]
    print(f"E1 traps {r['E1']['traps']} | +180 min: sell-all-at-entry {p['sell_all_at_entry']} vs hold-all {p['hold_all']} "
          f"(n {p['n']}, missing {len(p['missing'])}, pending {len(p['pending'])}) | HOLD median {p['bucket_median_rel']['HOLD']} "
          f"| replication succeeds: {p['replication_succeeds']}")
    q = r["E2"]["primary"]
    print(f"E2 tokens {q['n']} | median value per $20 {q['median_value_per_stake']} | cohorts "
          + ", ".join(f"{c}: {t['total']}/{t['stake']:.0f}" for c, t in q["cohorts"].items())
          + f" | CoinGecko >50% from quote: {len(q['cg_far_from_quote'])} | expectation met: {q['expectation_met']}")


if __name__ == "__main__":
    main()
