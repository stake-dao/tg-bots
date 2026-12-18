import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

from shared.services.price_service import get_price_service

MORPHO_REST_URL = "https://api.morpho.org"
CACHE_TTL_SECONDS = 300
APY_LOOKBACK = "six_hours"


@dataclass
class VaultDailyData:
    tvl_usd: float
    net_apy: Optional[float]
    tvl_usd_yesterday: Optional[float]


class MorphoApiService:
    """Morpho Read API client. APYs are six-hour averages excluding rewards."""

    def __init__(self):
        self._cache: Dict[str, tuple[float, Any]] = {}

    def _get(self, path: str, params: Optional[Dict] = None) -> Dict:
        cache_key = f"{path}:{sorted((params or {}).items())}"
        cached = self._cache.get(cache_key)
        if cached is not None and time.time() - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

        for attempt in range(1, 4):
            try:
                response = requests.get(
                    f"{MORPHO_REST_URL}{path}", params=params, timeout=30
                )
                response.raise_for_status()
                data = response.json()
                # Missing data is not an empty discovery page or a zero balance.
                data["data"]
                self._cache[cache_key] = (time.time(), data)
                return data
            except requests.RequestException as exc:
                status = exc.response.status_code if exc.response is not None else None
                if attempt == 3 or (
                    status is not None and status != 429 and status < 500
                ):
                    raise
                time.sleep(2 * attempt)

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
            net_apy=self.get_vault_apy(vault_address, chain_id),
            tvl_usd_yesterday=tvl_usd_yesterday,
        )


_service: Optional[MorphoApiService] = None


def get_morpho_api_service() -> MorphoApiService:
    global _service
    if _service is None:
        _service = MorphoApiService()
    return _service
