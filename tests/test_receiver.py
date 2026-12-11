"""Offline regression for the receiver adapter (localhost only)."""
import hashlib
import hmac
import http.client
import json
import threading
from http import HTTPStatus
from unittest.mock import Mock
from uuid import uuid4

import pytest

from crew.config import ALLOWED_REPO
from crew.feedback import task_generation, task_text
from crew.receiver import _handler, build_dispatcher, serve

SECRET = "offline-test-key"


def _signed(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def live_receiver(monkeypatch):
    """A receiver on an ephemeral localhost port, with a Mock dispatcher."""
    from http.server import ThreadingHTTPServer

    dispatcher = Mock()
    dispatcher.admit.return_value = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(dispatcher, SECRET))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield server.server_address[1], dispatcher
    server.shutdown()
    server.server_close()


def _post(port, body, *, event="issues", signature=None, delivery=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/hook", body=body, headers={
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": signature if signature is not None else _signed(body),
        "X-GitHub-Delivery": delivery or str(uuid4()),
    })
    response = conn.getresponse()
    response.read()
    conn.close()
    return response.status


def _payload(number=42, labels=("crew-task",), state="open"):
    return json.dumps({
        "repository": {"full_name": ALLOWED_REPO}, "action": "opened",
        "issue": {"number": number, "state": state,
                  "labels": [{"name": name} for name in labels], "body": "untrusted issue body"},
    }).encode()


def test_valid_delivery_admits_and_acks(live_receiver, caplog):
    port, dispatcher = live_receiver
    delivery = str(uuid4())
    assert _post(port, _payload(), delivery=delivery) == HTTPStatus.ACCEPTED
    # The payload carries no title, so the generation is the digest
    # of the body-only task text.
    dispatcher.admit.assert_called_once_with(
        delivery, 42, task_generation(task_text("", "untrusted issue body")),
    )
    dispatcher.start_current.assert_called_once_with(delivery)
    assert SECRET not in caplog.text and "untrusted issue body" not in caplog.text


def test_tampered_delivery_is_forbidden(live_receiver):
    port, dispatcher = live_receiver
    body = _payload()
    # The signature covers the original bytes; the tampered body does not match.
    assert _post(port, body + b"\n", signature=_signed(body)) == HTTPStatus.FORBIDDEN
    dispatcher.admit.assert_not_called()
    dispatcher.start_current.assert_not_called()


def test_admission_failure_is_service_unavailable(live_receiver):
    port, dispatcher = live_receiver
    dispatcher.admit.side_effect = Exception("Table unreachable")
    assert _post(port, _payload()) == HTTPStatus.SERVICE_UNAVAILABLE
    dispatcher.start_current.assert_not_called()


def test_start_failure_still_acks(live_receiver):
    port, dispatcher = live_receiver
    dispatcher.start_current.side_effect = TimeoutError("Job start unconfirmed")
    delivery = str(uuid4())
    assert _post(port, _payload(), delivery=delivery) == HTTPStatus.ACCEPTED
    dispatcher.admit.assert_called_once()
    dispatcher.start_current.assert_called_once_with(delivery)


def test_ping_is_no_content(live_receiver):
    port, dispatcher = live_receiver
    # A real ping carries the repository object; only the event differs.
    assert _post(port, _payload(), event="ping") == HTTPStatus.NO_CONTENT
    dispatcher.admit.assert_not_called()
    dispatcher.start_current.assert_not_called()


def test_get_is_not_found(live_receiver):
    port, _ = live_receiver
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/")
    assert conn.getresponse().status == HTTPStatus.NOT_FOUND
    conn.close()


def test_serve_requires_secret():
    config = Mock(webhook_secret="", receiver_port=0)
    with pytest.raises(Exception, match="CREW_WEBHOOK_SECRET"):
        serve(config)


def test_build_dispatcher_requires_table_url(monkeypatch):
    config = Mock(ledger_table_url="")
    with pytest.raises(Exception, match="CREW_LEDGER_TABLE_URL"):
        build_dispatcher(config)


def test_build_dispatcher_probes_table(monkeypatch):
    config = Mock(ledger_table_url="https://stagentcrew.table.core.windows.net/CrewLedgerEvents")
    client = Mock()
    client.list_entities.return_value = iter([{"RowKey": "x"}])
    monkeypatch.setattr("crew.receiver.table_client", lambda url: client)
    dispatcher = build_dispatcher(config)
    client.list_entities.assert_called_once()
    assert dispatcher is not None
