# Telegram bots

Stake DAO Telegram bots, scheduled by GitHub Actions. Each cron requires its `BOT_CRON_*` repository variable to equal `true`. Workflows also support manual dispatch.

## Bots

Entrypoints are relative to `script/bots/`. All schedules use UTC.

| Workflow | Entrypoint | State | Cron |
| --- | --- | --- | --- |
| `asdcrv.yml` | `asdcrv/main.py` | Redis | `*/5 * * * *` |
| `curve-pools.yml` | `curve/pools/main.py` | Redis | `*/5 * * * *` |
| `daily-recap.yml` | `daily/lockers/main.py`, `staking_v2_daily/main.py`, `morpho_daily/main.py` | Redis | `0 11 * * *` |
| `morpho.yml` | `morpho/main.py` | Redis | `*/5 * * * *` |
| `onlyboost_v2.yml` | `onlyboost_v2/main.py` | Redis | `*/5 * * * *` |
| `vlcvx-delegation.yml` | `vlcvx_delegation/main.py` | Redis | `*/5 * * * *` |
| `vlsdt.yml` | `vlsdt/main.py` | Redis | `*/5 * * * *` |
| `votemarket-incentives.yml` | `votemarket_incentives/main.py` | Redis | `*/5 * * * *` |
| `votemarket-v2.yml` | `votemarket/v2/votemarket.py` | Redis | `*/10 * * * *` |

Cron variables follow the workflow name in uppercase with hyphens replaced by underscores, such as `BOT_CRON_CURVE_POOLS` and `BOT_CRON_VOTEMARKET_V2`.

### Morpho data

The activity bot and daily recap use the public Morpho Read REST API; no Morpho
API key is required. Supply and borrow APYs are realized six-hour averages,
excluding rewards. The collateral APR still comes from Stake DAO Data Hub.
Missing APYs are omitted from activity alerts and shown as unavailable in the recap.

Morpho's REST API leaves Merkl rewards out, so the supply APY adds them back:
for each vault, the reward APR of every Merkl opportunity targeting the vault,
averaged over the last six complete hourly buckets, from the public Merkl API
(no API key). Messages show the total with its parts, such as
`10.74% (5.49% + 5.25% rewards)`. When Merkl cannot be read, the native APY is
shown alone and marked `(excl. rewards)`. Rewards a vault earns through its
allocations rather than through a campaign on the vault itself are not counted.
The borrow APY never included rewards.

Market discovery follows all Ethereum REST pages and checks collateral tokens
on-chain for `REWARD_VAULT()` and Stake DAO metadata. It retains the V1 supply
queue discovery too. This replaces GraphQL's capped text search. Anyone can
create a Morpho market, so a token whose name, symbol or decimals cannot be read
is skipped instead of failing the run.

Daily USD TVL uses raw vault assets, the underlying token's decimals and its
Morpho spot price. Yesterday's TVL uses the latest hourly balance at or before
24 hours ago (at most one hour older), priced at that snapshot's timestamp by
the existing historical price service. The portfolio delta is omitted if any
vault lacks that history or historical price. Missing current TVL prevents
publishing a partial recap.

### Vote reminder — staged, not scheduled

`script/bots/snapshot/delegation_reminder.py` is ported from `automation-jobs`
at `d758de68fc23c21051f4dcbf1d53d103b197ec23`, with its on-chain regression tests
and the two read-only Convex voting ABIs. It announces new Snapshot/Convex
proposals and sends 24h/2h reminders for votes the delegate has not cast.
It reuses this repository's Telegram delivery, Redis client and RPC failover.

There is deliberately no workflow or schedule for this entrypoint here yet.
`stake-dao/api/.github/workflows/vote_reminder.yml` remains the live caller.
Do not run this copy alongside it. The live caller may not consult the new
Snapshot receipts. A separately approved cutover must stop the old caller before
starting the new one and preserve Redis database 0 and its existing keys:

- `delegation_reminder_timestamp` (Snapshot watermark)
- `delegation_reminder_onchain_timestamp` (Convex watermark)
- `delegation_reminder_alerted_proposals` (announced proposal IDs)
- `delegation_reminder_onchain_sent:*` (confirmed reminders and `:inflight` leases)
- `delegation_reminder_snapshot_sent:*` (new, separate receipts per proposal and 24h/2h reminder)

