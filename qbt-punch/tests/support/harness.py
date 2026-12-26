"""Shared loopback test helpers: port allocation, temp sandboxes, free-port wait."""

from __future__ import annotations

import socket
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = PROJECT_ROOT
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))


def free_port(host: str = "127.0.0.1") -> int:
    """Reserve an ephemeral port; caller must bind it quickly to avoid a race."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def wait_for_listener(host: str, port: int, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.02)
    return False


class TempSandbox:
    """Isolated temp directory; never touches the user's real qBittorrent profile."""

    def __init__(self, prefix: str = "qbt-punch-test-") -> None:
        self._td = tempfile.TemporaryDirectory(prefix=prefix)
        self.root = Path(self._td.name)

    def path(self, name: str) -> Path:
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def cleanup(self) -> None:
        self._td.cleanup()

    def __enter__(self) -> "TempSandbox":
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()
