# Long Tail Lab: pre-registration v1 (two replications)

Status: DRAFT until its SHA-256 is written in a Solana mainnet memo. Time zero (T0) for both experiments is the block time of that memo transaction. No data for either experiment is collected before T0.

Data sources. Selection and chart value: CoinGecko onchain API (GeckoTerminal endpoints `/networks/solana/trending_pools`, `/new_pools`, `/pools/{pool}/trades`, `/tokens/{mint}`). Realizable value: Jupiter lite-api `/swap/v1/quote` with slippageBps=300, quoting the SAME raw token amount at every horizon.

Missing-data rule (both experiments). An HTTP error, timeout or empty reply is retried up to 5 times over 15 minutes. A quote still missing after that is MISSING: listed by name, excluded from the totals, never counted as 0. Only a Jupiter reply whose errorCode is NO_ROUTES_FOUND counts as 0 USDC. Totals are also reported with every MISSING quote set to 0 and set to its entry value, as bounds.

Trade-cap rule (E1). The pool-trades call returns at most 300 trades. For each token record how many trades came back and the oldest trade time. If 300 came back and the oldest is later than t-180 min, its large-sell count is a lower bound: the token is reported but excluded from the bucket analysis.

## E1. Does holding a below-par long-tail token for a better price lose money? (replicates a 2026-12-08 test)

Sample: Solana tokens first seen in trending_pools pages 1-3 and new_pools pages 1-2, polled every 5 minutes from T0 to T0+60 min; each token once, at first observation. A token is a trap if a Jupiter quote selling $1,000 worth (at the pool's CoinGecko price) returns less than 97% of $1,000; non-traps and tokens with no route at entry are dropped.
Pressure: large sells (volume >= max($200, 1% of pool reserve)) in that pool in the 180 minutes before observation. Buckets: <= 2 HOLD, 3-9 ASK, >= 10 SELL.
Outcome: USDC for the same raw amount at +60 min, +180 min and +24 h.
Primary (at +180 min): (a) total USDC over all traps if sold at entry versus if held; (b) median of (later - entry)/entry in the HOLD bucket.
The first test found hold-all below sell-all (55,013 vs 62,126 USDC of 95 traps at +180 min) and a negative HOLD median. The replication SUCCEEDS if (a) hold-all < sell-all-at-entry and (b) the HOLD median < 0. It FAILS otherwise. Either way it is reported.
Secondary: the same at +60 min and +24 h; the same for traps whose pool reserve is at least $20,000; the rule's totals (ASK sold, ASK held).

## E2. What is a $20 buy of each of the 10 youngest trending tokens worth a day later? (replicates a 2026-12-08 cohort)

Cohorts: three, taken at T0, T0+24 h and T0+48 h (each within 30 minutes of that time). Each cohort: trending_pools pages 1-5 (duration 24h), unique base tokens (deepest pool per token, SOL/USDC/USDT excluded), sorted by pool age, youngest first; the first 10 that Jupiter can buy with 20 USDC (a buy quote exists). Record the raw token amount each $20 buy returns.
Outcome: USDC from a sell quote for that exact amount 24 h after its cohort (within 30 minutes). Also recorded: the CoinGecko token-price value of the same amount at that time.
Primary: the median of (sell quote / 20) over all 30 tokens, and each cohort's total against its $200. The first cohort returned $78.55 for $200 after 19.6 h. Directional expectation: median < 1 and every cohort total < $200. Reported as is.
Descriptive: how many of the 30 have a CoinGecko value more than 50% away from their real sell quote, with each one's pool reserve (the first cohort had one drained pool whose last trade implied $916,374 while the quote was $0.09).

## Limits written in advance
One week, small samples, one venue for realizable value. A Jupiter quote is what a sell would have returned at that moment, not an executed trade. Results are evidence about these samples, not about all Solana tokens.