The future caller needs `VOTE_REMINDER_BOT_API_KEY` for the existing
`@StakedaoVoteReminder` channel, the existing `REDIS_HOST`, `REDIS_PORT` and
`REDIS_PASSWORD`, plus the RPC configuration documented below. No private key
or transaction-signing dependency is needed. This port does not provision
credentials, move/reset Redis state or change production scheduling.

## Configuration

Python 3.10.13; dependencies are pinned in `requirements.txt`. ABI and configuration files live under `json/`.

Configure these GitHub Actions secrets:

| Secret | Use |
| --- | --- |
| `BOT_API_KEY` | Activity notifications |
| `BOT_VOTEMARKET_API_KEY` | VoteMarket notifications |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD` | Delivery state for all nine workflows; TLS, database 0 |
| `ETHERSCAN_API_KEY` | Explorer access |
| `EXPLORER_KEY` | Optional preferred explorer key; falls back to `ETHERSCAN_API_KEY` |
| `WEB3_ALCHEMY_API_KEY` | Alchemy RPC access |
| `ROUTEMESH_API_KEY` | Optional preferred RPC provider |

Workflows supply `GITHUB_TOKEN` automatically with `actions: read` and `contents: read` permissions.

## State and execution

The six workflows migrating from Actions logs store the next block in Upstash
Redis at `tg-bot:<workflow>:<chain>` (development uses `tg-bot:dev:`). Only an
empty hash triggers an import from Actions. The bot checks consecutive run
numbers back to a successful job and refuses missing, conflicting or stale
markers. If a run on another commit failed or was cancelled since that job,
the import stops: that run may have sent alerts without recording them. Check
its deliveries before seeding the affected chains. A Redis error never triggers
a fallback to logs.

| Workflow | Maximum blocks per chain per run |
| --- | ---: |
| `morpho`, `vlcvx-delegation`, `vlsdt` | 300 |
| `asdcrv`, `votemarket-v2` | 30,000 |
| `curve-pools` | Ethereum 5,000; BSC 10,000; Arbitrum 100,000; others 50,000 |

The initial import must fit one window. Otherwise verify the last delivered
block before seeding `next` manually. Later runs catch up one window at a time.
Keep workflow filenames stable and retain the last successful logs for cutover.

After Telegram confirms a message, the bot records the transaction hash and log
index for each included event. Morpho combines actions within one transaction.
Curve records BSC deliveries separately for each channel. An interrupted scan
skips confirmed deliveries. Once a chain succeeds, one Redis operation advances
`next` and clears that window’s receipts. A crash between Telegram accepting a
message and Redis recording it can still repeat that message.

For `curve-pools.yml`, `reset_chains` (comma-separated IDs) skips the selected
chains’ backlog. `checkpoint_overrides` (`<chain id>=<first block to scan>`)
can deliberately replay older alerts. Both replace the selected checkpoints and
clear their partial receipts on the first dispatch attempt only. A rerun resumes
from Redis. Start a new dispatch if the original attempt never reached the chain.

The daily recap stores six independent section receipts by UTC day for 48 hours.
Same-day reruns skip confirmed sections even when balances or prices change.
OnlyBoost keeps its existing `tg-bot:onlyboost-v2:*` keys and stops on Redis
errors. VoteMarket incentives persists each confirmed ID immediately in
`tg-bot:votemarket-incentives:seen_ids`. A missing history stops the scheduled
job. Restore the history or verify a start timestamp before bootstrapping.

Each workflow has a 20-minute timeout and a shared concurrency group for scheduled and manual runs. Running jobs finish before the next starts. GitHub scheduling may be delayed, and pending runs may be replaced. Check job logs for chain coverage and delivery errors before replaying a run.

## Validation

```sh
uv run --python 3.10 --with-requirements requirements.txt --with pytest==8.2.2 python tools/validate.py
actionlint
git diff --check
```

The validation script clears credentials, disables dotenv loading, blocks network access, imports the bot modules, and runs the test suite. Use it for local checks: running a bot entrypoint directly can send Telegram messages or update Redis state.
