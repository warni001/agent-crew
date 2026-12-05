"""Start a Container Apps Job execution and read its status.

Use ARM for start, status and stop, with azure-identity for auth.
The API version matches the Bicep Job resource (2024-03-01).

The start returns the ARM execution name. The receiver stores it
in the dispatch row (crew/dispatch.py) so the liveness run can tell
a dead execution from a live one by status, never by elapsed time.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

_JOB_API_VERSION = "2024-03-01"
_ARM_SCOPE = "https://management.azure.com/.default"
_LOG = logging.getLogger(__name__)


class JobError(Exception):
    """The Jobs API could not start or report an execution."""


def _job_url(config, suffix: str) -> str:
    if not config.azure_subscription_id or not config.azure_resource_group or not config.job_name:
        raise JobError(
            "CREW_AZURE_SUBSCRIPTION_ID, CREW_AZURE_RESOURCE_GROUP and "
            "CREW_JOB_NAME are required to start the Job"
        )
    return (
        "https://management.azure.com/subscriptions/"
        f"{config.azure_subscription_id}/resourceGroups/{config.azure_resource_group}"
        f"/providers/Microsoft.App/jobs/{config.job_name}{suffix}"
        f"?api-version={_JOB_API_VERSION}"
    )


def _token() -> str:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential().get_token(_ARM_SCOPE).token


def _request(url: str, *, method: str = "GET", timeout: int = 30, template=None) -> dict:
    """One ARM call; returns the parsed JSON body."""
    data = json.dumps(template).encode() if template is not None else None
    request = urllib.request.Request(url, method=method, data=data)
    request.add_header("Authorization", f"Bearer {_token()}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise JobError(f"ARM {method} failed: {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise JobError(f"ARM {method} unreachable: {exc.reason}") from exc


def start_job(config, *, template=None) -> str:
    """Start once, optionally overriding the execution template."""
    body = _request(_job_url(config, "/start"), method="POST", template=template)
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not name:
        raise JobError("Job start accepted but returned no execution name")
    _LOG.info("started Job execution %s", name)
    return name


def stop_execution(config, execution: str) -> None:
    """Stop only the named execution, never the whole Job."""
    _request(_job_url(config, f"/executions/{execution}/stop"), method="POST")


def execution_status(config, execution: str) -> str:
    """Status of one execution: Running, Succeeded, Failed, and so on.

    Raises JobError when the status cannot be read — the liveness
    run must not reset a batch it cannot verify.
    """
    body = _request(_job_url(config, f"/executions/{execution}"))
    status = body.get("properties", {}).get("status") if isinstance(body, dict) else None
    if not isinstance(status, str) or not status:
        raise JobError(f"execution {execution} returned no status")
    return status
