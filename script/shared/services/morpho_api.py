import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

from shared.services.price_service import get_price_service

MORPHO_REST_URL = "https://api.morpho.org"
MERKL_REST_URL = "https://api.merkl.xyz"
CACHE_TTL_SECONDS = 300
APY_LOOKBACK = "six_hours"
# Hourly Merkl buckets covering the same window as APY_LOOKBACK.
REWARD_WINDOW_HOURS = 6
MERKL_PAGE_SIZE = 100


@dataclass
class VaultDailyData:
    tvl_usd: float
    native_apy: Optional[float]
    tvl_usd_yesterday: Optional[float]
    # None means unknown, not zero: see get_vault_reward_apr.
    reward_apr: Optional[float] = None


def format_supply_apy(
    native_apy: Optional[float], reward_apr: Optional[float]
) -> Optional[str]:
    """Supply rate for display, or None when the native APY is unknown.

    Unknown rewards are never presented as a total: the native APY is shown
    alone and marked as excluding them.
    """
    if native_apy is None:
        return None
    if reward_apr is None:
        return f"{native_apy * 100:.2f}% (excl. rewards)"
    if reward_apr == 0:
        return f"{native_apy * 100:.2f}%"
    return (
        f"{(native_apy + reward_apr) * 100:.2f}% "
        f"({native_apy * 100:.2f}% + {reward_apr * 100:.2f}% rewards)"
    )


