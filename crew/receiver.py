"""HTTP adapter for GitHub deliveries: verify, admit, acknowledge fast.

Stdlib only (http.server). The handler reads the exact body bytes,
passes them to crew.webhook.handle_delivery with the dispatcher's
admit and start_current bound, and returns the status it gets — 202
on admission, whether or not the Job start that follows succeeds.
GitHub does not redeliver a failed delivery, so the ack means the
delivery is recorded, not that a Job started; a failed start leaves
the batch for the liveness run. The ARM call returns on acceptance,
not completion. Nothing about the delivery — body, signature, or
secret — is ever logged.

The receiver pulls on startup (`python -m crew --receiver` runs the
startup-pull first): a delivery to a cold receiver is lost — GitHub
disconnects at 10 seconds and the container takes ~23 seconds to be
ready — so the receiver admits any open crew-task issue itself
before it starts serving. The webhook is the wake-up; the
startup-pull is the guarantee.
"""
from __future__ import annotations

import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import jobs
from .dispatch import Dispatcher, TableStore
from .feedback import task_issue_is_open
from .ledger import TableError, table_client
from .webhook import handle_delivery

_LOG = logging.getLogger(__name__)


def build_dispatcher(config) -> Dispatcher:
    """A Dispatcher on the ledger table, starting the Job per batch.

    Fails loudly when the Table is unreachable — a receiver that
    cannot admit work must not start and 503 every delivery.
    """
    if not config.ledger_table_url:
        raise TableError("receiver requires CREW_LEDGER_TABLE_URL")
    try:
        client = table_client(config.ledger_table_url)
        next(iter(client.list_entities(results_per_page=1, select=["RowKey"])), None)
    except Exception as exc:
        raise TableError(f"dispatch Table startup probe failed ({type(exc).__name__}): {exc}") from exc

    def issue_is_open(number):
        try:
            return task_issue_is_open(config.repo, number)
        except Exception as exc:
            raise jobs.JobError(f"could not verify whether issue #{number} is open") from exc

    return Dispatcher(TableStore(client), lambda token: jobs.start_job(config), issue_is_open)


def _handler(dispatcher: Dispatcher, secret: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # noqa: D102 - stdlib logs requests; stay quiet
            return None

        def _send(self, status: HTTPStatus) -> None:
            body = b""
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send(HTTPStatus.LENGTH_REQUIRED)
                return
            body = self.rfile.read(length) if length > 0 else b""
            delivery = self.headers.get("X-GitHub-Delivery") or ""
            status = handle_delivery(
                body,
                signature=self.headers.get("X-Hub-Signature-256") or "",
                event=self.headers.get("X-GitHub-Event") or "",
                delivery=delivery,
                secret=secret,
                admit=dispatcher.admit,
                start=lambda: dispatcher.start_current(delivery),
            )
            self._send(status)

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
            self._send(HTTPStatus.NOT_FOUND)

    return Handler


def serve(config, dispatcher: Dispatcher | None = None) -> None:
    """Serve deliveries until the process is stopped. Never returns."""
    if not config.webhook_secret:
        raise TableError("receiver requires CREW_WEBHOOK_SECRET")
    dispatcher = dispatcher or build_dispatcher(config)
    server = ThreadingHTTPServer(("0.0.0.0", config.receiver_port), _handler(dispatcher, config.webhook_secret))
    server.daemon_threads = True
    _LOG.info("receiver listening on port %s", config.receiver_port)
    server.serve_forever(poll_interval=0.5)
