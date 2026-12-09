# Pilot: check.py with Solana engineers (2026-12-10 to 2026-12-14)

Goal: two or three Solana engineers who already track token holdings in their own code (bots, dashboards, treasury
scripts) install `check.py` from the README, run it on their own mint and amount list, and use the JSON in their own
tooling. Every blocker they hit is logged and fixed the same day.

Success, decided before the first session: at least 2 concrete blockers or requests from participants, and at least
1 participant re-running it later on their own, for their own reason (a re-run I ask for does not count).
If that does not happen, this is reported as a usability test, not a pilot.

## First message (edit the bracketed parts)

> Hi [name], could you spare 20 minutes this week to try a small Solana CLI on tokens your [bot / dashboard] already
> tracks? It compares CoinGecko's value with a Jupiter sell quote for the same amount, keeps unsellable and missing
> quotes apart, and prints JSON. You'd install from the README, run your own mint list and pipe the JSON into your
> script. No trades, no wallet, no keys. I'll fix any blocker the same day. Would [day] at [time] Dubai time work?

## Session (screen share, about 20 minutes)

1. They start from the README with no help. Note the time at each step: clone, first command, first table, first JSON
   in their own code.
2. Help only when they are stuck for more than 2 minutes, and log exactly where.
3. Ask: which number would you act on, and what is missing for you to use this next week?
4. Ask for consent to quote them (name, handle or anonymous) and to keep a screenshot.

## Log (one block per participant)

```
participant: P1 (consent: anonymous / handle / name)
what they build:
session: date, start time
clone -> first table: __ min        first table -> JSON in their code: __ min
blockers (where, what they did, whether I helped):
requests:
fixed: commit, date, what changed
re-use on their own: date, what for, evidence (message, PR, screenshot)
```

## Rules

- No wallet addresses or holdings from participants go into the repo unless they say so.
- A quote is what a sale would have returned at that moment, not an executed trade. Say so if they read it otherwise.
- The pre-registered experiment (PREREG-v1.md) is not changed by anything learned here.
