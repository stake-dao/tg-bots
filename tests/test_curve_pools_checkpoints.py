import logging
import re

import pytest

from bots.utils.github import GithubLogService

MARKER = re.compile(r"Chain (\d+) / last block (\d+)")


def markers_in(caplog):
    return [(int(c), int(b)) for c, b in MARKER.findall(caplog.text)]


class FakeWeb3:
    def __init__(self, head):
        self.eth = self
        self.head = head

    def get_block(self, _identifier):
        if isinstance(self.head, Exception):
            raise self.head
        return type("Block", (), {"number": self.head})()


def test_extract_run_markers_reads_job_logs_when_the_archive_is_empty(monkeypatch, tmp_path):
    import io
    import zipfile

    import bots.utils.github as github_utils
    import shared.external.github as github_api

    monkeypatch.chdir(tmp_path)

    def download(owner, repo, run_id, token, output_file="logs.zip"):
        data = io.BytesIO()
        zipfile.ZipFile(data, "w").close()
        open(output_file, "wb").write(data.getvalue())

    class Response:
        def __init__(self, payload=None, text=""):
            self.status_code, self.payload, self.text = 200, payload, text

        def json(self):
            return self.payload

    def get(url, **_kwargs):
        if url.endswith("/actions/runs/7/jobs"):
            return Response({"jobs": [{"id": 70}]})
        assert url.endswith("/actions/jobs/70/logs")
        return Response(text="2026-12-09T20:40:59Z INFO: Chain 1 / last block 26595076\n")

    monkeypatch.setattr(github_utils, "download_logs", download)
    monkeypatch.setattr(github_api.requests, "get", get)

    assert GithubLogService().extract_chain_id_last_block("o", "r", 7, "t") == [
        {"chain_id": 1, "last_block": 26595076}
    ]


# --- marker emission ----------------------------------------------------------


def test_deferred_mode_logs_marker_on_commit_only(caplog):
    caplog.set_level(logging.INFO)
    service = GithubLogService()
    blocks = [{"chain_id": 1, "last_block": 100}, {"chain_id": 56, "last_block": 500}]

    assert service.get_last_block_and_log(blocks, 1, FakeWeb3(200)) == (100, 198)
    assert service.get_last_block_and_log(blocks, 56, FakeWeb3(1000)) == (500, 990)
    assert markers_in(caplog) == []

    service.commit_checkpoint(1)
    assert markers_in(caplog) == [(1, 199)]


def test_max_blocks_caps_window_and_commit_resumes_from_cap(caplog):
    caplog.set_level(logging.INFO)
    service = GithubLogService()
    blocks = [{"chain_id": 56, "last_block": 127_436_555}]

    window = service.get_last_block_and_log(blocks, 56, FakeWeb3(127_600_000), max_blocks=10_000)

    assert window == (127_436_555, 127_446_554)
    service.commit_checkpoint(56)
    assert markers_in(caplog) == [(56, 127_446_555)]


def test_checkpoint_far_ahead_of_head_fails_the_chain(caplog):
    caplog.set_level(logging.INFO)
    service = GithubLogService()

    with pytest.raises(RuntimeError, match="ahead of the head"):
        service.get_last_block_and_log([{"chain_id": 1, "last_block": 99_999_999}], 1, FakeWeb3(26_190_000))
    assert markers_in(caplog) == []


def test_head_behind_checkpoint_scans_nothing_in_deferred_mode(caplog):
    caplog.set_level(logging.INFO)
    blocks = [{"chain_id": 1, "last_block": 1000}]

    deferred = GithubLogService()
    assert deferred.get_last_block_and_log(blocks, 1, FakeWeb3(995)) == (1000, 999)
    assert markers_in(caplog) == []


# --- curve-pools job isolation ------------------------------------------------


@pytest.fixture
def curve_pools():
    from bots.curve.pools import main as module

    return module


HEADS = {1: 2000, 42161: 2000, 8453: ConnectionError("head fetch failed"), 10: 2000, 252: 2000, 324: 2000, 56: 2000}


class FakeService:
    def __init__(self, failing=()):
        self.failing = set(failing)
        self.w3 = {}

    def add_chain(self, chain_id):
        if chain_id in self.failing:
            raise ValueError(f"no endpoint for chain {chain_id}")
        self.w3[chain_id] = FakeWeb3(HEADS[chain_id])

    def get_w3(self, chain_id):
        return self.w3[chain_id]


@pytest.fixture
def real_checkpoints(monkeypatch, caplog, alert_redis):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("PROD", "True")
    for chain in HEADS:
        alert_redis.hsetnx(f"tg-bot:curve-pools:{chain}", "next", 1000)
    return lambda chain: alert_redis.hgetall(f"tg-bot:curve-pools:{chain}")["next"]


def test_scan_order_and_caps(curve_pools):
    assert set(curve_pools.CHAIN_SCAN_ORDER) == set(curve_pools.BLOCKCHAIN_IDS)
    assert curve_pools.CHAIN_SCAN_ORDER[-1] == 56
    assert curve_pools.MAX_BLOCKS_PER_RUN == {1: 5000, 56: 10000, 42161: 100000}
    assert curve_pools.DEFAULT_MAX_BLOCKS_PER_RUN == 50000


