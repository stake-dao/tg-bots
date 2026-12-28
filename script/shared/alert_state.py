"""Redis progress for serialized Telegram workflows, one hash per chain."""

import logging
from datetime import datetime, timezone

from web3 import Web3

from bots.utils.github import GithubLogService, OWNER, REPO, TOKEN
from shared.communication.telegram import send_telegram_message
from shared.constants import GlobalConstants
from shared.external.github import migration_run
from shared.utils.globals import get_redis_client, is_production, replace_double_quotes_with_single


def log_number(value):
    # Etherscan represents zero as "0x"; Web3 already returns integers.
    return int(value.removeprefix("0x") or "0", 16) if isinstance(value, str) else value


def log_id(log):
    tx = log["transactionHash"]
    tx = tx.lower() if isinstance(tx, str) else Web3.to_hex(tx)
    return f"{tx}:{log_number(log['logIndex'])}"


# Advance and discard the completed window's receipts together. A late writer
# must never replace another run's checkpoint or discard its receipts.
ADVANCE = """
if redis.call('HGET', KEYS[1], 'next') ~= ARGV[1] or tonumber(ARGV[2]) <= tonumber(ARGV[1]) then
    return 0
end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'next', ARGV[2])
return 1
"""


def send_daily(section, message):
    """The daily workflow serializes retries. Prices can change between attempts."""
    prefix = "tg-bot" if is_production() else "tg-bot:dev"
    day = datetime.now(timezone.utc).date()
    key = f"{prefix}:daily-recap:{day}:{section}"
    with get_redis_client() as client:
        if client.get(key):
            logging.info("Already sent %s", key)
            return
        if not send_telegram_message(GlobalConstants.BOT_API_KEY, GlobalConstants.TELEGRAM_ACTIVITY_CHANNEL_ID, message):
            raise RuntimeError(f"Telegram did not confirm delivery for {key}")
        client.set(key, 1, ex=2 * 86400)


class AlertState:
    def __init__(self, workflow, token, channel):
        self.workflow = workflow
        self.token = token
        self.channel = channel
        self.redis = get_redis_client()
        self.blocks = GithubLogService()
        self.legacy = None

    def key_for(self, chain_id):
        prefix = "tg-bot" if is_production() else "tg-bot:dev"
        return f"{prefix}:{self.workflow}:{chain_id}"

    def begin(self, chain_id, web3, max_blocks, *, reset=False, override=None):
        """Open one chain's window. Never fall back to logs on a Redis error."""
        self.chain_id = chain_id
        self.key = self.key_for(chain_id)
        state = self.redis.hgetall(self.key)
        manual = reset or override is not None
        migrate = not state and not manual
        if manual:
            start = 0 if reset else override
            state = {}
        elif migrate:
            if self.legacy is None:
                run = migration_run(OWNER, REPO, self.workflow)
                logging.info("Importing %s checkpoints from run %s", self.workflow, run["id"])
                self.legacy = self.blocks.extract_chain_id_last_block(OWNER, REPO, run["id"], TOKEN)
            starts = {b["last_block"] for b in self.legacy if b["chain_id"] == chain_id}
            if len(starts) != 1:
                raise RuntimeError(f"Invalid migration checkpoint for {self.key}")
            start = starts.pop()
        else:
            start = int(state.pop("next"))
        if start <= 0 and not reset:
            raise RuntimeError(f"Invalid checkpoint for {self.key}")
        previous_end = int(state.pop("end", 0))
        self.sent = set(state)
        self.start, self.end = self.blocks.get_last_block_and_log(
            [{"chain_id": chain_id, "last_block": start}], chain_id, web3,
            max_blocks=None if migrate else max_blocks,
        )
        if manual:
            # Only an explicit Curve dispatch may drop the old window's receipts.
            with self.redis.pipeline() as pipe:
                pipe.delete(self.key)
                pipe.hset(self.key, "next", self.end + 1 if reset else start)
                pipe.execute()
            if reset:
                return self.end + 1, self.end
        elif migrate:
            if self.end - start + 1 > max_blocks:
                raise RuntimeError(f"Refusing stale migration checkpoint for {self.key}: {start}")
            if not self.redis.hsetnx(self.key, "next", start):
                raise RuntimeError(f"Concurrent initialization of {self.key}")
        if self.end < previous_end:
            raise RuntimeError(f"RPC behind partially delivered window for {self.key}")
        return self.start, self.end

    def send(self, event_ids, message, *, channel=None):
        if channel is not None:
            event_ids = [f"{channel}:{event_id}" for event_id in event_ids]
        if self.sent.issuperset(event_ids):
            return
        if not send_telegram_message(self.token, channel or self.channel, replace_double_quotes_with_single(message)):
            raise RuntimeError(f"Telegram did not confirm delivery for {self.key}")
        self.redis.hset(self.key, mapping={"end": self.end, **dict.fromkeys(event_ids, 1)})
        self.sent.update(event_ids)

    def commit(self):
        if not self.redis.eval(ADVANCE, 1, self.key, self.start, self.end + 1):
            raise RuntimeError(f"Checkpoint changed for {self.key}")
        self.blocks.commit_checkpoint(self.chain_id)
