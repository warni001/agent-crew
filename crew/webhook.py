"""Validate GitHub repository deliveries before handing off an issue number.

This handler is not an HTTP server. The HTTP adapter must pass exact body
bytes and enforce a request budget covering admission as well as Job start.
A 202 means the delivery is admitted — recorded in the dispatch Table and
due to run — not that a Job has started. GitHub does not redeliver a
failed delivery, so a start failure must never turn an admission into a
rejection: the start attempt runs after admission, and a failed start
leaves the batch for the liveness run.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from http import HTTPStatus
from uuid import UUID

from .config import ALLOWED_REPO

_ACTIONS = frozenset({"opened", "labeled", "edited", "reopened"})
_LOG = logging.getLogger(__name__)


def handle_delivery(body: bytes, *, signature: str, event: str, delivery: str,
                    secret: str, admit, start) -> HTTPStatus:
    """Authenticate, classify, admit, and acknowledge the admission.

    202 means admitted. The Job start runs after admission and its
    outcome does not change the answer: a failed start leaves the
    owner in Phase retry for the liveness run, and the delivery is
    already recorded, so nothing is lost.
    """
    if not secret:
        _LOG.error("GitHub webhook secret is not configured")
        return HTTPStatus.SERVICE_UNAVAILABLE
    expected = b"sha256=" + hmac.digest(secret.encode(), body, hashlib.sha256).hex().encode()
    if not hmac.compare_digest(expected, signature.encode()):
        _LOG.warning("GitHub webhook signature rejected")
        return HTTPStatus.FORBIDDEN
    try:
        if str(UUID(delivery)) != delivery:
            raise ValueError("invalid delivery UUID")
        payload = json.loads(body)
        repo = payload["repository"]["full_name"]
        if not isinstance(repo, str):
            raise ValueError("invalid repository")
        if repo != ALLOWED_REPO:
            return HTTPStatus.FORBIDDEN
        if event == "ping":
            return HTTPStatus.NO_CONTENT
        if event != "issues":
            # Do not acknowledge state notifications until a consumer exists.
            return HTTPStatus.UNPROCESSABLE_CONTENT
        action = payload["action"]
        if not isinstance(action, str):
            raise ValueError("invalid action")
        if action not in _ACTIONS:
            return HTTPStatus.NO_CONTENT
        issue = payload["issue"]
        number, state, labels = issue["number"], issue["state"], issue["labels"]
        if (type(number) is not int or number < 1 or state not in ("open", "closed")
                or not isinstance(labels, list)
                or not all(isinstance(label, dict) and isinstance(label.get("name"), str)
                           for label in labels)):
            raise ValueError("invalid issue")
    except (ValueError, KeyError, TypeError, UnicodeError):
        return HTTPStatus.BAD_REQUEST
    if state != "open" or not any(label["name"] == "crew-task" for label in labels):
        return HTTPStatus.NO_CONTENT
    try:
        if not admit(delivery, number):
            _LOG.info("GitHub webhook delivery was not admitted")
            return HTTPStatus.SERVICE_UNAVAILABLE
    except Exception:  # Report ambiguity without exposing credentials or issue data.
        _LOG.warning("GitHub webhook admission failed")
        return HTTPStatus.SERVICE_UNAVAILABLE
    try:
        start()
    except Exception:  # Admitted already: the row is Phase retry for liveness.
        _LOG.warning("GitHub webhook Job start failed; liveness will retry")
    return HTTPStatus.ACCEPTED
