# Long Tail Lab

Pre-registered experiments on Solana long-tail tokens: what CoinGecko's chart says a holding is worth, against what a
real Jupiter sell quote for the same token amount returns.

- `PREREG-v1.md`: the plan for two replications (E1 hold-vs-sell on below-par tokens, E2 youngest-trending cohorts).
  It is pre-registered by a Solana mainnet memo `longtail-lab prereg v1 sha256:<hash> t0:<YYYY-MM-DDTHH:MMZ>`,
  where T0 is at least 15 minutes after the memo's block time. No data is collected before T0.
- `collect.py`: runs the plan from T0. Unsellable quotes (Jupiter NO_ROUTES_FOUND, COULD_NOT_FIND_ANY_ROUTE,
  TOKEN_NOT_TRADABLE, ROUTE_PLAN_DOES_NOT_CONSUME_ALL_THE_AMOUNT) count as 0; any other failure is retried 5 times
  over 15 minutes and then marked MISSING, never 0. Trade-capped pressure counts are flagged. Resumable from its logs.
- `analyze.py`: the pre-registered comparisons, with paired exclusion of MISSING quotes and both bounds.
- `test_collect.py`, `test_analyze.py`: offline tests (fake network and clock).

```
python3 test_collect.py && python3 test_analyze.py
shasum -a 256 PREREG-v1.md                     # must equal the hash in the memo
solana transfer --with-memo "longtail-lab prereg v1 sha256:<hash> t0:<YYYY-MM-DDTHH:MMZ>" $(solana address) 0.000001 --allow-unfunded-recipient
caffeinate -i python3 collect.py start --sig <signature printed by the transfer>
python3 collect.py status
python3 analyze.py
```

Data sources: CoinGecko onchain API (GeckoTerminal endpoints, free tier) for selection and chart value; Jupiter Metis
`/swap/v1/quote` (lite-api) for realizable value. Quotes are what a sale would have returned at that moment, not executed trades.
