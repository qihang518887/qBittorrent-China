"""Run from qbt-punch: py -B -m tests.openwrt.outer.run. Dedicated Docker lab only."""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
from contextlib import ExitStack

from tests.support.fake_qbt import FakeQBittorrent
from qbt_punch.lease import LeaseMaintainer
from qbt_punch.manager import EntryVerification, PunchManager
from qbt_punch.stun import (ProbeResult, build_binding_request, evaluate_consistency,
                            parse_binding_response)
from qbt_punch.webapi import QBittorrentWebClient

HERE = Path(__file__).resolve().parent
INNER, CLIENT = 'qbtowrt-router', 'qbtowrt-client1'
OUTER, PEER = 'qbtouter-nat', 'qbtouter-peer'
STUN, TRACKER = 'qbtouter-stun', 'qbtouter-tracker'
ROUTE = ('10.210.0.0/24', 'via', '10.200.0.4')
BIN = '/tmp/qbt-double'
LOG = []
ENV = dict(os.environ, DOCKER_CONTEXT='desktop-linux', GOPROXY='off', GOTOOLCHAIN='local',
           GOOS='linux', GOARCH='amd64', CGO_ENABLED='0')


def record(label, value):
    LOG.append([label, value])
    print(label, value, flush=True)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def command(*args, data=None, timeout=45):
    # Binary stdin keeps Windows from sending CRLF to the Linux nft parser.
    p = subprocess.run(args, input=data.encode() if data is not None else None,
                       capture_output=True, timeout=timeout, env=ENV, cwd=HERE)
    if p.returncode:
        raise RuntimeError(f'{args}: {p.stderr} {p.stdout}')
    return p.stdout.decode('utf-8', 'replace').strip()


def docker(*args, **kw):
    return command('docker', *args, **kw)


def run(node, *args, **kw):
    return docker('exec', '-i', node, *args, **kw)


def soap(action):
    cmd = (". ../lab-common.ps1; $r=Invoke-UpnpSoap -Action " + action +
           " -ExternalPort 18080 -InternalPort 50000 -Description qbt-outer; $r | ConvertTo-Json -Compress")
    return json.loads(command('pwsh', '-NoProfile', '-Command', cmd))


def remove_mapping():
    r = soap('GetSpecificPortMappingEntry')
    require('qbt-outer' in r['Raw'] and '<NewInternalPort>50000</NewInternalPort>' in r['Raw']
            and '<NewInternalClient>10.100.0.2</NewInternalClient>' in r['Raw'], 'mapping ownership changed')
    require(soap('DeletePortMapping')['Ok'], 'mapping cleanup failed')
    require(soap('GetSpecificPortMappingEntry')['ErrorCode'] == '714', 'mapping still exists')


def configure(port, restricted=False):
    rules = (HERE / 'nat.nft').read_text(encoding='utf-8')
    policy = 'return' if restricted else 'dnat to 10.200.0.1:18080'
    rules = rules.replace('PUBLIC_PORT', str(port)).replace('SECOND_PORT', str(port + int(restricted)))
    rules = rules.replace('PEER_POLICY', policy)
    if 'table ip outerlab' in run(OUTER, 'nft', 'list', 'tables'):
        rules = 'delete table ip outerlab\n' + rules
    run(OUTER, 'nft', '-f', '-', data=rules)
    record('model', {'P': port, 'restricted': restricted})


def probe(servers, **options):
    require(servers == [('10.210.0.2', 3478)] and options['source_port'] == 18080
            and options['bind_ip'] == '10.100.0.2' and options['require_remote_close'], 'wrong probe path')
    tx = secrets.token_bytes(12)
    response = run(CLIENT, BIN, 'probe', build_binding_request(tx).hex())
    ip, port = parse_binding_response(bytes.fromhex(response), tx)
    record('STUN', f'{ip}:{port}')
    return evaluate_consistency([ProbeResult('10.210.0.2', 3478, True, ip, port,
                                             '10.100.0.2', 18080)], min_success=1)


def announce(port, event='started'):
    actual = run(CLIENT, BIN, 'announce', str(port), event)
    record('tracker ' + event, actual)
    require(actual == ('empty' if event == 'stopped' else f'10.210.0.1:{port}'), 'tracker mismatch')


