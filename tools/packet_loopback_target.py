# -*- coding: utf-8 -*-
"""Small local Winsock target used only to validate the passive capture path."""

from __future__ import annotations

import socket
import sys
import time


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(1)
        print(server.getsockname()[1], flush=True)
        connection, _ = server.accept()
        with connection:
            connection.send(b"loopback-reply")
            incoming = connection.recv(128)
            if incoming != b"loopback-request":
                return 2
        time.sleep(0.25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