def test_sd_token_notifications_require_a_minimum_usd_value(curve_pools, monkeypatch):
    calls = []

    def price(chain_id, token, unformatted_amount):
        calls.append((chain_id, token, unformatted_amount))
        return "999.99", 999.99

    monkeypatch.setattr(curve_pools, "get_token_price", price)

    assert curve_pools.notSendSwapNotif(1, "0xtoken", 10**18)
    assert calls == [(1, "0xtoken", 10**18)]

    monkeypatch.setattr(
        curve_pools, "get_token_price", lambda *_args, **_kwargs: ("1000.00", 1_000)
    )
    assert not curve_pools.notSendSwapNotif(1, "0xtoken", 10**18)


def test_sd_token_notifications_fail_open_without_a_price(curve_pools, monkeypatch):
    monkeypatch.setattr(
        curve_pools, "get_token_price", lambda *_args, **_kwargs: ("0.00", 0)
    )
    assert not curve_pools.notSendSwapNotif(1, "0xtoken", 10**18)

    def unavailable(*_args, **_kwargs):
        raise ConnectionError("price API unavailable")

    monkeypatch.setattr(curve_pools, "get_token_price", unavailable)
    assert not curve_pools.notSendSwapNotif(1, "0xtoken", 10**18)


def test_job_isolates_chain_failures_and_commits_after_processing(curve_pools, real_checkpoints, monkeypatch, caplog):
    processed = []

    def fake_process_chain(web3, chain_id, from_block, to_block, lockers, state):
        # Nothing of this chain may be committed before its notifications.
        assert chain_id not in [c for c, _ in markers_in(caplog)]
        processed.append((chain_id, from_block, to_block))
        if chain_id == 56:
            raise RuntimeError("getLogs request exceeded max allowed range")

    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_web3_service", lambda: FakeService(failing={324}))
    monkeypatch.setattr(curve_pools, "process_chain", fake_process_chain)

    with pytest.raises(RuntimeError, match=r"Chains failed: 8453: head fetch failed, 324: no endpoint for chain 324, 56: getLogs"):
        curve_pools.job()

    assert processed == [(1, 1000, 1998), (42161, 1000, 1700), (10, 1000, 1940), (252, 1000, 1995), (56, 1000, 1990)]
    assert [real_checkpoints(c) for c in HEADS] == [1999, 1701, 1000, 1941, 1996, 1000, 1000]


def test_interrupted_job_keeps_every_unfinished_checkpoint(curve_pools, real_checkpoints, monkeypatch, caplog):
    def fake_process_chain(web3, chain_id, *_args):
        if chain_id == 42161:
            raise KeyboardInterrupt("cancelled")

    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_web3_service", FakeService)
    monkeypatch.setattr(curve_pools, "process_chain", fake_process_chain)

    with pytest.raises(KeyboardInterrupt):
        curve_pools.job()

    assert [real_checkpoints(c) for c in HEADS] == [1999] + [1000] * 6


def test_spent_budget_keeps_remaining_checkpoints(curve_pools, real_checkpoints, monkeypatch, caplog):
    processed = []
    monkeypatch.setattr(curve_pools, "RUN_BUDGET_SECONDS", -1)
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_web3_service", FakeService)
    monkeypatch.setattr(curve_pools, "process_chain", lambda web3, chain_id, *_a: processed.append(chain_id))

    curve_pools.job()

    # The first chain always runs so the checkpoints get loaded; the rest wait.
    assert processed == [1]
    assert [real_checkpoints(c) for c in HEADS] == [1999] + [1000] * 6
    assert "Run budget" in caplog.text


def test_manual_recovery_replaces_only_selected_windows_even_when_deferred(curve_pools, real_checkpoints, alert_redis, monkeypatch):
    monkeypatch.setattr(curve_pools, "RUN_BUDGET_SECONDS", -1)
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_web3_service", FakeService)
    monkeypatch.setattr(curve_pools, "process_chain", lambda *_: None)
    monkeypatch.setenv("BOT_RESET_CHAIN_IDS", "42161")
    monkeypatch.setenv("BOT_CHECKPOINT_OVERRIDES", "56=885")
    for chain in (42161, 10, 56):
        alert_redis.hset(f"tg-bot:curve-pools:{chain}", mapping={"end": 1400, "tx:9": 1})

    curve_pools.job()

    assert alert_redis.hgetall("tg-bot:curve-pools:42161") == {"next": 1701}
    assert alert_redis.hgetall("tg-bot:curve-pools:56") == {"next": 885}
    assert alert_redis.hgetall("tg-bot:curve-pools:10") == {"next": 1000, "end": 1400, "tx:9": 1}


