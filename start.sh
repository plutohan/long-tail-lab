#!/bin/bash
# Signs the PREREG-v1 memo on Solana and starts the collector in this terminal (about 72.5 hours).
#   ./start.sh
# T0 is set to 25 minutes after you confirm, so it is always at least 15 minutes after the memo's block time.
# Keep the Mac on power and awake until the collector prints "all tasks final". If it stops, resume with:
#   caffeinate -i python3 collect.py start
# Testing only: SOLANA_FLAGS="-u <url> -k <keypair>" and COLLECT_FLAGS="--rpc <url> --data <dir>" point both at another cluster.
set -euo pipefail
cd "$(dirname "$0")"

WANT=644758f2816aa06bbd328d00ccd84100654a142bd328294ea5459d7a0afc0e37
SOLANA_FLAGS=${SOLANA_FLAGS:-}
COLLECT_FLAGS=${COLLECT_FLAGS:-}
DATA_T0=$(python3 -c 'import sys; a=sys.argv[1:]; print(a[a.index("--data")+1] if "--data" in a else "data")' $COLLECT_FLAGS)/t0.json

H=$(shasum -a 256 PREREG-v1.md | cut -d' ' -f1)
if [ "$H" != "$WANT" ]; then echo "PREREG-v1.md hash is $H, expected $WANT. Stop."; exit 1; fi
if [ -e "$DATA_T0" ]; then echo "Already started ($DATA_T0 exists). Resume with: caffeinate -i python3 collect.py start $COLLECT_FLAGS"; exit 1; fi
if [ -s memo-signature.txt ]; then
  echo "A memo was already signed: $(cat memo-signature.txt). Do not sign again. Start or resume with:"
  echo "  caffeinate -i python3 collect.py start --sig $(cat memo-signature.txt) $COLLECT_FLAGS"; exit 1
fi
if ! python3 test_collect.py >/dev/null 2>&1 || ! python3 test_analyze.py >/dev/null 2>&1; then echo "Offline tests failed. Stop."; exit 1; fi

ADDR=$(solana $SOLANA_FLAGS address)
CHECK_RPC=$(python3 -c 'import sys; a=sys.argv[1:]; print(a[a.index("--rpc")+1] if "--rpc" in a else "https://api.mainnet-beta.solana.com")' $COLLECT_FLAGS)
# Guard on the chain, not only on files in this folder: refuse if this wallet already carries a prereg memo.
EXISTING=$(python3 -c '
import json, sys, urllib.request
addr, rpc = sys.argv[1], sys.argv[2]
body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress", "params": [addr, {"limit": 200}]}).encode()
req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": "longtail-lab"})
res = json.load(urllib.request.urlopen(req, timeout=30))
if "result" not in res:
    sys.exit("rpc error: " + str(res.get("error"))[:200])
hits = [s["signature"] for s in res["result"] if s.get("memo") and "longtail-lab prereg v1" in s["memo"]]
print(hits[0] if hits else "")
' "$ADDR" "$CHECK_RPC") || { echo "Could not check the wallet's past memos. Not signing."; exit 1; }
if [ -n "$EXISTING" ]; then
  echo "This wallet already signed a prereg memo: $EXISTING. Do not sign again. Start or resume with:"
  echo "  caffeinate -i python3 collect.py start --sig $EXISTING $COLLECT_FLAGS"; exit 1
fi
BAL=$(solana $SOLANA_FLAGS balance | cut -d' ' -f1)
if ! python3 -c "import sys; sys.exit(0 if float('$BAL') >= 0.0001 else 1)"; then
  echo "Wallet $ADDR has $BAL SOL. Send it at least 0.001 SOL for the fee, then run ./start.sh again."; exit 1
fi
if [ -n "$SOLANA_FLAGS" ]; then echo "cluster: (test) $SOLANA_FLAGS"; else echo "cluster: $(solana config get | grep 'RPC URL' | tr -s ' ')"; fi
echo "wallet:  $ADDR ($BAL SOL). This address and the memo become public on-chain, permanently."
echo "memo:    longtail-lab prereg v1 sha256:$H t0:<25 minutes after you confirm>"
read -r -p "Sign this memo now? Type yes: " ANSWER
if [ "$ANSWER" != "yes" ]; then echo "Not signed."; exit 1; fi

T0=$(python3 -c 'import datetime as d; t=d.datetime.now(d.timezone.utc)+d.timedelta(minutes=25); print(t.strftime("%Y-%m-%dT%H:%MZ"))')
MEMO="longtail-lab prereg v1 sha256:$H t0:$T0"
echo "signing: $MEMO"
set +e
OUT=$(solana $SOLANA_FLAGS transfer --with-memo "$MEMO" "$ADDR" 0.000001 --allow-unfunded-recipient 2>&1)
RC=$?
set -e
echo "$OUT"
SIG=$(echo "$OUT" | grep -oE '[1-9A-HJ-NP-Za-km-z]{80,90}' | tail -1 || true)
if [ -n "$SIG" ]; then echo "$SIG" > memo-signature.txt; fi
if [ $RC -ne 0 ]; then
  if [ -n "$SIG" ]; then
    echo "The transfer reported an error after printing signature $SIG, so it may have landed. Do not sign again."
    echo "Check it on an explorer, then: caffeinate -i python3 collect.py start --sig $SIG $COLLECT_FLAGS"
  else
    echo "The transfer failed before printing a signature. Check the wallet's recent transactions before signing again."
  fi
  exit 1
fi
if [ -z "$SIG" ]; then echo "Could not read the signature from the output above. Do not sign again; start by hand: caffeinate -i python3 collect.py start --sig <signature>"; exit 1; fi
echo "signature saved to memo-signature.txt. Starting the collector; it waits until T0 $T0."
exec caffeinate -i python3 collect.py start --sig "$SIG" $COLLECT_FLAGS
