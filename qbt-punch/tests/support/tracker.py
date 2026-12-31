"""Local HTTP tracker stand-in: records announces, returns a peer list (BEP-3 subset).

Used to answer "what endpoint did the client actually report?" separately from "what
endpoint did the tracker hand to other peers?". `FakeAnnouncer` models the endpoint
selection of `SessionImpl::loadLTSettings()` (announce_ip, announce_port or listen_port
when announce_port == 0); it is NOT libtorrent, so a passing test proves the override
value flows into the reported endpoint under the tested model, not that a real
qBittorrent announced it.
"""

from __future__ import annotations

import socket
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

@dataclass
class AnnounceRecord:
    params: dict = field(default_factory=dict)
    raw_query: str = ""
    peer_ip: str = ""
    at: float = field(default_factory=time.time)
    user_agent: str = ''

    @property
    def info_hash_hex(self) -> str:
        """Raw 20-byte info_hash as hex, matching what the announcer sent."""
        return self.params.get("info_hash", "")

    @property
    def reported_ip(self) -> str:
        return self.params.get("ip", "")

    @property
    def reported_port(self) -> int:
        try:
            return int(self.params.get("port", "0"))
        except (TypeError, ValueError):
            return 0


def decode_info_hash(raw: bytes) -> str:
    return "".join(f"%{b:02x}" for b in raw)


class FakeTracker(ThreadingHTTPServer):
    """Tracker that stores every announce and serves a configurable peer list."""

    daemon_threads = True

    def __init__(self, host: str = "127.0.0.1", port: int = 0, *,
                 interval: int = 30, track_seeds: bool = False) -> None:
        self.track_seeds = track_seeds
        self.seeds: dict[tuple[str, str], tuple[str, int]] = {}
        self.announces: list[AnnounceRecord] = []
        self.peers: list[dict] = []          # [{"ip": .., "port": ..}]
        self.interval = interval
        self.ignore_client_ip = False        # real trackers often use the source address
        self.lock = threading.Lock()
        super().__init__((host, port), _TrackerHandler)
        self.host, self.port = self.server_address[0], self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def announce_url(self) -> str:
        return f"http://{self.host}:{self.port}/announce"

    def add_peer(self, ip: str, port: int) -> None:
        with self.lock:
            self.peers.append({"ip": ip, "port": port})

    def last_announce(self) -> AnnounceRecord | None:
        with self.lock:
            return self.announces[-1] if self.announces else None

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "FakeTracker":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _TrackerHandler(BaseHTTPRequestHandler):
    server: FakeTracker  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.startswith("/announce"):
            self.send_error(404)
            return
        params = {
            key: values[0]
            for key, values in urllib.parse.parse_qs(
                parsed.query, keep_blank_values=True, encoding="latin-1"
            ).items()
        }
        raw = parsed.query
        # info_hash arrives as 20 raw bytes; store the hex form for assertions.
        if "info_hash" in params:
            params["info_hash"] = params["info_hash"].encode("latin-1").hex()
        if "peer_id" in params:
            params["peer_id"] = params["peer_id"].encode("latin-1").decode("latin-1")
        record = AnnounceRecord(params=params, raw_query=raw,
                               peer_ip=self.client_address[0], user_agent=self.headers.get('User-Agent', ''))
        with self.server.lock:
            self.server.announces.append(record)
            peers = list(self.server.peers)
            ignore = self.server.ignore_client_ip
            if self.server.track_seeds:
                # Only publish the HTTP source and announced port, never a supplied IP.
                swarm = record.info_hash_hex
                peer_id = params.get('peer_id', '')
                key = (swarm, peer_id)
                if len(swarm) == 40 and len(peer_id) == 20:
                    if params.get('event') == 'stopped':
                        self.server.seeds.pop(key, None)
                    elif params.get('left') == '0' and 0 < record.reported_port <= 65535:
                        self.server.seeds[key] = (record.peer_ip, record.reported_port)
                    peers = [{'ip': ip, 'port': port}
                             for (info, owner), (ip, port) in self.server.seeds.items()
                             if info == swarm and owner != peer_id]
        if ignore:
            params["ip"] = self.client_address[0]
        body = _bencode_scrape(peers, self.server.interval)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _bencode_int(value: int) -> bytes:
    return f"i{value}e".encode()


def _bencode_str(value: str) -> bytes:
    raw = value.encode("latin-1")
    return f"{len(raw)}:".encode() + raw


def _bencode_peers(peers: list[dict]) -> bytes:
    blob = b""
    for peer in peers:
        blob += socket.inet_aton(peer["ip"]) + int(peer["port"]).to_bytes(2, "big")
    return _bencode_str(blob.decode("latin-1"))


