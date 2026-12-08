"""PR checks report CI and mergeability for an exact head, offline."""

import json
from unittest.mock import Mock

from crew import tools


def test_pr_checks_reports_head_mergeability_and_diagnostics(monkeypatch):
    head = "a" * 40
    run = Mock(return_value=json.dumps({
        "headRefOid": head, "mergeable": "CONFLICTING", "statusCheckRollup": [
            {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS",
             "detailsUrl": "https://example.test/test"},
            {"context": "external", "state": "ERROR", "targetUrl": "https://example.test/external"},
        ],
    }))
    monkeypatch.setattr(tools, "_run", run)
    data = json.loads(tools.pr_checks(tools.ALLOWED_REPO, 38))
    run.assert_called_once_with([
        "gh", "pr", "view", "38", "--repo", tools.ALLOWED_REPO,
        "--json", "headRefOid,mergeable,statusCheckRollup",
    ], raw_stdout=True)
    assert data["head"] == head
    assert data["mergeable"] == "CONFLICTING"
    test_check = next(c for c in data["checks"] if c["name"] == "test")
    assert test_check["status"] == "COMPLETED"
    assert test_check["conclusion"] == "SUCCESS"
    assert test_check["state"] is None
    assert test_check["url"] == "https://example.test/test"
    external = next(c for c in data["checks"] if c["name"] == "external")
    assert external["status"] is None
    assert external["conclusion"] is None
    assert external["state"] == "ERROR"
    assert external["url"] == "https://example.test/external"


def test_pr_checks_is_in_builder_reviewer_and_merger_toolsets():
    for name in ("BUILD_TOOLS", "REVIEW_TOOLS", "MERGE_TOOLS", "ALL_TOOLS"):
        assert "pr_checks" in [t.name for t in getattr(tools, name)], name