def peer(port, success):
    # The peer gets neither the expected result nor the endpoint as an argument.
    result = run(PEER, BIN, 'peer')
    record('independent peer', result)
    expected = f'10.210.0.1:{port}'
    if success:
        require(result == 'handshake ' + expected, 'no verified handshake')
    else:
        require(result.startswith('unreachable ' + expected + ' '), 'unexpected access or empty tracker')


def verify(result, generation):
    port = result.candidate.port
    announce(port)
    reply = run(PEER, BIN, 'peer')
    record('verification', reply)
    if reply != f'handshake {result.candidate.ip}:{port}':
        require(reply.startswith(f'unreachable {result.candidate.ip}:{port} '), 'unexpected response')
        return None
    return EntryVerification(result.candidate.ip, port, True, True, 'isolated BT stand-in only',
                             generation=generation)


def check_applied(loop, port):
    outcome = loop.step()
    require(outcome.action == 'applied', outcome.detail)
    prefs = loop.manager.client.get_preferences()
    require((prefs['announce_ip'],prefs['announce_port'],prefs['listen_port']) == ('10.210.0.1',port,50000), 'override mismatch')
    announce(prefs['announce_port'])
    peer(port, True)


def check_withdrawn(loop, port):
    outcome = loop.step()
    require(outcome.action == 'restored' and outcome.restore_report.verified, outcome.detail)
    prefs = loop.manager.client.get_preferences()
    require((prefs['announce_ip'],prefs['announce_port'],prefs['listen_port']) == ('',0,50000), 'baseline changed')
    announce(port, 'stopped')
    require(run(PEER, BIN, 'peer') == 'empty', 'tracker still lists entry')
    record('restored', port)


def active_window(loop, port):
    # The fixture has exactly one published IPv4 TCP listener. Count only
    # bilateral traffic from this independent peer, not Tracker or STUN bytes.
    docker('exec', '-d', PEER, 'sh', '-ec', f'exec {BIN} active >/tmp/active.log 2>&1')
    start = time.monotonic()
    for tick in (10, 20):
        time.sleep(max(0, start + tick - time.monotonic()))
        outcome = loop.step()
        require(outcome.code == 'peer_active', outcome.detail)
        record('skipped additional keepalive', tick)
    # A successful new handshake after the original 16 s lease is stronger
    # evidence than the old conntrack flow continuing to exchange messages.
    peer(port, True)
    time.sleep(max(0, start + 26 - time.monotonic()))
    require('frame 5' in run(PEER, 'cat', '/tmp/active.log'), 'peer traffic interrupted')
    require('keep ' not in run(TRACKER,'cat','/tmp/qbt-double.log'), 'unexpected idle traffic')


def exercise(manager, fake):
    previous = 0
    samples = []
    failed_entries = set()

    def active(lease):
        nonlocal previous
        log = run(CLIENT, 'cat', '/tmp/qbt-double.log')
        count = sum(line.startswith('active 10.210.0.4:') and line.endswith(f' {lease.bind_ip}:{lease.listen_port}')
                    for line in log.splitlines())
        delta = count - previous
        previous = count
        return delta > 0

    def healthy(lease):
        # Model instrumentation, unavailable on a real carrier network.
        if lease.public_port in failed_entries:
            return False
        live = run(OUTER,'sh','-c', f'nft get element ip outerlab live "{{ {lease.public_port} }}" || echo missing')
        dnat = run(INNER,'nft','list','chain','inet','miniupnpd','upnp_prerouting')
        return ('missing' not in live and f'{lease.public_port} expires' in live and
                f'dport {lease.source_port} dnat ip to {lease.bind_ip}:{lease.listen_port}' in dnat)

    def heartbeat(lease):
        sent = time.monotonic()
        result = run(CLIENT, BIN, 'keep', '1').split()[-1]
        samples.append((sent,result))
        return result == f'{lease.public_ip}:{lease.public_port}'

    loop = LeaseMaintainer(manager, ('10.210.0.2',3478), bind_ip='10.100.0.2', source_port=18080,
                           listen_port=50000, verifier=verify, healthy=healthy,
                           peer_active=active, heartbeat=heartbeat)
    configure(45678)
    check_applied(loop, 45678)
    active_window(loop, 45678)
    require(loop.step().code == 'peer_active', 'last active frame missed')
    start = time.monotonic()
    for tick in (10,20,30,40):
        time.sleep(max(0,start + tick - time.monotonic()))
        outcome = loop.step()
        require(outcome.code == 'kept_alive', outcome.detail)
    record('keepalive', [(round(t-samples[0][0],3),end) for t,end in samples])
    require(len(samples)==4 and all(abs(t-samples[0][0]-i*10)<1 and endpoint=='10.210.0.1:45678'
            for i,(t,endpoint) in enumerate(samples)), 'keepalive changed endpoint or timing')
    peer(45678, True)
    require(run(STUN,'cat','/tmp/qbt-double.log').count('STUN ') == 1, 'repeated STUN')
    record('live',run(OUTER,'nft','list','set','ip','outerlab','live'))
    time.sleep(18)  # deliberately exceed the 16 s model lease, no maintenance packets
    peer(45678, False)
    failed_entries.add(45678)
    check_withdrawn(loop,45678)
    configure(46123)
    check_applied(loop,46123)
    configure(47123, restricted=True)
    peer(46123, False)
    check_withdrawn(loop,46123)
    count = len(fake.preference_writes)
    last = loop.step()
    require(last.code == 'unverified_entry' and last.consistency.candidate.port == 47123, 'restricted STUN failed')
    beats = run(CLIENT,BIN,'keep','1')
    record('restricted destination', beats)
    require(beats.endswith('10.210.0.1:47124'), 'model did not change port')
    peer(47123,False)
    require(not manager.has_active_override() and len(fake.preference_writes)==count, 'restricted write')
    announce(47123,'stopped')
    record('listener',run(CLIENT,'cat','/tmp/qbt-double.log'))
    record('STUN server',run(STUN,'cat','/tmp/qbt-double.log'))
    record('tracker log',run(TRACKER,'cat','/tmp/qbt-double.log'))
    record('webapi writes',fake.preference_writes)


