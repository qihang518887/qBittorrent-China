"""Linux CI only. Exercise the built nox binary, not a mocked announcer."""
import errno
import hashlib
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from qbt_punch.lease import LeaseMaintainer, http_heartbeat
from qbt_punch.manager import EntryVerification, PunchManager
from qbt_punch.webapi import QBittorrentWebClient
from tests.support.bt_peer import bt_handshake_connect
from tests.support.forwarder import Forwarder
from tests.support.harness import free_port
from tests.support.gateway import gateway
from tests.support.stun_server import Behaviour, StunServer
from tests.support.tracker import FakeAnnouncer, FakeTracker, discover_seeds


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def blob(value):
    return str(len(value)).encode() + b':' + value


def fixture(directory, label, url):
    name = label + '.bin'
    data = b'local fixture ' + label.encode()
    (directory / name).write_bytes(data)
    info = (b'd6:lengthi' + str(len(data)).encode() + b'e4:name' + blob(name.encode())
            + b'12:piece lengthi16384e6:pieces20:' + hashlib.sha1(data).digest() + b'7:privatei1ee')
    torrent = directory / (label + '.torrent')
    torrent.write_bytes(b'd8:announce' + blob(url.encode()) + b'4:info' + info + b'e')
    return torrent, hashlib.sha1(info).digest()


def send_proof(endpoint, nonce):
    # Unknown info hash: libtorrent observes the challenge and rejects it without adding a torrent.
    challenge = b'QBT!' + bytes.fromhex(nonce.decode('ascii'))
    require(len(challenge) == 20, 'bad proof length')
    with socket.create_connection(endpoint, timeout=4) as peer:
        peer.sendall(b'\x13BitTorrent protocol' + bytes(8) + challenge + b'-CI0005-abcdefghijkl')
        require(peer.recv(1) == b'', 'proof unexpectedly matched a real torrent')


def candidate_reachable(endpoint, baseline_hash):
    class Candidate:
        def effective_announce(self):
            return (*endpoint, None)

    with FakeTracker(track_seeds=True) as directory:
        FakeAnnouncer(Candidate(), directory.announce_url, peer_id='-CD0001-abcdefghijkl',
                      info_hash=baseline_hash.hex()).announce()
        discovered = discover_seeds(directory.announce_url, baseline_hash, b'-CV0001-abcdefghijkl', 51002)
        require(discovered == [endpoint], 'candidate discovery mismatch')
        return bt_handshake_connect(discovered[0], baseline_hash, b'-CV0001-abcdefghijkl').ok


def verify_and_restore(root, client, forward, baseline_hash, check, query, listen_port):
    # The isolated candidate directory is separate from the client's real tracker.
    # A bootstrap announce can never satisfy the post-apply assertion.
    def verify(result, generation):
        endpoint = (result.candidate.ip, result.candidate.port)
        require(endpoint == ('127.0.0.1', forward.public_port), 'unexpected STUN result')

        if not candidate_reachable(endpoint, baseline_hash):
            return None
        return EntryVerification(*endpoint, True, True, 'isolated candidate handshake', generation=generation)

    active_hash = None

    def healthy(lease):
        if active_hash is None:
            return forward.public_port == lease.public_port
        peers = query(active_hash)
        require(peers == [(lease.public_ip, lease.public_port)], 'stale tracker entry missing')
        return bt_handshake_connect(peers[0], active_hash, b'-CI0002-abcdefghijkl').ok

    def unexpected(_):
        raise AssertionError('revocation must precede traffic and heartbeat checks')

    manager = PunchManager(client, state_path=str(root / 'lease.json'))
    with StunServer(mapping=('127.0.0.1', forward.public_port)) as stun, LeaseMaintainer(
            manager, stun.server_address, bind_ip='127.0.0.1', source_port=free_port(), listen_port=listen_port,
            verifier=verify, healthy=healthy, peer_active=unexpected, heartbeat=unexpected) as loop:
        applied = loop.step()
        require(applied.action == 'applied', applied.detail)
        active_hash = check('override', forward.public_port)
        forward.block()
        before = len(forward.connections)
        restored = loop.step()
        require(any(conn.error == 'blocked' for conn in forward.connections[before:]),
                'no independent inbound attempt reached the blocked entry')
        require(restored.action == 'restored' and restored.code == 'lease_restored', restored.detail)
        print('blocked inbound confirmed; lease automatically restored', flush=True)
        require(not manager.has_active_override(), 'active lease after loss')
        require(stun.connection_count == 1, 'unexpected repeat probe')
        check('restored', listen_port)


