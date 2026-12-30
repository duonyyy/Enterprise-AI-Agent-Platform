"""Isolated DEMO-01 HTTPS fixture. No upstream calls, secrets or request bodies in logs."""

import hmac
import json
import re
import socket
import sqlite3
import ssl
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path("/fixture")
DB = "/data/drafts.sqlite"
HEX = re.compile(r"[0-9a-f]{64}")
HOST = "sink.invalid"


def initialize():
    with closing(sqlite3.connect(DB)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS drafts (
            account TEXT NOT NULL, operation TEXT NOT NULL, request TEXT NOT NULL,
            draft TEXT NOT NULL UNIQUE, PRIMARY KEY (account,operation))""")
        db.execute("CREATE TABLE IF NOT EXISTS calls (method TEXT NOT NULL, code INTEGER NOT NULL)")


def commit_draft(db, account, key, request):
    db.execute("BEGIN IMMEDIATE")
    previous = db.execute(
        "SELECT request,draft FROM drafts WHERE account=? AND operation=?", (account, key)
    ).fetchone()
    if previous and previous[0] != request:
        return 409, {}
    draft = previous[1] if previous else "D-" + uuid4().hex
    if not previous:
        db.execute("INSERT INTO drafts VALUES (?,?,?,?)", (account, key, request, draft))
    return 201, {"draftId": draft}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # BaseHTTPRequestHandler would include the operation key in the URL.
        pass

    def _respond(self, code, body):
        raw = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self):
        config = self.server.config
        account = config["account"]
        read = self.command == "GET"
        secret = config["read" if read else "write"]
        if (
            self.headers.get_all("Host") != [HOST]
            or self.headers.get_all("X-Account-Binding") != [account]
            or self.headers.get_all("Authorization") != [f"Bearer {secret}"]
        ):
            self._respond(403, {})
            return
        key = self.headers.get("Idempotency-Key", "")
        request = self.headers.get("X-Request-Hash", "")
        if (
            not HEX.fullmatch(key) or not HEX.fullmatch(request)
            or self.headers.get_all("Idempotency-Key") != [key]
            or self.headers.get_all("X-Request-Hash") != [request]
            or "Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
        ):
            self._respond(400, {})
            return
        with closing(sqlite3.connect(DB)) as db, db:
            if read:
                if self.path != "/operations/" + key:
                    self._respond(404, {})
                    return
                row = db.execute(
                    "SELECT request,draft FROM drafts WHERE account=? AND operation=?", (account, key)
                ).fetchone()
                if not row:
                    code, data = 404, {}
                elif row[0] != request:
                    code, data = 409, {}
                else:
                    code, data = 200, {
                        "accountBindingId": account, "operationKey": key, "requestHash": request,
                        "state": "committed", "output": {"draftId": row[1]},
                    }
            else:
                raw = b'{"itemCode":"DEMO-01","quantity":2}'
                if (
                    self.path != "/drafts" or self.headers.get_all("Content-Type") != ["application/json"]
                    or self.headers.get_all("Content-Length") != [str(len(raw))]
                    or self.rfile.read(len(raw)) != raw
                ):
                    self._respond(422, {})
                    return
                code, data = commit_draft(db, account, key, request)
            db.execute("INSERT INTO calls VALUES (?,?)", (self.command, code))
        # Transaction is durable before the injected failure. The fault is server-owned.
        if not read and code == 201 and config["drop_ack"]:
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return
        self._respond(code, data)

    do_GET = _handle
    do_POST = _handle


class Server(ThreadingHTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        try:
            return self.tls.wrap_socket(conn, server_side=True), addr
        except BaseException:
            conn.close()
            raise


def main():
    config = json.loads((ROOT / "config.json").read_bytes())
    if hmac.compare_digest(config["read"], config["write"]):
        raise ValueError("Separate fixture credentials required")
    Path(DB).parent.mkdir(exist_ok=True)
    initialize()
    mode = sys.argv[1]
    if mode == "counts":
        with closing(sqlite3.connect(DB)) as db:
            counts = dict(db.execute("SELECT method,count(*) FROM calls GROUP BY method"))
            counts["effects"] = db.execute("SELECT count(*) FROM drafts").fetchone()[0]
            print(json.dumps(counts))
    elif mode == "seed":
        # Provision historical evidence directly. This is never a POST or a Tool invocation.
        key, request = json.load(sys.stdin)
        if not HEX.fullmatch(key) or not HEX.fullmatch(request):
            raise ValueError("Bad seed")
        with closing(sqlite3.connect(DB)) as db, db:
            code, receipt = commit_draft(db, config["account"], key, request)
            if code != 201:
                raise ValueError("Fixture identity conflict")
        print(json.dumps(receipt))
    elif mode == "serve":
        with Server(("0.0.0.0", 443), Handler) as server:
            server.config = config
            server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.tls.minimum_version = ssl.TLSVersion.TLSv1_2
            server.tls.load_cert_chain(ROOT / "cert.pem", ROOT / "key.pem")
            print("ready", flush=True)
            server.serve_forever()
    elif mode == "tls":
        context = ssl.create_default_context(cafile=str(ROOT / "cert.pem"))
        with (
            socket.create_connection((HOST, 443), timeout=3) as sock,
            context.wrap_socket(sock, server_hostname=HOST) as tls,
        ):
            print(tls.version())
    else:
        raise ValueError("Unknown fixture mode")


if __name__ == "__main__":
    main()
