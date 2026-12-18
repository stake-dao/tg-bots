import json
from types import SimpleNamespace

import pytest
import requests
from eth_abi import decode, encode
from web3 import Web3

from shared.services import morpho_api


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    result.url = "https://api.morpho.org/fixture"
    return result


@pytest.mark.parametrize("decimals", [6, 18])
def test_daily_tvl_uses_asset_units_and_price_at_the_historical_point(
    monkeypatch, decimals
):
    monkeypatch.setattr(morpho_api.time, "time", lambda: 200000)
    target = 200000 - 86400

    def get(url, params=None, **kwargs):
        if url.endswith("/state/history"):
            return response(
                {
                    "data": [
                        {
                            "timestamp": target + 1,
                            "total_assets": str(900 * 10**decimals),
                        },
                        {
                            "timestamp": target - 600,
                            "total_assets": str(7 * 10**decimals),
                        },
                        {
                            "timestamp": target - 3601,
                            "total_assets": str(800 * 10**decimals),
                        },
                    ]
                }
            )
        if url.endswith("/state"):
            return response({"data": {"total_assets": str(13 * 10**decimals)}})
        if url.endswith("/price"):
            return response({"data": {"price": 1.2}})
        if url.endswith("/apy-averages"):
            assert params == {"lookback": "six_hours"}
            return response({"data": {"apy": 0.0317}})
        return response({"data": {"asset": {"address": "token", "decimals": decimals}}})

    def historical(chain, address, timestamp):
        assert (chain, address, timestamp) == (8453, "token", target - 600)
        return 0.8

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(
        morpho_api,
        "get_price_service",
        lambda: SimpleNamespace(get_single_price=historical),
    )
    result = morpho_api.MorphoApiService().get_vault_full_data("vault", chain_id=8453)
    assert result == morpho_api.VaultDailyData(
        pytest.approx(15.6), 0.0317, pytest.approx(5.6)
    )


@pytest.mark.parametrize("missing", ["price", "history", "historical_price", "apy"])
def test_daily_missing_data_is_not_invented(monkeypatch, missing):
    monkeypatch.setattr(morpho_api.time, "time", lambda: 200000)

    def get(url, **kwargs):
        if url.endswith("/price"):
            return response({"data": {"price": None if missing == "price" else 1.1}})
        if url.endswith("/state/history"):
            return response(
                {
                    "data": []
                    if missing == "history"
                    else [
                        {"timestamp": 113000, "total_assets": "2000000"},
                    ]
                }
            )
        if url.endswith("/state"):
            return response({"data": {"total_assets": "3000000"}})
        if url.endswith("/apy-averages"):
            return response({"data": {"apy": None if missing == "apy" else 0.05}})
        return response({"data": {"asset": {"address": "token", "decimals": 6}}})

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(
        morpho_api,
        "get_price_service",
        lambda: SimpleNamespace(
            get_single_price=lambda *a, **k: None
            if missing == "historical_price"
            else 0.9,
        ),
    )
    result = morpho_api.MorphoApiService().get_vault_full_data("vault")
    if missing == "price":
        assert result is None
    else:
        assert result.tvl_usd == pytest.approx(3.3)
        assert result.net_apy == (None if missing == "apy" else 0.05)
        assert result.tvl_usd_yesterday == (
            pytest.approx(1.8) if missing == "apy" else None
        )


def test_borrow_averages_keep_zero_null_and_partial_failure_distinct(monkeypatch):
    def get(url, **kwargs):
        if "1:failed/" in url:
            return response({}, 404)
        apy = 0.0 if "1:zero/" in url else None if "1:new/" in url else 0.073
        return response({"data": {"borrow_apy_averages": {"6h": apy, "24h": 0.99}}})

    monkeypatch.setattr(requests, "get", get)
    result = morpho_api.MorphoApiService().get_markets_borrow_apy_batch(
        ["zero", "new", "failed", "good"]
    )
    assert result == {"zero": 0.0, "new": None, "failed": None, "good": 0.073}


def test_discovery_follows_cursor_through_an_empty_page(monkeypatch):
    def get(url, params, **kwargs):
        assert url == "https://api.morpho.org/v0/blue/markets"
        assert params["chain_id"] == 8453
        cursor = params.get("cursor")
        return response(
            {
                None: {"data": [{"market_id": "first"}], "cursor": "opaque/1"},
                "opaque/1": {"data": [], "cursor": "opaque/2"},
                "opaque/2": {"data": [{"market_id": "last"}], "cursor": None},
            }[cursor]
        )

    monkeypatch.setattr(requests, "get", get)
    assert morpho_api.MorphoApiService().get_markets(8453) == [
        {"market_id": "first"},
        {"market_id": "last"},
    ]


def test_discovery_failure_does_not_return_a_partial_market_list(monkeypatch):
    def get(url, params, **kwargs):
        return (
            response({}, 400)
            if "cursor" in params
            else response({"data": [{"market_id": "first"}], "cursor": "next"})
        )

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(requests.HTTPError):
        morpho_api.MorphoApiService().get_markets()