class MorphoApiService:
    """Morpho Read API client, plus Merkl for the rewards Morpho leaves out.

    Native APYs and reward APRs are six-hour averages.
    """

    def __init__(self):
        self._cache: Dict[str, tuple[float, Any]] = {}

    def _get_json(self, url: str, params: Optional[Dict] = None) -> Any:
        cache_key = f"{url}:{sorted((params or {}).items())}"
        cached = self._cache.get(cache_key)
        if cached is not None and time.time() - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

        for attempt in range(1, 4):
            try:
                response = requests.get(url, params=params, timeout=30)
                response.raise_for_status()
                data = response.json()
                self._cache[cache_key] = (time.time(), data)
                return data
            except requests.RequestException as exc:
                status = exc.response.status_code if exc.response is not None else None
                if attempt == 3 or (
                    status is not None and status != 429 and status < 500
                ):
                    raise
                time.sleep(2 * attempt)

    def _get(self, path: str, params: Optional[Dict] = None) -> Dict:
        data = self._get_json(f"{MORPHO_REST_URL}{path}", params)
        # Missing data is not an empty discovery page or a zero balance.
        data["data"]
        return data

    def get_vault_apy(self, vault_address: str, chain_id: int = 1) -> Optional[float]:
        try:
            data = self._get(
                f"/v1/vaults-v2/{chain_id}:{vault_address}/apy-averages",
                {"lookback": APY_LOOKBACK},
            )["data"]
            return data["apy"]
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logging.warning(f"Morpho vault APY unavailable: {exc}")
            return None

    def get_vault_reward_apr(
        self, vault_address: str, chain_id: int = 1
    ) -> Optional[float]:
        """Six-hour average Merkl reward APR for a vault, as a fraction.

        0.0 means a complete lookup found no rewards. None means the lookup
        failed, so the rewards are unknown.
        """
        try:
            opportunities = []
            page = 0
            while True:
                batch = self._get_json(
                    f"{MERKL_REST_URL}/v4/opportunities",
                    {
                        "chainId": chain_id,
                        "explorerAddress": vault_address,
                        "items": MERKL_PAGE_SIZE,
                        "page": page,
                    },
                )
                opportunities.extend(batch)
                if len(batch) < MERKL_PAGE_SIZE:
                    break
                page += 1
            # Keep opportunities whose campaigns ended: they may still have paid
            # inside the window. Re-check the filter, which Merkl applies loosely.
            opportunity_ids = sorted(
                {
                    opportunity["id"]
                    for opportunity in opportunities
                    if opportunity["chainId"] == chain_id
                    and (opportunity["explorerAddress"] or "").lower()
                    == vault_address.lower()
                }
            )

            last = int(time.time()) // 3600 * 3600 - 3600  # last complete UTC hour
            first = last - (REWARD_WINDOW_HOURS - 1) * 3600
            total = 0.0
            for opportunity_id in opportunity_ids:
                records = self._get_json(
                    f"{MERKL_REST_URL}/v4/opportunities/{opportunity_id}/apr-records",
                    {"grain": "HOUR", "from": first, "to": last},
                )
                # One value per hourly bucket of the window. A missing or
                # untrusted bucket counts as zero through the fixed divisor.
                buckets = {
                    int(record["timestamp"]): record["avg"]
                    for record in records
                    if record["hasUntrustedContribution"] is not True
                    and first <= int(record["timestamp"]) <= last
                }
                # Merkl reports percentages.
                total += sum(buckets.values()) / REWARD_WINDOW_HOURS / 100
            return total
        except (
            requests.RequestException,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            logging.warning(f"Merkl rewards unavailable for {vault_address}: {exc}")
            return None

    def get_market_borrow_apy(
        self, market_id: str, chain_id: int = 1
    ) -> Optional[float]:
        try:
            data = self._get(f"/v0/blue/markets/{chain_id}:{market_id}/apy-averages")[
                "data"
            ]
            return data["borrow_apy_averages"]["6h"]
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logging.warning(f"Morpho borrow APY unavailable for {market_id}: {exc}")
            return None

    def get_markets_borrow_apy_batch(
        self, market_ids: list[str], chain_id: int = 1
    ) -> Dict[str, Optional[float]]:
        # REST has no equivalent of the aliased GraphQL batch query.
        return {
            market_id: self.get_market_borrow_apy(market_id, chain_id)
            for market_id in market_ids
        }

    def get_markets(self, chain_id: int = 1) -> list[Dict]:
        markets = []
        params = {"chain_id": chain_id, "limit": 1000}
        seen_cursors = set()
        while True:
            page = self._get("/v0/blue/markets", params)
            markets.extend(page["data"])
            cursor = page["cursor"]
            if cursor is None:
                return markets
            if cursor in seen_cursors:
                raise RuntimeError("Morpho market pagination repeated a cursor")
            seen_cursors.add(cursor)
            params["cursor"] = cursor

    def get_vault_full_data(
        self, vault_address: str, chain_id: int = 1
    ) -> Optional[VaultDailyData]:
        selector = f"{chain_id}:{vault_address}"
        try:
            asset = self._get(f"/v0/vaults-v2/{selector}")["data"]["asset"]
            state = self._get(f"/v1/vaults-v2/{selector}/state")["data"]
            price = self._get(f"/v0/tokens/{chain_id}:{asset['address']}/price")[
                "data"
            ]["price"]
            if price is None:
                logging.warning(f"Morpho asset price unavailable for {vault_address}")
                return None
            units = 10 ** asset["decimals"]
            tvl_usd = int(state["total_assets"]) / units * float(price)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logging.warning(f"Morpho vault TVL unavailable for {vault_address}: {exc}")
            return None

        tvl_usd_yesterday = None
        try:
            history = self._get(
                f"/v0/vaults-v2/{selector}/state/history", {"lookback": "seven_days"}
            )["data"]
            target = int(time.time()) - 86400
            points = [
                point
                for point in history
                if target - 3600 <= point["timestamp"] <= target
            ]
            if points:
                point = max(points, key=lambda point: point["timestamp"])
                historical_price = get_price_service().get_single_price(
                    chain_id, asset["address"], timestamp=point["timestamp"]
                )
                if historical_price is not None:
                    tvl_usd_yesterday = (
                        int(point["total_assets"]) / units * historical_price
                    )
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logging.warning(
                f"Morpho historical TVL unavailable for {vault_address}: {exc}"
            )

        return VaultDailyData(
            tvl_usd=tvl_usd,
            native_apy=self.get_vault_apy(vault_address, chain_id),
            tvl_usd_yesterday=tvl_usd_yesterday,
            reward_apr=self.get_vault_reward_apr(vault_address, chain_id),
        )


_service: Optional[MorphoApiService] = None


def get_morpho_api_service() -> MorphoApiService:
    global _service
    if _service is None:
        _service = MorphoApiService()
    return _service
