"""Offline regression for the ARM Job start and status read."""
import json
import types
import urllib.error
from unittest.mock import Mock

import pytest

from crew.jobs import JobError, execution_status, start_job, stop_execution


def _config(**overrides):
    cfg = types.SimpleNamespace(
        azure_subscription_id="sub-1",
        azure_resource_group="rg-agent-crew",
        job_name="ca-agent-crew-job",
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class _Response:
    def __init__(self, body, status=200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def arm(monkeypatch):
    """Capture ARM requests; answer from a canned body."""
    seen = []
    body = {"name": "exec-1", "properties": {"status": "Running"}}

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        return _Response(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    credential = Mock()
    credential.get_token.return_value = Mock(token="arm-token")
    monkeypatch.setattr("azure.identity.DefaultAzureCredential", lambda: credential)
    return seen, body


def test_start_returns_execution_name(arm):
    seen, _ = arm
    assert start_job(_config()) == "exec-1"
    request = seen[0]
    assert request.method == "POST"
    assert request.data is None
    assert request.full_url.endswith(
        "/subscriptions/sub-1/resourceGroups/rg-agent-crew"
        "/providers/Microsoft.App/jobs/ca-agent-crew-job/start?api-version=2024-03-01"
    )
    assert request.get_header("Authorization") == "Bearer arm-token"


def test_start_with_execution_template(arm):
    seen, _ = arm
    template = {'containers': [{'name': 'sandbox', 'image': 'sha-image'}]}
    assert start_job(_config(), template=template) == 'exec-1'
    assert json.loads(seen[0].data) == template


def test_start_without_execution_name_is_unconfirmed(arm):
    _, body = arm
    body.clear()
    with pytest.raises(JobError, match="no execution name"):
        start_job(_config())


def test_start_http_error_is_unconfirmed(arm, monkeypatch):
    def failing(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", failing)
    with pytest.raises(JobError, match="404"):
        start_job(_config())


def test_start_requires_placement(monkeypatch):
    with pytest.raises(JobError, match="CREW_AZURE_SUBSCRIPTION_ID"):
        start_job(_config(azure_subscription_id=""))


def test_stop_targets_only_the_named_execution(arm):
    seen, _ = arm
    stop_execution(_config(), "exec-1")
    [request] = seen
    assert request.method == "POST"
    assert request.full_url == (
        "https://management.azure.com/subscriptions/sub-1/resourceGroups/rg-agent-crew"
        "/providers/Microsoft.App/jobs/ca-agent-crew-job/executions/exec-1/stop"
        "?api-version=2024-03-01"
    )


def test_execution_status_reads_properties(arm):
    assert execution_status(_config(), "exec-1") == "Running"
    request = arm[0][0]
    assert request.method == "GET"
    assert request.full_url.endswith("/executions/exec-1?api-version=2024-03-01")


def test_execution_status_without_status_is_unverifiable(arm):
    _, body = arm
    body["properties"] = {}
    with pytest.raises(JobError, match="no status"):
        execution_status(_config(), "exec-1")