def test_bsc_retry_only_sends_to_the_missing_channel(curve_pools, real_checkpoints, monkeypatch):
    from unittest.mock import MagicMock
    from shared import alert_state

    monkeypatch.setattr(curve_pools, "CHAIN_SCAN_ORDER", [56])
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_pools_from_api", lambda: [])
    service = MagicMock()
    service.get_w3.return_value.eth.get_block.return_value.number = 2000
    monkeypatch.setattr(curve_pools, "get_web3_service", lambda: service)
    event = {"type": curve_pools.EVENT_TYPES["SWAP_V3"], "address": "pool", "blockNumber": 1500,
             "transactionHash": b"a" * 32, "logIndex": 42}
    monkeypatch.setattr(curve_pools, "collect_chain_events", lambda *args: [event, event])
    monkeypatch.setattr(curve_pools, "manageSwapV3", lambda *args: "swap")
    send = MagicMock(side_effect=[True, False, True])
    monkeypatch.setattr(alert_state, "send_telegram_message", send)
    with pytest.raises(RuntimeError, match="Telegram"):
        curve_pools.job()
    assert real_checkpoints(56) == 1000
    curve_pools.job()
    assert real_checkpoints(56) == 1991
    channels = curve_pools.GlobalConstants
    assert [call.args[1] for call in send.call_args_list] == [
        channels.TELEGRAM_ACTIVITY_CHANNEL_ID, channels.TELEGRAM_PUBLIC_CHINOIS_CHANNEL_ID,
        channels.TELEGRAM_PUBLIC_CHINOIS_CHANNEL_ID,
    ]


def test_process_chain_resets_the_provider_before_dispatch(curve_pools, monkeypatch):
    calls = []
    web3 = type("W3", (), {"provider": type("P", (), {"reset": lambda self: calls.append("reset")})()})()
    monkeypatch.setattr(curve_pools, "collect_chain_events", lambda *_a: calls.append("scan") or [])
    monkeypatch.setattr(curve_pools, "dispatch_chain_events", lambda *_a: calls.append("dispatch"))

    curve_pools.process_chain(web3, 1, 10, 20, [], None)

    assert calls == ["scan", "reset", "dispatch"]


def test_bsc_pools_skip_the_generic_curve_scan(curve_pools):
    from web3 import Web3
    from web3.providers import BaseProvider

    requests_by_address = []

    class Provider(BaseProvider):
        def make_request(self, method, params):
            if method == "eth_getLogs":
                address = params[0]["address"]
                requests_by_address.append((address[0] if isinstance(address, list) else address).lower())
                return {"jsonrpc": "2.0", "id": 1, "result": []}
            return {"jsonrpc": "2.0", "id": 1, "result": "0x38"}

    curve_pools.collect_chain_events(Web3(Provider()), 56, 900, 998)

    pancake_pools = {a.lower() for a in curve_pools.POOLS_PER_CHAIN[56]}
    depositors = {a.lower() for a in curve_pools.Common.DEPOSITORS.get(56, [])}
    # V3 Swap + stable TokenExchange/AddLiquidity, then the depositor scans.
    assert sum(a in pancake_pools for a in requests_by_address) == 3
    assert set(requests_by_address) <= pancake_pools | depositors


def test_job_aborts_before_sending_when_redis_is_unavailable(curve_pools, alert_redis, monkeypatch):
    alert_redis.hgetall.side_effect = ConnectionError("Redis unavailable")
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: [])
    monkeypatch.setattr(curve_pools, "get_web3_service", FakeService)
    monkeypatch.setattr(curve_pools, "process_chain", lambda *a: pytest.fail("no scan expected"))
    with pytest.raises(RuntimeError, match="Redis unavailable"):
        curve_pools.job()


@pytest.mark.parametrize(
    "env, value",
    [
        ("BOT_RESET_CHAIN_IDS", "1,abc"),
        ("BOT_RESET_CHAIN_IDS", "8543"),
        ("BOT_CHECKPOINT_OVERRIDES", "1:26189639"),
        ("BOT_CHECKPOINT_OVERRIDES", "1=0"),
        ("BOT_CHECKPOINT_OVERRIDES", "137=5"),
        ("BOT_CHECKPOINT_OVERRIDES", "1=5,1=7"),
    ],
)
def test_job_rejects_invalid_inputs_before_any_lookup(curve_pools, monkeypatch, env, value):
    monkeypatch.setenv(env, value)
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: pytest.fail("inputs are validated first"))

    with pytest.raises(ValueError, match="Invalid"):
        curve_pools.job()


def test_job_rejects_a_chain_both_reset_and_overridden(curve_pools, monkeypatch):
    monkeypatch.setenv("BOT_RESET_CHAIN_IDS", "1")
    monkeypatch.setenv("BOT_CHECKPOINT_OVERRIDES", "1=26189639")
    monkeypatch.setattr(curve_pools, "load_lockers", lambda: pytest.fail("inputs are validated first"))

    with pytest.raises(ValueError, match="both reset and overridden"):
        curve_pools.job()


def test_input_parsers(curve_pools):
    assert curve_pools.parse_chain_ids("") == set()
    assert curve_pools.parse_chain_ids(" 1, 56 ,") == {1, 56}
    assert curve_pools.parse_checkpoint_overrides("") == {}
    assert curve_pools.parse_checkpoint_overrides("1=26189639, 56=127565851") == {1: 26189639, 56: 127565851}
