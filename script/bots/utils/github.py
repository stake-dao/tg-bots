import logging
import os
import re
import time

from requests.exceptions import HTTPError

from shared.external.github import download_job_logs, download_logs, extract_logs

logging.basicConfig(format="%(levelname)s: %(message)s", level=logging.INFO)

# Config
OUTPUT_DIR = "./logs"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
OWNER = "stake-dao"
REPO = "tg-bots"

# The next block to scan, imported once per chain during migration to Redis.
CHECKPOINT_PATTERN = r"Chain (\d+) / last block (\d+)"

# Safety margin subtracted from `latest` block when computing the run's toBlock.
# Reason: stake_rpc / public RPCs are load-balanced — `eth_getBlockByNumber("latest")`
# can hit a node ahead of the one that later serves `eth_getLogs`, producing
# "block not found, requested toBlock X is not available (latestBlock: X-N)".
# Margins are sized to absorb typical upstream drift on each chain.
RPC_BLOCK_SAFETY_MARGIN = {
    1: 2,         # ethereum (~12s blocks)
    10: 60,       # optimism (~2s blocks)
    56: 10,       # bsc (~0.45s blocks)
    137: 30,      # polygon (~2s blocks)
    8453: 60,     # base (~2s blocks)
    42161: 300,   # arbitrum (~0.25s blocks)
    146: 30,      # sonic
    42793: 30,    # etherlink
}
DEFAULT_RPC_BLOCK_SAFETY_MARGIN = 5
# A deferred checkpoint ahead of the chain head by more than this is not node
# lag but a bad checkpoint (wrong override, head read from the wrong chain).
MAX_HEAD_LAG_BLOCKS = 1000


class GithubLogService:

    def __init__(self):
        self.chain_logged = {}
        # Chains whose marker was already logged this run.
        self.chain_committed = set()

    def parse_logs(self, logs_dir, pattern=CHECKPOINT_PATTERN):
        extracted_data = []

        for root, _, files in os.walk(logs_dir):
            for file in files:
                if file.endswith(".txt"):
                    file_path = os.path.join(root, file)
                    with open(file_path, "r") as f:
                        content = f.read()

                        matches = re.findall(pattern, content)
                        for match in matches:
                            extracted_data.append(
                                {
                                    "chain_id": int(match[0]),
                                    "last_block": int(match[1]),
                                }
                            )

        return extracted_data

    def extract_chain_id_last_block(self, owner, repo, run_id, token):
        """Import legacy markers once, including runs with empty log archives."""
        download_logs(owner, repo, run_id, token)
        extract_logs("logs.zip", OUTPUT_DIR)
        checkpoints = self.parse_logs(OUTPUT_DIR)
        if not checkpoints:
            logging.info(f"Run {run_id} log archive has no markers, reading its job logs")
            download_job_logs(owner, repo, run_id, token, OUTPUT_DIR)
            checkpoints = self.parse_logs(OUTPUT_DIR)
        if not checkpoints:
            raise RuntimeError("Checkpoint logs contain no block markers")
        return checkpoints

    def _fetch_latest_block_with_retry(self, web3, chain_id, max_attempts=5, base_delay=0.5):
        last_exc = None
        for attempt in range(max_attempts):
            try:
                return web3.eth.get_block("latest").number
            except HTTPError as e:
                last_exc = e
                status = getattr(e.response, "status_code", None)
                if status != 429:
                    raise
                logging.info(
                    f"RPC 429 on chain {chain_id} (attempt {attempt + 1}/{max_attempts}), "
                    f"retrying in {base_delay:.1f}s"
                )
                time.sleep(base_delay)
        raise last_exc


    def _log_marker(self, chain_id, block):
        if chain_id in self.chain_committed:
            logging.warning(f"Chain {chain_id}: checkpoint marker already logged, ignoring")
            return
        self.chain_committed.add(chain_id)
        # Log the chain id & block for the next run
        logging.info(f"Chain {chain_id} / last block {block}")

    def get_last_block_and_log(self, chain_ids_last_blocks, chain_id, web3, max_blocks=None):
        """Compute a bounded window. Log its next block only after a successful commit."""
        min_block = 0
        for chain_id_last_block in chain_ids_last_blocks:
            if chain_id_last_block["chain_id"] == chain_id:
                min_block = chain_id_last_block["last_block"]
                break

        if chain_id not in self.chain_logged:
            current_block = self._fetch_latest_block_with_retry(web3, chain_id)

            margin = RPC_BLOCK_SAFETY_MARGIN.get(
                chain_id, DEFAULT_RPC_BLOCK_SAFETY_MARGIN
            )
            head = current_block - margin
            if min_block and min_block - head > MAX_HEAD_LAG_BLOCKS:
                raise RuntimeError(
                    f"Chain {chain_id}: checkpoint {min_block} is {min_block - head} blocks "
                    f"ahead of the head {head}"
                )
            if min_block and head < min_block:
                # The serving node lags behind the previous run's: scan nothing
                # and keep the checkpoint instead of stepping past unseen blocks.
                logging.info(f"Chain {chain_id}: head {head} behind checkpoint {min_block}, nothing to scan")
                current_block = min_block - 1
            else:
                current_block = max(min_block, head)

            if max_blocks and min_block and current_block - min_block + 1 > max_blocks:
                logging.info(
                    f"Chain {chain_id}: backlog of {current_block - min_block + 1} blocks "
                    f"capped to {max_blocks}, the rest is left to the next run"
                )
                current_block = min_block + max_blocks - 1

            logging.info(f"Last block found for chain id {chain_id} : {min_block}")

            self.chain_logged[chain_id] = [min_block, current_block]

        return self.chain_logged[chain_id][0], self.chain_logged[chain_id][1]

    def commit_checkpoint(self, chain_id):
        """Log the marker advancing a deferred chain past its scanned window."""
        self._log_marker(chain_id, self.chain_logged[chain_id][1] + 1)