def test_rates_retry_transient_failures_then_cache_until_expiry(monkeypatch):
    now = [1000]
    monkeypatch.setattr(morpho_api.time, "time", lambda: now[0])
    monkeypatch.setattr(morpho_api.time, "sleep", lambda delay: None)
    replies = iter(
        [
            response({}, 429),
            response({}, 503),
            response({"data": {"apy": 0.0}}),
            response({"data": {"apy": 0.12}}),
        ]
    )
    monkeypatch.setattr(requests, "get", lambda *a, **k: next(replies))
    api = morpho_api.MorphoApiService()
    assert api.get_vault_apy("vault") == 0.0
    assert api.get_vault_apy("vault") == 0.0
    now[0] += morpho_api.CACHE_TTL_SECONDS
    assert api.get_vault_apy("vault") == 0.12


def test_market_discovery_keeps_all_matching_markets_and_verifies_collateral(
    monkeypatch,
):
    from bots.morpho import markets
    from shared.services.web3_service import Web3Service

    collateral, fake, unrelated, loan, reward, broken, bad_loan, no_symbol = [
        Web3.to_checksum_address("0x" + c * 40) for c in "12345678"
    ]
    market_id = "0x" + "ab" * 32
    other_id = "0x" + "cd" * 32
    no_symbol_id = "0x" + "33" * 32
    rows = [
        {"market_id": market_id, "collateral_token": collateral, "loan_token": loan},
        {"market_id": other_id, "collateral_token": collateral, "loan_token": loan},
        {"market_id": "0x" + "ef" * 32, "collateral_token": fake, "loan_token": loan},
        {
            "market_id": "0x" + "ff" * 32,
            "collateral_token": unrelated,
            "loan_token": loan,
        },
        # Anyone can create these: none may fail discovery for the others.
        {"market_id": "0x" + "11" * 32, "collateral_token": broken, "loan_token": loan},
        {
            "market_id": "0x" + "22" * 32,
            "collateral_token": collateral,
            "loan_token": bad_loan,
        },
        {"market_id": no_symbol_id, "collateral_token": no_symbol, "loan_token": loan},
    ]
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: response({"data": rows, "cursor": None})
    )
    monkeypatch.setattr(markets, "get_morpho_api_service", morpho_api.MorphoApiService)

    def string(value):
        return (True, encode(["string"], [value]))

    def number(value):
        return (True, encode(["uint8"], [value]))

    reverted = (False, b"")
    # (name, symbol, decimals) answers. `fake` is absent: metadata must only be
    # read for collateral that passed the REWARD_VAULT check, and for its loans.
    metadata = {
        collateral: (string("stakedao-LP"), string("stakedao-LP"), number(18)),
        unrelated: (string("unrelated"), string("unrelated"), number(18)),
        loan: (string("USDC"), string("USDC"), number(6)),
        # A malformed string and an empty answer, both reported as successful.
        broken: (string("stakedao-broken"), (True, b"\x01"), (True, b"")),
        bad_loan: (string("Bad"), string("BAD"), reverted),
        no_symbol: (string("Stake DAO LP"), reverted, number(18)),
    }
    selectors = [
        Web3.keccak(text=f"{field}()")[:4] for field in ("name", "symbol", "decimals")
    ]

    def answer(address, selector):
        address = Web3.to_checksum_address(address)
        if selector == Web3.keccak(text="REWARD_VAULT()")[:4]:
            return reverted if address == fake else (True, encode(["address"], [reward]))
        return metadata[address][selectors.index(selector)]

    def eth_call(tx, **kwargs):
        data = (
            Web3.to_bytes(hexstr=tx["data"])
            if isinstance(tx["data"], str)
            else tx["data"]
        )
        assert data[:4] == Web3.keccak(text="tryAggregate(bool,(address,bytes)[])")[:4]
        require_success, calls = decode(["bool", "(address,bytes)[]"], data[4:])
        assert require_success is False
        return encode(
            ["(bool,bytes)[]"],
            [[answer(address, selector) for address, selector in calls]],
        )

    w3 = Web3()
    monkeypatch.setattr(w3.eth, "call", eth_call)
    # Use the real ABI loader and multicall encoding without a live RPC.
    service = Web3Service.__new__(Web3Service)
    service.default_chain_id = 1
    service.w3 = {1: w3}
    service._contract_cache = {}
    service._token_info_cache = {}
    result = markets.get_active_markets(
        service, {reward.lower(): 0.123}, discovery_vaults=[]
    )
    # Kept: the two healthy markets and the one whose collateral only lacks a symbol.
    # Dropped: malformed collateral metadata and the unreadable loan token.
    assert set(result) == {market_id, other_id, no_symbol_id}
    assert result[no_symbol_id].collateral_symbol == "UNKNOWN"
    assert result[no_symbol_id].collateral_decimals == 18
    assert result[market_id].collateral_apr == 0.123
    assert result[market_id].collateral_decimals == 18
    assert result[market_id].loan_decimals == 6
    assert result[market_id].collateral_symbol == "stakedao-LP"
