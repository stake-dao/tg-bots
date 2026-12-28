from unittest.mock import MagicMock

import pytest

from shared.external import github as github_api


@pytest.mark.parametrize("failure", [None, "gap", "pending", "lookup"])
def test_migration_requires_contiguous_runs_and_a_successful_job(monkeypatch, failure):
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "9")
    runs = [
        {"run_number": n, "status": "completed", "conclusion": "success", "jobs_url": f"https://fixture.invalid/{n}"}
        for n in [6, 9, 8, 7]
    ]
    if failure == "gap":
        runs.pop()
    if failure == "pending":
        runs[-1]["status"] = "in_progress"

    def get(url, **kwargs):
        response = MagicMock(status_code=200)
        if url.endswith("/runs"):
            response.json.return_value = {"workflow_runs": runs}
        else:
            assert not url.endswith("/9")
            if failure == "lookup":
                response.status_code = 503
            response.json.return_value = {"jobs": [{"conclusion": "success" if url.endswith("/6") else "skipped"}]}
        return response

    monkeypatch.setattr(github_api.requests, "get", get)
    if failure:
        with pytest.raises(RuntimeError):
            github_api.migration_run("stake-dao", "tg-bots", "vlsdt")
    else:
        assert github_api.migration_run("stake-dao", "tg-bots", "vlsdt")["run_number"] == 6
