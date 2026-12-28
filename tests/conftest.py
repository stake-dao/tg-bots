import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Insert script/ into sys.path so all tests can import shared.* etc.
_SCRIPT_DIR = Path(__file__).parent.parent / "script"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))


@pytest.fixture
def alert_redis(monkeypatch):
    from shared import alert_state

    hashes = {}
    client = MagicMock()
    client.hgetall.side_effect = lambda key: hashes.get(key, {}).copy()
    client.hexists.side_effect = lambda key, field: field in hashes.get(key, {})
    client.hsetnx.side_effect = lambda key, field, value: hashes.setdefault(key, {}).setdefault(field, value)
    client.hset.side_effect = lambda key, mapping: hashes[key].update(mapping)
    pipe = client.pipeline.return_value.__enter__.return_value
    pending = {}
    pipe.delete.side_effect = lambda key: pending.update({key: {}})
    pipe.hset.side_effect = lambda key, field, value: pending[key].update({field: value})

    def execute():
        hashes.update(pending)
        pending.clear()

    pipe.execute.side_effect = execute

    def advance(script, count, key, start, next_block):
        assert hashes[key]["next"] == start < next_block
        hashes[key] = {"next": next_block}
        return 1

    client.eval.side_effect = advance
    monkeypatch.setattr(alert_state, "get_redis_client", lambda: client)
    return client
