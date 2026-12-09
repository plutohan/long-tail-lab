# Long Tail Lab

Pre-registered experiments on Solana long-tail tokens: what CoinGecko's chart says a holding is worth, against what a
real Jupiter sell quote for the same token amount returns.

- `PREREG-v1.md`: the plan for two replications (E1 hold-vs-sell on below-par tokens, E2 youngest-trending cohorts).
  Its SHA-256 goes into a Solana mainnet memo before any data is collected; that block time is T0.
- `collect.py`: runs the plan from T0, resumable, with the missing-data rule (5 attempts over 15 minutes, then
  MISSING, never 0; only Jupiter `NO_ROUTES_FOUND` counts as 0) and the 300-trade cap check.
- `test_collect.py`: offline tests (fake network and clock).

```
python3 test_collect.py                       # offline tests
shasum -a 256 PREREG-v1.md                    # must equal the hash in the memo
caffeinate -i python3 collect.py start --sig <memo transaction signature>
python3 collect.py status
```

Data sources: CoinGecko onchain API (GeckoTerminal endpoints, free tier) for selection and chart value;
Jupiter lite-api quotes for realizable value. Quotes are what a sale would have returned at that moment, not executed trades.
