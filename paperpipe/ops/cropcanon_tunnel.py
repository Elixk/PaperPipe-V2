"""Foreground macOS user agent: a loopback listener over one pinned OpenSSH connection.

The peer accepts a restricted key with a single forced command (a byte stream
to CropCanon). No TCP forwarding, interactive shell, HTTP parsing or secrets
are needed here. launchd supervises this process and restarts it on link loss.
"""
from __future__ import annotations

import os
import signal
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path

CONFIG = Path.home() / ".config" / "paperpipe-v2" / "ssh"
ENDPOINT = ("127.0.0.1", 29522)
PEER = "cc-pinned"


class Session(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            # Never fall back to a separate SSH connection when the master dies.
            subprocess.run(
                [*self.server.ssh, "-o", "ProxyCommand=/usr/bin/false", PEER],
                stdin=self.request, stdout=self.request, timeout=180, check=False,
            )
        except subprocess.TimeoutExpired:
            pass


class Relay(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    timeout = 0.5

    def __init__(self, ssh: list[str]):
        self.ssh = ssh
        super().__init__(ENDPOINT, Session)


def main() -> int:
    os.umask(0o077)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with tempfile.TemporaryDirectory(prefix="mux-", dir=CONFIG) as directory:
        control = Path(directory) / "s"
        ssh = ["/usr/bin/ssh", "-T", "-F", str(CONFIG / "config"), "-S", str(control)]
        master = subprocess.Popen([*ssh, "-M", "-N", PEER], stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 20
            while not control.is_socket():
                if master.poll() is not None or time.monotonic() >= deadline or stop.wait(0.1):
                    return 1
            with Relay(ssh) as server:
                while not stop.is_set() and master.poll() is None:
                    server.handle_request()
                return 0 if stop.is_set() else 1
        finally:
            if master.poll() is None:
                master.terminate()
                try:
                    master.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    master.kill()
                    master.wait()


if __name__ == "__main__":
    raise SystemExit(main())