def _bencode_scrape(peers: list[dict], interval: int) -> bytes:
    out = b"d"
    out += _bencode_str("interval") + _bencode_int(interval)
    out += _bencode_str("peers") + _bencode_peers(peers)
    out += _bencode_str("complete") + _bencode_int(len(peers))
    out += _bencode_str("incomplete") + _bencode_int(0)
    out += b"e"
    return out


def parse_scrape_response(payload: bytes) -> dict:
    """Minimal bdecode of the tracker reply: returns {'peers': [(ip, port)], ...}."""
    value, _ = _bdecode(payload, 0)
    if not isinstance(value, dict):
        return {}
    out = dict(value)
    raw = out.get("peers", b"")
    out["peers"] = decode_compact_peers(raw)
    return out


def decode_compact_peers(raw: bytes) -> "list[tuple[str, int]]":
    """BEP-23 compact peer list -> [(ip, port)]."""
    if isinstance(raw, str):
        raw = raw.encode("latin-1")
    peers = []
    for offset in range(0, len(raw) - len(raw) % 6, 6):
        ip = socket.inet_ntoa(raw[offset:offset + 4])
        port = int.from_bytes(raw[offset + 4:offset + 6], "big")
        peers.append((ip, port))
    return peers


def _bdecode(data: bytes, index: int):
    char = data[index:index + 1]
    if char == b"d":
        out: dict = {}
        index += 1
        while data[index:index + 1] != b"e":
            key, index = _bdecode(data, index)
            value, index = _bdecode(data, index)
            out[key.decode("latin-1")] = value
        return out, index + 1
    if char == b"l":
        items: list = []
        index += 1
        while data[index:index + 1] != b"e":
            item, index = _bdecode(data, index)
            items.append(item)
        return items, index + 1
    if char == b"i":
        end = data.index(b"e", index)
        return int(data[index + 1:end]), end + 1
    colon = data.index(b":", index)
    length = int(data[index:colon])
    start = colon + 1
    return data[start:start + length], start + length


def discover_seeds(tracker_url: str, info_hash: bytes, peer_id: bytes, port: int) -> list:
    """Independent loopback leecher: no candidate, client settings or tracker state input."""
    parsed = urllib.parse.urlsplit(tracker_url)
    if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1':
        raise ValueError('loopback tracker required')
    query = urllib.parse.urlencode(dict(info_hash=info_hash, peer_id=peer_id, port=port,
                                        uploaded=0, downloaded=0, left=1, compact=1, event='started'))
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(f'{tracker_url}?{query}', timeout=2) as response:
        return parse_scrape_response(response.read())['peers']


class FakeAnnouncer:
    """Reports the endpoint the fake qBittorrent would announce, per loadLTSettings()."""

    def __init__(self, qbt, tracker_url: str, *, peer_id: str = "-FB0011-",
                 info_hash: str = "0102030405060708090a0b0c0d0e0f1011121314") -> None:
        self.qbt = qbt
        self.tracker_url = tracker_url
        self.peer_id = peer_id
        self.info_hash = info_hash
        self.last: AnnounceRecord | None = None

    def announce(self, *, uploaded: int = 0, downloaded: int = 0, left: int = 0,
                 timeout: float = 5.0) -> dict:
        ip, port, _ = self.qbt.effective_announce()
        parts = [
            ("info_hash", bytes.fromhex(self.info_hash)),   # raw 20 bytes, BEP-3
            ("peer_id", self.peer_id.encode("latin-1")),
            ("port", str(port).encode()),
            ("uploaded", str(uploaded).encode()),
            ("downloaded", str(downloaded).encode()),
            ("left", str(left).encode()),
            ("numwant", b"50"),
            ("compact", b"1"),
            ("event", b"started"),
        ]
        if ip:
            parts.append(("ip", ip.encode()))
        query = "&".join(
            f"{key}={urllib.parse.quote_from_bytes(value, safe='')}"
            for key, value in parts
        )
        url = f"{self.tracker_url}?{query}"
        # Bypass any HTTP_PROXY in the environment: the tracker is loopback-only.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            payload = resp.read()
        self.last = AnnounceRecord(
            params={
                "info_hash": self.info_hash,
                "peer_id": self.peer_id,
                "port": str(port),
                "ip": ip,
                "uploaded": str(uploaded),
                "downloaded": str(downloaded),
                "left": str(left),
                "event": "started",
            },
            raw_query=query,
        )
        return parse_scrape_response(payload)