def fetch_piece(endpoint, info_hash, expected_data, china_version=None):
    from tests.support.bt_peer import build_handshake, parse_handshake
    from tests.support.tracker import _bdecode

    with socket.create_connection(endpoint, timeout=6) as sock, sock.makefile('rb') as reader:
        source = sock.getsockname()
        own = b'-CI0003-abcdefghijkl'
        reserved = bytes.fromhex('0000000000100000') if china_version else bytes(8)  # BEP 10
        sock.sendall(build_handshake(info_hash, own, reserved))
        reply = parse_handshake(reader.read(68))
        require(reply['info_hash'] == info_hash and reply['peer_id'] != own, 'bad seed handshake')
        sock.sendall(b'\x00\x00\x00\x01\x02')  # interested
        requested = False
        identified = False
        for _ in range(32):
            size, = struct.unpack('!I', reader.read(4))
            require(size <= 65536, 'oversized peer frame')
            frame = reader.read(size)
            if frame[:2] == b'\x14\x00':
                handshake, _ = _bdecode(frame, 2)
                require(handshake.get('v') == f'qBittorrent-China/{china_version}'.encode(), 'wrong Peer name')
                require(reply['peer_id'].startswith(b'-qB'), 'upstream Peer ID changed')
                identified = True
                print('Peer identity:', handshake['v'].decode(), 'with qB fingerprint', flush=True)
            elif frame == b'\x01' and not requested:  # unchoke
                sock.sendall(struct.pack('!IBIII', 13, 6, 0, 0, len(expected_data)))
                requested = True
            elif frame[:1] == b'\x07':
                require(not china_version or identified, 'missing extended handshake')
                require(requested and frame[1:] == bytes(8) + expected_data, 'wrong piece payload')
                return source
        raise RuntimeError('no piece received')


def verify_idle_renewal(root, client, inner, baseline, check, query, listener,
                        clock=time.monotonic, wait=time.sleep, transfer=False):
    # Model only: outbound traffic from B creates/refreshes P; inbound checks never extend it.
    beats = []
    proofs = []
    expires = 0
    active_hash = None
    active_endpoint = None

    def peer_active(lease):
        nonlocal active_endpoint
        observed, active_endpoint = active_endpoint, None
        return observed == (lease.public_ip, lease.public_port)

    def mapping(peer, index):
        nonlocal expires
        require(peer == expected and index in (0, 1), 'unexpected STUN source or repeat')
        expires = clock() + 16
        return entries[index].endpoint

    class Heartbeat(BaseHTTPRequestHandler):
        def do_HEAD(self):
            nonlocal expires
            if self.client_address != expected or clock() >= expires:
                self.send_response_only(403)
            else:
                beats.append(clock())
                expires = beats[-1] + 16
                self.send_response_only(200)
            self.send_header('Connection', 'close')
            self.end_headers()

    def verify(result, generation):
        endpoint = (result.candidate.ip, result.candidate.port)
        require(endpoint == entries[len(proofs)].endpoint, 'wrong generation endpoint')
        require(candidate_reachable(endpoint, baseline), 'new candidate handshake failed')
        proofs.append(generation)
        return EntryVerification(*endpoint, True, True, 'two-hop handshake', generation=generation)

    def healthy(lease):
        if active_hash is None:
            return clock() < expires
        peers = query(active_hash)
        require(peers == [(lease.public_ip, lease.public_port)], 'unexpected active tracker result')
        return bt_handshake_connect(peers[0], active_hash, b'-CI0002-abcdefghijkl').ok

    manager = PunchManager(client, state_path=str(root / 'renewal.json'))
    with Forwarder(inner.endpoint) as first, Forwarder(inner.endpoint) as second, \
            StunServer('127.0.0.2', mapping=mapping) as stun, StunServer('127.0.0.3', mapping=mapping) as other, \
            HTTPServer(('127.0.0.1', 0), Heartbeat) as http:
        source = free_port()
        expected = ('127.0.0.1', source)
        entries = (first, second)
        first.admit = lambda: stun.connection_count == 1 and clock() < expires
        second.admit = lambda: stun.connection_count == 2 and clock() < expires
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        try:
            with LeaseMaintainer(manager, stun.server_address, bind_ip=expected[0], source_port=source,
                                 second_server=other.server_address,
                                 listen_port=listener, verifier=verify, healthy=healthy, peer_active=peer_active,
                                 heartbeat=lambda lease: http_heartbeat(lease, port=http.server_port)) as loop:
                require(loop.step().action == 'applied', 'initial lease failed')
                started = clock()
                active_hash = check('idle-first', first.public_port)
                if transfer:
                    wait(max(0, started + 7 - clock()))
                    endpoint, = query(active_hash)
                    require(endpoint == first.endpoint, 'wrong tracker endpoint for transfer')
                    data = (root / 'idle-first.bin').read_bytes()
                    before = len(first.connections), len(inner.connections)
                    peer = fetch_piece(endpoint, active_hash, data)
                    outer_flow, = [c for c in first.connections[before[0]:] if c.source == peer]
                    inner_flow, = [c for c in inner.connections[before[1]:] if c.source == outer_flow.upstream_source]
                    for _ in range(50):
                        if all(c.bytes_down >= 68 + 13 + len(data) for c in (outer_flow, inner_flow)):
                            break
                        wait(0.01)
                    else:
                        raise RuntimeError('piece did not cross both hops')
                    require(clock() < expires, 'transfer missed the original lease')
                    expires = clock() + 16
                    active_endpoint = endpoint
                    wait(max(0, started + 10 - clock()))
                    require(loop.step().code == 'peer_active' and not beats, 'redundant idle heartbeat')
                    print('two-hop piece verified; first heartbeat suppressed', flush=True)
                    started += 10
                    before = len(first.connections), len(inner.connections)
                    fetch_piece(('127.0.0.1', listener), baseline, (root / 'baseline.bin').read_bytes())
                    require(before == (len(first.connections), len(inner.connections)), 'direct flow crossed mapping')
                    print('direct piece verified; idle heartbeat still required', flush=True)
                for offset in (10, 20, 30):
                    wait(max(0, started + offset - clock()))
                    require(loop.step().code == 'kept_alive', 'idle refresh failed')
                    require(len(beats) == offset // 10 and abs(beats[-1] - started - offset) < 2,
                            'missing or mistimed same-source heartbeat')
                require(stun.connection_count == other.connection_count == 1, 'lease unexpectedly re-probed')
                print('three same-source heartbeats, one dual STUN round; stopping refresh', flush=True)
                wait(17)
                before = len(first.connections)
                require(loop.step().action == 'restored', 'expired entry not withdrawn')
                require(any(c.error == 'blocked' for c in first.connections[before:]), 'expired path not tested')
                require(len(beats) == 3, 'refreshed after expiry')
                active_hash = None
                check('idle-expired', listener)
                require(loop.step().action == 'applied', 'replacement lease failed')
                require(len(proofs) == 2 and proofs[0] is not proofs[1], 'proof reused')
                check('idle-reverified', second.public_port)
                require(not candidate_reachable(first.endpoint, baseline), 'old entry revived')
                require(stun.connection_count == other.connection_count == 2, 'unexpected probe count')
                print('replacement verified: two rounds from one source, two probes per server', flush=True)
            check('idle-cleanup', listener)
        finally:
            http.shutdown()
            worker.join(2)


