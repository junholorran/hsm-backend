# Origin evidence shadow — 01 Jan 2027

Base: f84de7b944f4f5cb5eb92fc5e04be78b26ea42d0.
Adds one diagnostic to the existing KAIROS_SETUP_EVIDENCE_SHADOW log, using the
original event confirmation time, not the later scanner clock. No detector,
Telegram message, entry authorization, gate, stop, target, execution, or
deployment changes. No extra exchange calls. The origin is provided by the
existing engine; this is not an independent proof of the complete setup.

Native Bybit reproduction, UTC (known cases, not unseen holdout):

| Pair | TF | Ready | Production sequence | FVG | Stop | Origin evidence |
|---|---|---|---|---|---|---|
| BTC | M1 | 21:09 | bd9898d8423f0f3f | 48478.3–48753.6 | 48847.4 | ROMPIMENTO_ANTECIPADO |
| BTC | M5 | 21:15 | bd9898d8423f0f3f | 48473.8–48737.9 | 48957.1 | ROMPIMENTO_ANTECIPADO |
| BTC | M15 | 21:30 | bd9898d8423f0f3f | 48455.6–48653.2 | 49148.2 | ROMPIMENTO_ANTECIPADO |
| BNB | M5 | 21:15 | d3c76beeebc38710 | 459.62–461.46 | 463.46 | REACAO_POI |
| BNB | M15 | 21:45 | d3c76beeebc38710 | 456.02–458.02 | 464.15 | REACAO_POI |
| ETH | M1 | 22:44 | 4274325157c5bf40 | 1559.72–1567.70 | 1573.1 | CONTINUACAO_ACEITACAO |

BTC H1 closed below the bullish origin only at 22:00. BNB used a prior
confirmed H4 IFVG. ETH accepted below PDL 1576.32 with a fresh retest
confirmed at 22:25. The replay supplies the logged origin map or level
rather than rerunning the whole HTF inventory. All six zones and IDs match
the live ACK. Retest or real fill is not inferred. Classifying an origin
does not authorize a trade.

Validation: clean baseline 562 tests and 83 subtests; after diagnostic and
regressions 579 tests and 83 subtests passed. The new observe regression
failed before integration and passed afterward. Known examples are used for
regression coverage, not profitability. Additional out-of-sample macro-to-micro
evaluation and lifecycle audits are still needed before promoting any rule.
