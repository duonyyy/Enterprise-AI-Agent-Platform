"""Owned PostgreSQL protocol relay that drops one real COMMIT acknowledgement."""

from __future__ import annotations

import socket
import threading

from tests.integration.test_model_gateway_database_outage import OwnedRelay


class CommitAckRelay(OwnedRelay):
    """Plaintext loopback fixture only; observes backend framing, never logs payloads."""

    def __init__(self, host, port):
        self.armed = threading.Event()
        self.dropped = threading.Event()
        super().__init__(host, port)

    def should_drop(self, source):
        return self.armed.is_set()

    def pipe(self, source, target):
        if source.getpeername() != self.target:
            return super().pipe(source, target)
        pending = bytearray()
        try:
            while not self.stopped.is_set():
                data = source.recv(65536)
                if not data:
                    break
                pending.extend(data)
                while len(pending) >= 5:
                    length = int.from_bytes(pending[1:5], "big")
                    if length < 4 or length > 16 * 1024 * 1024:
                        raise ValueError("Invalid owned relay protocol frame")
                    if len(pending) < length + 1:
                        break
                    message = bytes(pending[: length + 1])
                    del pending[: length + 1]
                    if self.should_drop(source) and message == b"C\x00\x00\x00\x0bCOMMIT\x00":
                        self.armed.clear()
                        self.dropped.set()
                        source.shutdown(socket.SHUT_RDWR)
                        target.shutdown(socket.SHUT_RDWR)
                        return
                    target.sendall(message)
        except OSError:
            # A killed child or deliberately dropped ACK owns these sockets.
            return
        finally:
            try:
                target.shutdown(socket.SHUT_WR)
            except OSError:
                return
