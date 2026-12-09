# Long Tail Lab

What CoinGecko's chart says a Solana token holding is worth, against what a real Jupiter sell quote for the same token
amount returns. A command you can run on your own holdings, and pre-registered experiments on long-tail tokens.

## Check your own holdings (Python 3.9+, no installs, no wallet, no keys)

```
git clone https://github.com/plutohan/long-tail-lab && cd long-tail-lab
python3 check.py examples/holdings.csv           # table
python3 check.py examples/holdings.csv --json    # JSON for your own tooling
python3 check.py --mint <mint> --amount 1500000
```

`holdings.csv` is one `mint,amount` per line, amount in whole tokens. Each holding gets its CoinGecko onchain value
(amount x price) and a Jupiter sell quote into USDC for the same amount. `unsellable` (Jupiter no-route codes) counts
as 0; `missing` (quote failed 3 times for another reason) is never counted as 0 and is kept out of the totals.
Set `COINGECKO_DEMO_API_KEY` or `COINGECKO_PRO_API_KEY` to use your CoinGecko key; without one the public
GeckoTerminal endpoints (CoinGecko onchain data) are used.

Example run on 2026-12-09, six young trending tokens at about $500 of chart value each:

```
token                  amount  CoinGecko value     sell quote       gap  status
CLAUDIA             32547.306          $498.61        $497.03     -0.3%  ok
RUMORS           3650776.9531          $500.70        $476.91     -4.8%  ok
DIGS             3847388.8285          $506.11        $489.37     -3.3%  ok
Clownflare        8673100.656          $489.40        $463.05     -5.4%  ok
LAURA            1706772.2177          $499.74        $489.96     -2.0%  ok
ForeFork         1695069.9347          $483.41        $438.13     -9.4%  ok

paired holdings 6/6: CoinGecko value $2,977.97, sell quotes $2,854.45 (-4.2%)
```

The same check on 50M BONK, 2,000 JUP and 1,500 WIF came out at -0.4%.

## Pre-registered experiments

- `PREREG-v1.md`: the plan for two replications (E1 hold-vs-sell on below-par tokens, E2 youngest-trending cohorts).
  It is pre-registered by a Solana mainnet memo `longtail-lab prereg v1 sha256:<hash> t0:<YYYY-MM-DDTHH:MMZ>`,
  where T0 is at least 15 minutes after the memo's block time. No data is collected before T0.
- `collect.py`: runs the plan from T0. Unsellable quotes (Jupiter NO_ROUTES_FOUND, COULD_NOT_FIND_ANY_ROUTE,
  TOKEN_NOT_TRADABLE, ROUTE_PLAN_DOES_NOT_CONSUME_ALL_THE_AMOUNT) count as 0; any other failure is retried 5 times
  over 15 minutes and then marked MISSING, never 0. Trade-capped pressure counts are flagged. Resumable from its logs.
- `analyze.py`: the pre-registered comparisons, with paired exclusion of MISSING quotes and both bounds.
- `start.sh`: checks the hash and tests, signs the memo (T0 = 25 minutes after you confirm) and starts the collector.
- `test_collect.py`, `test_analyze.py`, `test_check.py`: offline tests (fake network and clock).
- `PILOT.md`: how `check.py` is tried with Solana engineers, and what counts as success.

```
python3 test_collect.py && python3 test_analyze.py && python3 test_check.py
shasum -a 256 PREREG-v1.md                     # must equal the hash in the memo
./start.sh                                     # or by hand:
solana transfer --with-memo "longtail-lab prereg v1 sha256:<hash> t0:<YYYY-MM-DDTHH:MMZ>" $(solana address) 0.000001 --allow-unfunded-recipient
caffeinate -i python3 collect.py start --sig <signature printed by the transfer>
python3 collect.py status
python3 analyze.py
```

Data sources: CoinGecko onchain API (GeckoTerminal endpoints, free tier) for selection and chart value; Jupiter Metis
`/swap/v1/quote` (lite-api) for realizable value. Quotes are what a sale would have returned at that moment, not executed trades.