def main():
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        binary = tmp / 'node'
        go = Path(ENV['GOROOT'])/'bin/go.exe' if ENV.get('GOROOT') else shutil.which('go')
        require(go is not None, 'Set GOROOT or add Go to PATH')
        command(go,'build','-trimpath','-o',binary,'node.go',timeout=120)
        require('npipe:////./pipe/dockerDesktopLinuxEngine' in docker('context','inspect','desktop-linux','--format','{{.Endpoints.docker.Host}}'), 'not local')
        for node in (CLIENT,INNER):
            meta = json.loads(docker('inspect',node))[0]
            require(meta['Config']['Labels']['com.docker.compose.project']=='qbt-owrt-lab' and meta['State']['Running'], 'wrong lab')
        require('default' not in run(INNER,'ip','route'), 'unexpected inner default route')
        run(CLIENT,'sh','-c','! pidof qbt-double')
        require(soap('GetSpecificPortMappingEntry')['ErrorCode']=='714','WAN 18080 occupied')
        require(not docker('compose','ps','-aq'),'outer lab already exists; inspect before reusing')
        stack.callback(docker,'compose','down','-t','1')
        docker('compose','up','-d','--pull','never','--no-build')
        for node in (OUTER,STUN,TRACKER,PEER):
            require('default' not in run(node,'ip','route'), 'unexpected outer default route')
        run(INNER,'ip','route','add',*ROUTE)
        stack.callback(run,INNER,'ip','route','del',*ROUTE)
        require(soap('AddPortMapping')['Ok'],'UPnP failed')
        stack.callback(remove_mapping)
        for node,role in [(STUN,'stund'),(TRACKER,'tracker'),(CLIENT,'listener'),(PEER,None)]:
            docker('cp',str(binary),node+':'+BIN)
            run(node,'chmod','755',BIN)
            if role:
                docker('exec','-d',node,'sh','-ec',f'echo $$ >/tmp/qbt-double.pid; exec {BIN} {role} >/tmp/qbt-double.log 2>&1')
                if node==CLIENT:
                    stack.callback(run,CLIENT,'sh','-ec',
                                   'p=$(cat /tmp/qbt-double.pid); test "$(readlink /proc/$p/exe)" = /tmp/qbt-double; kill "$p"')
        fake = FakeQBittorrent(tmp/'prefs.json',prefs={'listen_port':50000})
        stack.callback(fake.close)
        manager = PunchManager(QBittorrentWebClient(fake.base_url),state_path=str(tmp/'state.json'),probe_fn=probe)
        stack.callback(manager.close)
        exercise(manager,fake)
    record('cleanup','complete')
    (HERE/'evidence.json').write_text(json.dumps(LOG,indent=2)+'\n',encoding='utf-8')


if __name__=='__main__':
    main()