def exercise(root, process, tracker, forward, verifier=None, mode=None, inner=None, idle=None, replacement=None,
             *, check_reannounce=False, igd=None):
    origin = 'http://127.0.0.1:18081'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def api(path, **fields):
        body = urllib.parse.urlencode(fields).encode() if fields else None
        req = urllib.request.Request(origin + '/api/v2/' + path, body, {'Referer': origin + '/'})
        with opener.open(req, timeout=3) as response:
            return response.read()

    def wait_for(check, message, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            require(process.poll() is None, 'client exited early')
            if check():
                return
            time.sleep(0.2)
        raise RuntimeError(message)

    def ready():
        try:
            return bool(api('app/version'))
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            return False

    def prefs():
        return json.loads(api('app/preferences'))

    def configure(**values):
        api('app/setPreferences', json=json.dumps(values))
        wait_for(lambda: values.items() <= prefs().items(), 'preference readback failed')

    def query(info_hash):
        return discover_seeds(tracker.announce_url, info_hash, b'-CI0001-abcdefghijkl', 51001)

    def check(label, expected_port):
        # New private fixture per phase avoids relying on tracker reannounce intervals.
        torrent, info_hash = fixture(root, label, tracker.announce_url)
        body = (b'--qbtFixture\r\nContent-Disposition: form-data; name="savepath"\r\n\r\n'
                + str(root).encode() + b'\r\n--qbtFixture\r\nContent-Disposition: form-data; '
                b'name="torrents"; filename="test.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'
                + torrent.read_bytes() + b'\r\n--qbtFixture--\r\n')
        req = urllib.request.Request(origin + '/api/v2/torrents/add', body, {
            'Referer': origin + '/', 'Content-Type': 'multipart/form-data; boundary=qbtFixture'})
        with opener.open(req, timeout=5) as response:
            require(json.load(response)['success_count'] == 1, 'fixture rejected')
        try:
            wait_for(lambda: bool(query(info_hash)), label + ': no seed announce')
        except RuntimeError:
            tasks = json.loads(api('torrents/info?hashes=' + info_hash.hex()))
            statuses = json.loads(api('torrents/trackers?hash=' + info_hash.hex())) if tasks else []
            print(label, 'task state/progress:', [(t['state'], t['progress']) for t in tasks],
                  'tracker status:', [(t['status'], t.get('msg', '')) for t in statuses],
                  'queue enabled:', prefs()['queueing_enabled'], flush=True)
            with tracker.lock:
                events = [(r.params.get('event'), r.params.get('left'), r.reported_port)
                          for r in tracker.announces if r.info_hash_hex == info_hash.hex()
                          and r.reported_port != 51001]
            print(label, 'client announces:', events, flush=True)
            raise
        endpoints = query(info_hash)
        require(endpoints == [('127.0.0.1', expected_port)], f'{label}: unexpected tracker endpoints {endpoints}')
        attempt = bt_handshake_connect(endpoints[0], info_hash, b'-CI0001-abcdefghijkl')
        require(attempt.ok, label + ': ' + attempt.error)
        require(prefs()['listen_port'] == 18080, 'listener changed')
        print(label, 'observed TCP port', expected_port, 'BT handshake OK', flush=True)
        return info_hash

    wait_for(ready, 'local Web API unavailable')
    require(prefs()['announce_port'] == 0, 'non-default baseline')
    configure(dht=False, pex=False, lsd=False, upnp=False, ssrf_mitigation=False)
    if mode in ('--renewal', '--reprobe', '--replay'):
        # Five distinct fixtures must announce; the fourth otherwise queues behind three seeds.
        configure(queueing_enabled=False)
    baseline = check('baseline', 18080)

    if mode == '--observe':
        require(prefs()['inbound_observation_status'] == 'off' and not prefs()['observed_ipv4'], 'enabled by default')
        configure(observed_ipv4='127.0.0.1')
        wait_for(lambda: prefs()['inbound_observation_status'] in ('idle', 'inbound_activity'), 'no passive sample')
        for invalid in ('192.0.2.1', '::1', '0.0.0.0', 'not-an-address', 123):
            api('app/setPreferences', json=json.dumps({'observed_ipv4': invalid}))
            require(prefs()['observed_ipv4'] == '127.0.0.1', 'invalid observation address accepted')
        configure(anonymous_mode=True)
        require(prefs()['inbound_observation_status'] == 'restricted', 'anonymous observation not suspended')
        configure(observed_ipv4='')
        require(prefs()['inbound_observation_status'] == 'off', 'passive observation still enabled')
        configure(anonymous_mode=False)
        require(prefs()['announce_port'] == 0 and prefs()['announce_ip'] == '', 'passive observation changed announce')
        check('observer-disabled', 18080)
        print('passive observation: off, sample, invalid input, privacy guard and disable OK', flush=True)
        return

    def check_existing(expected):
        if not check_reannounce:
            return
        wait_for(lambda: query(baseline) == [('127.0.0.1', expected)],
                 f'existing torrent did not reannounce {expected}')
        endpoint, = query(baseline)
        require(endpoint == ('127.0.0.1', expected), 'existing torrent endpoint changed')
        require(bt_handshake_connect(endpoint, baseline, b'-CI0003-abcdefghijkl').ok,
                'existing torrent handshake failed')
        print('existing torrent', baseline.hex(), 'tracker + handshake', expected, flush=True)

    def check_ipv6(port, active):
        if not check_reannounce:
            return
        if active:
            attempt = bt_handshake_connect(('::1', port), baseline, b'-CI0004-abcdefghijkl')
            require(attempt.ok, 'IPv6 direct handshake: ' + attempt.error)
        else:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                require(client.connect_ex(('::1', port)) == errno.ECONNREFUSED, 'stale IPv6 listener')
        print('IPv6 direct', port, 'handshake OK' if active else 'withdrawn', flush=True)

    if mode in ('--punch-switch', '--punch-busy'):
        sink, targets = idle
        if mode == '--punch-busy':
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as occupied:
                occupied.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                occupied.bind(('::1', forward.public_port))
                occupied.listen(1)
                configure(tcp_punch_targets=targets)
                marker = f'[qbt-punch] IPv6 bind failed: {forward.public_port}'
                wait_for(lambda: any(marker in row['message'] for row in json.loads(api('log/main'))),
                         'missing IPv6 bind failure')
                wait_for(lambda: not prefs()['tcp_punch_port'], 'busy IPv6 port retained')
                require(not select.select([sink], [], [], 6)[0], 'heartbeat during bind failure')
                check_existing(18080)
                check_ipv6(18080, True)
                print(marker, 'original dual-stack listener intact', flush=True)
            check_ipv6(forward.public_port, False)
        else:
            configure(tcp_punch_targets=targets)
            wait_for(lambda: prefs()['tcp_punch_port'] == forward.public_port, 'missing initial candidate')
            check_existing(forward.public_port)
            check_ipv6(forward.public_port, True)
            sink.settimeout(8)
            conn, peer = sink.accept()
            with conn, conn.makefile('rb') as reader:
                conn.settimeout(2)
                require(peer == ('127.0.0.1', 18080), 'wrong initial source')
                require(reader.readline(128) == b'HEAD / HTTP/1.1\r\n', 'missing initial keepalive')
                require(reader.readline(128).startswith(b'Host: ') and reader.readline(128) == b'Connection: close\r\n'
                        and reader.readline(128) == b'\r\n', 'invalid headers')
                conn.sendall(b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n')
            configure(current_network_interface='lo', current_interface_address='127.0.0.1')
            wait_for(lambda: not prefs()['tcp_punch_port'], 'stale port after binding change')
            check_existing(18080)
            check_ipv6(forward.public_port, False)
            require(not select.select([sink], [], [], 6)[0], 'old heartbeat survived switch')
            configure(current_network_interface='qbt-missing')
            configure(tcp_punch_targets='')
            configure(tcp_punch_targets=targets)
            wait_for(lambda: igd.valid == 2, 'missing gateway notification on invalid interface')
            require(not select.select([sink], [], [], 6)[0] and not prefs()['tcp_punch_port'], 'interface bypassed')
            print('binding any -> lo -> missing: withdrawn, no old heartbeat', flush=True)
            configure(current_network_interface='', current_interface_address='')
            # Simulate a fresh gateway mapping notification only after restoring the valid binding.
            configure(tcp_punch_targets='')
            configure(tcp_punch_targets=targets)
        wait_for(lambda: prefs()['tcp_punch_port'] == replacement.public_port, 'recovery failed', timeout=40)
        check_existing(replacement.public_port)
        check_ipv6(replacement.public_port, True)
        configure(tcp_punch_targets='')
        check_existing(18080)
        check_ipv6(replacement.public_port, False)
        print(mode, 'recovered and disabled OK', flush=True)
        return
    if mode == '--punch-guards':
        sink, targets = idle
        require(prefs()['tcp_punch_targets'] == targets, 'persisted targets not loaded')
        configure(tcp_punch_targets='')
        configure(tcp_punch_targets=targets)
        wait_for(lambda: prefs()['tcp_punch_port'] == forward.public_port, 'persisted listener did not share port')
        wait_for(lambda: query(baseline) == [forward.endpoint], 'filtered port was not announced')
        require(not bt_handshake_connect(query(baseline)[0], baseline, b'-CI0005-abcdefghijkl').ok, 'restricted mapping admitted a peer')
        require(prefs()['tcp_punch_port'] == forward.public_port, 'external verification incorrectly required')
        configure(announce_port=18123)
        wait_for(lambda: not prefs()['tcp_punch_port'], 'manual override not respected')
        wait_for(lambda: query(baseline) == [('127.0.0.1', 18123)], 'manual override not announced')
        configure(tcp_punch_targets='')
        require(prefs()['announce_port'] == 18123, 'disabling overwrote manual edit')
        configure(announce_port=0, anonymous_mode=True)
        configure(tcp_punch_targets=targets)
        wait_for(lambda: igd.valid >= 2, 'missing anonymous fixture')
        require(not select.select([sink], [], [], 6)[0] and not prefs()['tcp_punch_port'], 'anonymous mode leaked')
        configure(tcp_punch_targets='')
        configure(anonymous_mode=False, proxy_type='SOCKS5', proxy_ip='127.0.0.1', proxy_port=18333)
        configure(tcp_punch_targets=targets)
        wait_for(lambda: igd.valid >= 3, 'missing proxy fixture')
        require(not select.select([sink], [], [], 6)[0] and not prefs()['tcp_punch_port'], 'proxy bypassed')
        print('persisted listener, filtered inbound, manual port, anonymity and proxy guards OK', flush=True)
        return
    if mode in ('--punch', '--punch-conflict'):
        sink, targets = idle
        require(not prefs()['tcp_punch_targets'] and not prefs()['tcp_punch_port'], 'punch enabled by default')
        configure(tcp_punch_targets='auto')
        require(not prefs()['tcp_punch_port'], 'auto activated without an IPv4 UPnP mapping')
        configure(tcp_punch_targets='')
        targets = targets.replace('127.0.0.1:', 'localhost:')
        for invalid in (123, '::1:3478', targets.replace('127.0.0.3', '127.0.0.2')):
            api('app/setPreferences', json=json.dumps({'tcp_punch_targets': invalid}))
            require(not prefs()['tcp_punch_targets'], 'invalid targets accepted')
        configure(tcp_punch_targets=targets)
        if mode == '--punch-conflict':
            require(not select.select([sink], [], [], 7)[0], 'conflict triggered heartbeat')
            require(not prefs()['tcp_punch_port'], 'conflicting STUN answers activated')
            check_existing(18080)
            return
        wait_for(lambda: prefs()['tcp_punch_port'] == forward.public_port, 'consistent STUN not applied')
        applied = time.monotonic()
        check_existing(forward.public_port)
        check_ipv6(forward.public_port, True)
        sink.settimeout(7)
        for tick in (1, 2, 3):
            if tick == 2:
                endpoint, = query(baseline)
                require(endpoint == forward.endpoint, 'piece did not use the advertised port')
                build = json.loads(api('app/buildInfo'))
                enhanced = api('app/version').decode().removeprefix('v')
                require(enhanced.startswith(build['upstreamVersion'] + '.'), 'upstream API version changed')
                with tracker.lock:
                    require(any(r.info_hash_hex == baseline.hex() and r.params.get('peer_id', '').startswith('-qB')
                                and r.user_agent == 'qBittorrent Enhanced/' + enhanced for r in tracker.announces),
                            'upstream Tracker identity changed')
                fetch_piece(endpoint, baseline, (root / 'baseline.bin').read_bytes(), build['chinaVersion'])
                print('piece received between two fixed heartbeats', flush=True)
            conn, peer = sink.accept()
            with conn:
                elapsed = time.monotonic() - applied
                require(abs(elapsed - 5 * tick) < 1.5, 'unexpected heartbeat interval')
                require(peer == ('127.0.0.1', 18080), 'punch source changed')
                conn.settimeout(2)
                with conn.makefile('rb') as request:
                    require(request.readline(128) == b'HEAD / HTTP/1.1\r\n', 'wrong heartbeat method')
                    require(request.readline(128) == f'Host: localhost:{sink.getsockname()[1]}\r\n'.encode(), 'wrong host')
                    require(request.readline(128) == b'Connection: close\r\n' and request.readline(128) == b'\r\n', 'bad headers')
                status = b'503 Unavailable' if tick == 3 else b'204 No Content'
                conn.sendall(b'HTTP/1.1 ' + status + b'\r\nConnection: close\r\nX-Test: ' + b'a' * 2048 + b'\r\n\r\n')
                print('punch heartbeat', tick, peer, round(elapsed, 2), status, flush=True)
        wait_for(lambda: not prefs()['tcp_punch_port'], 'failed keepalive did not restore')
        check_existing(18080)
        check_ipv6(forward.public_port, False)
        wait_for(lambda: prefs()['tcp_punch_port'] == replacement.public_port, 'automatic reprobe failed', timeout=40)
        check_existing(replacement.public_port)
        configure(tcp_punch_targets='')
        check_existing(18080)
        require(not prefs()['tcp_punch_port'] and not prefs()['announce_port'], 'stale port')
        require(not select.select([sink], [], [], 6)[0], 'heartbeat after disable')
        return
    if mode in ('--conflict', '--silent', '--wrong-client'):
        # Wait through the first 10 s tick and the second request's 3 s deadline.
        require(not select.select([verifier], [], [], 16)[0], 'unconfirmed mapping reached verifier')
        check(mode[2:] + '-unchanged', 18080)
        require(prefs()['announce_port'] == 0, 'unconfirmed mapping changed preferences')
    elif mode == '--renewal':
        verify_idle_renewal(root, QBittorrentWebClient(origin), inner, baseline, check, query, 18080, transfer=True)
    elif verifier is None:
        verify_and_restore(root, QBittorrentWebClient(origin), forward, baseline, check, query, 18080)
    else:
        with verifier.accept()[0] as channel, channel.makefile('rb') as stream:
            channel.settimeout(12)
            ticket = stream.readline(128)
            nonce, port = ticket.split()
            require(len(nonce) == 32 and int(port) == forward.public_port, 'wrong candidate ticket')
            if mode in ('--restricted', '--no-forward'):
                failed = forward if mode == '--restricted' else inner
                failed.block()
                require(not candidate_reachable(forward.endpoint, baseline), 'unverified path accepted')
                require(any(c.error == 'blocked' for c in failed.connections), 'wrong failure location')
                require(bool(inner.connections) == (failed is inner), 'unexpected inner connection')
                channel.shutdown(socket.SHUT_WR)
                require(stream.read(1) == b'', 'unverified candidate applied')
                check(mode[2:] + '-rejected', 18080)
                require(prefs()['announce_port'] == 0, 'failed verification changed preferences')
                return
            if mode == '--wrong-ticket':
                channel.sendall(bytes([ticket[0] ^ 1]) + ticket[1:])
                require(stream.read(1) == b'', 'wrong verification ticket accepted')
                check('wrong-ticket-rejected', 18080)
                require(prefs()['announce_port'] == 0, 'invalid ticket changed preferences')
                return
            require(candidate_reachable(('127.0.0.1', int(port)), baseline), 'candidate unreachable')
            if igd is not None:
                send_proof(forward.endpoint, b'0' * 32 if mode == '--bad-proof' else nonce)
            if mode == '--partial-ticket':
                sent = time.monotonic()
                channel.sendall(ticket[:-1])
                channel.settimeout(18)
                require(stream.read(1) == b'', 'partial response activated mapping')
                require(10 <= time.monotonic() - sent < 18, 'partial ticket deadline missing')
                check('partial-ticket-expired', 18080)
                require(prefs()['announce_port'] == 0, 'expired ticket persisted')
                return
            channel.sendall(ticket)
            if mode == '--bad-proof':
                require(stream.read(1) == b'', 'correct ticket with unrelated inbound proof accepted')
                check('bad-proof-rejected', 18080)
                return
            require(stream.readline(64) == b'applied\n', 'native verification rejected')
            applied_at = time.monotonic()
            before = [len(hop.connections) for hop in (forward, inner)]
            active = check('native', forward.public_port)
            for hop, start in zip((forward, inner), before):
                wait_for(lambda: any(c.upstream_ok and c.bytes_up >= 68 and c.bytes_down >= 68
                                     for c in hop.connections[start:]), 'handshake bypassed a hop')
            print('two-hop handshake', forward.public_port, '->', inner.public_port, '-> 18080', flush=True)
            check_existing(forward.public_port)
            check_ipv6(forward.public_port, True)
            require(prefs()['announce_port'] == 0, 'persistent override not permitted')
            if mode == '--duplicate-ticket':
                channel.sendall(ticket[:1])
                channel.settimeout(4)
                require(stream.read(1) == b'', 'duplicate response did not revoke')
                wait_for(lambda: query(active) == [('127.0.0.1', 18080)], 'duplicate left stale mapping')
                check('duplicate-ticket-rejected', 18080)
                return
            if mode in ('--native-idle', '--gateway-loss'):
                sink, source = idle
                sink.settimeout(13)
                for tick in ((1,) if mode == '--gateway-loss' else (1, 2)):
                    conn, peer = sink.accept()
                    with conn:
                        elapsed = time.monotonic() - applied_at
                        require(abs(elapsed - tick * 10) < 2, 'wrong heartbeat interval')
                        require(peer == ('127.0.0.1', source), 'wrong native heartbeat source')
                        conn.settimeout(2)
                        with conn.makefile('rb') as request:
                            require(request.readline(128) == b'HEAD / HTTP/1.1\r\n', 'unexpected heartbeat')
                            require(request.readline(128) == b'Host: 127.0.0.1\r\n', 'unexpected host')
                            require(request.readline(128) == b'Connection: close\r\n', 'missing close')
                            require(request.readline(128) == b'\r\n', 'unexpected header')
                        status = b'204 No Content' if tick == 1 else b'503 Unavailable'
                        conn.sendall(b'HTTP/1.1 ' + status + b'\r\nConnection: close\r\n\r\n')
                        print('native same-source heartbeat', tick, round(elapsed, 2), status, flush=True)
                if mode == '--gateway-loss':
                    require(igd.valid == 1, 'initial gateway lookup missing')
                    igd.client = '127.0.0.4'
                    channel.settimeout(9)
                    require(stream.read(1) == b'', 'gateway reassignment did not revoke')
                    elapsed = time.monotonic() - applied_at
                    require(14 <= elapsed < 19 and igd.valid == 2, 'wrong gateway revocation time')
                    check('gateway-restored', 18080)
                    wait_for(lambda: query(baseline) == [('127.0.0.1', 18080)], 'stale baseline mapping')
                    require(prefs()['announce_port'] == 0, 'gateway loss changed preferences')
                    require(not select.select([sink], [], [], max(0, 22 - elapsed))[0], 'heartbeat after revocation')
                    print('gateway reassigned after successful heartbeat; revoked at', round(elapsed, 2), flush=True)
                    return
                channel.settimeout(4)
                require(stream.read(1) == b'', 'failed heartbeat did not revoke')
                check('heartbeat-restored', 18080)
                require(prefs()['announce_port'] == 0, 'heartbeat changed preferences')
                return
            if mode == '--anonymous':
                configure(anonymous_mode=True)
                require(stream.read(1) == b'', 'anonymous mode did not revoke the test lease')
                require(not select.select([verifier], [], [], 12)[0], 'verification restarted in anonymous mode')
                require(prefs()['anonymous_mode'] and prefs()['announce_port'] == 0, 'privacy edit lost')
                configure(anonymous_mode=False)
                check('privacy-restored', 18080)
                return
            if mode == '--user-edit':
                with Forwarder(('127.0.0.1', 18080)) as manual:
                    configure(announce_port=manual.public_port)
                    require(stream.read(1) == b'', 'user edit failed to terminate verification')
                    check('user-edit-preserved', manual.public_port)
                    require(not select.select([verifier], [], [], 12)[0], 'retry after manual edit')
                    require(prefs()['announce_port'] == manual.public_port, 'user port overwritten')
                return
            if mode == '--expiry':
                channel.settimeout(35)
                require(stream.read(1) == b'', 'verification lease did not expire')
                elapsed = time.monotonic() - applied_at
                require(28 <= elapsed <= 35, f'unexpected verification lifetime {elapsed:.2f}s')
                check('expiry-restored', 18080)
                require(prefs()['announce_port'] == 0, 'expiry changed preferences')
                return
            failed = inner if mode == '--inner-loss' else forward
            failed.block()
            prior = len(failed.connections)
            inner_prior = len(inner.connections)
            stale, = query(active)
            require(stale == forward.endpoint, 'tracker no longer points at the tested entry')
            require(not bt_handshake_connect(stale, active, b'-CI0002-abcdefghijkl').ok, 'entry still live')
            require(any(c.error == 'blocked' for c in failed.connections[prior:]), 'entry not blocked')
            require((len(inner.connections) > inner_prior) == (failed is inner), 'unexpected failure location')
            channel.shutdown(socket.SHUT_WR)
            require(stream.read(1) == b'', 'verification channel did not close')
        check('native-restored', 18080)
        check_existing(18080)
        check_ipv6(forward.public_port, False)
        if mode in ('--reprobe', '--replay'):
            with verifier.accept()[0] as retry, retry.makefile('rb') as replies:
                retry.settimeout(8)
                fresh = replies.readline(128)
                new_nonce, new_port = fresh.split()
                require(len(new_nonce) == 32 and new_nonce != nonce, 'reused ticket nonce')
                require(int(new_port) == replacement.public_port, 'stale candidate after loss')
                require(not candidate_reachable(forward.endpoint, baseline), 'old entry revived')
                if mode == '--replay':
                    # Keep the new port correct, changing only the generation identifier.
                    retry.sendall(nonce + b' ' + new_port + b'\n')
                    require(replies.read(1) == b'', 'old generation accepted')
                    check('old-generation-rejected', 18080)
                else:
                    require(candidate_reachable(replacement.endpoint, baseline), 'replacement unreachable')
                    if igd is not None:
                        send_proof(replacement.endpoint, new_nonce)
                    retry.sendall(fresh)
                    require(replies.readline(64) == b'applied\n', 'replacement rejected')
                    check('native-reverified', replacement.public_port)
                    check_existing(replacement.public_port)
                    check_ipv6(replacement.public_port, True)
                    retry.shutdown(socket.SHUT_WR)
                    require(replies.read(1) == b'', 'replacement not withdrawn')
                    check('replacement-restored', 18080)
                    check_existing(18080)
                    check_ipv6(replacement.public_port, False)
    require(prefs()['announce_port'] == 0 and prefs()['announce_ip'] == '', 'baseline not restored')


def main():
    require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.geteuid() != 0, 'non-root CI only')
    require(os.stat('/proc/self/ns/net').st_ino != int(sys.argv[2]), 'missing network namespace')
    require([name for _, name in socket.if_nameindex()] == ['lo'], 'loopback only')
    binary = Path(sys.argv[1]).resolve(strict=True)
    require(len(sys.argv) in (3, 4), 'unexpected arguments')
    option = sys.argv[3] if len(sys.argv) == 4 else ''
    dual = option.startswith('--dual-')
    mode = ('--' + option[7:]) if dual else (option or None)
    punch_modes = ('--punch', '--punch-conflict', '--punch-guards', '--punch-switch', '--punch-busy')
    punch = mode in punch_modes
    dual_only = (*punch_modes, '--conflict', '--silent', '--wrong-client', '--gateway-loss', '--bad-proof',
                 '--partial-ticket', '--duplicate-ticket')
    require(not dual or mode in ('--reprobe', '--restricted', *dual_only), 'unknown dual mode')
    require(dual or mode not in dual_only, 'second target required')
    with tempfile.TemporaryDirectory() as temp, FakeTracker(track_seeds=True, interval=1800 if dual else 30) as tracker, \
            Forwarder(('127.0.0.1', 18080)) as inner, Forwarder(inner.endpoint) as forward, \
            socket.socket() as verifier, socket.socket() as sink, \
            Forwarder(inner.endpoint) as replacement, \
            (gateway('127.0.0.4' if mode == '--wrong-client' else '127.0.0.1') if dual else nullcontext()) as igd, \
            StunServer('127.0.0.2' if dual else '127.0.0.1',
                       mapping=lambda peer, index: (forward if index == 0 else replacement).endpoint) as stun, \
            (StunServer('127.0.0.3', mapping=replacement.endpoint if mode in ('--conflict', '--punch-conflict') else stun.mapping,
                        behaviour=Behaviour.SILENT if mode == '--silent' else Behaviour.ECHO)
             if dual else nullcontext()) as second:
        root = Path(temp)
        config = root / 'qBittorrent/config/qBittorrent.conf'
        config.parent.mkdir(parents=True)
        config.write_text('[Preferences]\nWebUI\\Address=127.0.0.1\nWebUI\\LocalHostAuth=false\n')
        env = {'HOME': temp, 'PATH': '/usr/bin:/bin', 'LD_LIBRARY_PATH': os.getenv('LD_LIBRARY_PATH', '')}
        require(mode in (None, '--observe', '--native', '--wrong-ticket', '--user-edit', '--expiry',
                         '--restricted', '--no-forward', '--inner-loss', '--renewal', '--native-idle',
                         '--reprobe', '--replay', '--anonymous', *dual_only),
                'unknown test mode')
        if dual:
            env['QBT_CHINA_REUSE_TCP_PORT'] = '18080'
            env['QBT_CHINA_TEST_IGD_PORT'] = str(igd.discovery_port)
            env['QBT_CHINA_TEST_SECOND_STUN_PORT'] = str(second.server_address[1])
            if mode == '--reprobe':
                env['QBT_CHINA_TEST_IPV6'] = '1'
        retry = mode in ('--reprobe', '--replay')
        if retry or mode in ('--user-edit', '--anonymous'):
            env['QBT_CHINA_TEST_REPROBE'] = '1'
        idle = None
        if mode in ('--native-idle', '--gateway-loss'):
            sink.bind(('127.0.0.1', 0))
            sink.listen(2)
            env['QBT_CHINA_TEST_IDLE_PORT'] = str(sink.getsockname()[1])
        if punch:
            sink.bind(('127.0.0.1', 0))
            sink.listen(2)
            idle = (sink, f'127.0.0.2:{stun.server_address[1]} 127.0.0.3:{second.server_address[1]} 127.0.0.1:{sink.getsockname()[1]}')
            del env['QBT_CHINA_TEST_SECOND_STUN_PORT']
            if mode == '--punch-guards':
                forward.blocked = True
                with config.open('a') as settings:
                    settings.write(f'\n[BitTorrent]\nSession\\TcpPunchTargets={idle[1]}\n')
                del env['QBT_CHINA_REUSE_TCP_PORT']
        native = not punch and mode not in (None, '--renewal', '--observe')
        if native:
            verifier.bind(('127.0.0.1', 0))
            verifier.listen(1)
            verifier.settimeout(25)
            env.update(QBT_CHINA_OBSERVE_IPV4='127.0.0.1', QBT_CHINA_TEST_SOURCE_PORT='18080' if dual else str(free_port()),
                       QBT_CHINA_TEST_STUN_PORT=str(stun.server_address[1]),
                       QBT_CHINA_TEST_VERIFY_PORT=str(verifier.getsockname()[1]))
            idle = (sink, int(env['QBT_CHINA_TEST_SOURCE_PORT']))
        args = [str(binary), '--profile=' + temp, '--confirm-legal-notice', '--webui-port=18081',
                '--torrenting-port=18080']
        with subprocess.Popen(args, cwd=temp, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                exercise(root, process, tracker, forward, verifier if native else None, mode, inner, idle, replacement,
                         check_reannounce=dual and (mode == '--reprobe' or punch), igd=igd)
                if punch:
                    expected = 2 if mode in ('--punch', '--punch-switch', '--punch-busy') else 1
                    lookups = 3 if mode in ('--punch-guards', '--punch-switch') else 1
                    require(stun.connection_count == second.connection_count == expected and igd.valid == lookups, 'wrong probe count')
                    for server in (stun, second):
                        require(all(c.peer == ('127.0.0.1', 18080) and c.answered for c in server.state.connections), 'wrong source')
                    print(option, expected, 'rounds without verification tickets OK', flush=True)
                if mode == '--observe':
                    require(stun.connection_count == 0, 'passive observation triggered probes')
                if native:
                    require(stun.connection_count == (2 if retry else 1), 'unexpected native probe count')
                    for probe in stun.state.connections:
                        require(probe.answered and probe.peer == ('127.0.0.1', int(env['QBT_CHINA_TEST_SOURCE_PORT'])),
                                'native STUN did not use the designated source')
                    if dual:
                        expected = 0 if mode in ('--conflict', '--silent') else stun.connection_count
                        if mode == '--gateway-loss':
                            expected += 1
                        require(igd.searches == igd.descriptions == igd.valid == igd.requests == expected,
                                'incorrect discovery or TCP mapping lookup')
                        print(option, igd.valid, 'valid gateway lookups', flush=True)
                        require(second.connection_count == stun.connection_count, 'missing or repeated second probe')
                        for first, other in zip(stun.state.connections, second.state.connections):
                            require(other.peer == first.peer and other.request_type == 1 and not other.error,
                                    'invalid second request or source changed')
                            require(other.answered == (mode != '--silent'), 'wrong second response behaviour')
                            require(other.transaction_id != first.transaction_id, 'transaction reused')
                        require(not select.select([verifier], [], [], 0)[0], 'unexpected pending verification')
                    print(option, stun.connection_count, 'native rounds from', probe.peer, flush=True)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()


if __name__ == '__main__':
    main()
