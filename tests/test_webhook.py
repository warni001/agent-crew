"""Exercise exact-byte authentication and the dispatch boundary offline."""
import hmac
import json
from http import HTTPStatus
from unittest.mock import Mock
from uuid import uuid4

import pytest

from crew.config import ALLOWED_REPO
from crew.feedback import task_generation, task_text
from crew.webhook import handle_delivery


@pytest.mark.parametrize(("case", "expected"), [
    ("valid", HTTPStatus.ACCEPTED),
    ("tampered", HTTPStatus.FORBIDDEN),
    ("header missing", HTTPStatus.FORBIDDEN),
    ("secret missing", HTTPStatus.SERVICE_UNAVAILABLE),
    ("wrong repo", HTTPStatus.FORBIDDEN),
    ("ignored action", HTTPStatus.NO_CONTENT),
    ("closed issue", HTTPStatus.NO_CONTENT),
    ("not queued", HTTPStatus.NO_CONTENT),
    ("invalid issue", HTTPStatus.BAD_REQUEST),
    ("bad delivery", HTTPStatus.BAD_REQUEST),
    ("admit failure", HTTPStatus.SERVICE_UNAVAILABLE),
    ("start failure", HTTPStatus.ACCEPTED),
    ("ping", HTTPStatus.NO_CONTENT),
    # A plan/prescription comment (issue #295) fires `issue_comment`,
    # which the webhook never admits — posting a comment cannot
    # re-queue the task or start a new batch.
    ("comment event", HTTPStatus.UNPROCESSABLE_CONTENT),
])
def test_delivery(case, expected, caplog):
    secret = "offline-test-key"
    payload = {"repository": {"full_name": ALLOWED_REPO}, "action": "opened",
               "issue": {"number": 42, "state": "open", "labels": [{"name": "crew-task"}],
                         "body": "untrusted issue body"}}
    if case == "wrong repo":
        payload["repository"]["full_name"] = "unrelated/project"
    if case == "ignored action":
        payload["action"] = "deleted"
    if case == "closed issue":
        payload["issue"]["state"] = "closed"
    if case == "not queued":
        payload["issue"]["labels"] = []
    if case == "invalid issue":
        payload["issue"]["number"] = True
    body = json.dumps(payload, indent=2).encode()
    signature = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    if case == "tampered":
        body += b"\n"  # Equivalent JSON is not the same signed bytes.
    admit = Mock(return_value=True)
    if case == "admit failure":
        admit.side_effect = TimeoutError("untrusted issue body and offline-test-key")
    start = Mock()
    if case == "start failure":
        start.side_effect = TimeoutError("untrusted issue body and offline-test-key")
    delivery = "bad/id" if case == "bad delivery" else str(uuid4())
    event = ("ping" if case == "ping"
             else "issue_comment" if case == "comment event" else "issues")
    assert handle_delivery(body, signature="" if case == "header missing" else signature,
                           event=event, delivery=delivery,
                           secret="" if case == "secret missing" else secret,
                           admit=admit, start=start) == expected
    if case in {"valid", "admit failure", "start failure"}:
        # The payload carries no title, so the generation is the digest
        # of the body-only task text.
        assert admit.call_args.args == (
            delivery, 42, task_generation(task_text("", "untrusted issue body")),
        )
    else:
        admit.assert_not_called()
    if case in {"valid", "start failure"}:
        # A failed start still acks: the delivery is admitted, and the
        # batch waits in Phase retry for the liveness run.
        start.assert_called_once_with()
    else:
        start.assert_not_called()
    assert secret not in caplog.text and "untrusted issue body" not in caplog.text
    assert signature not in caplog.text
