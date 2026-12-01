#!/usr/bin/env python3
"""VM1-only UE HTTP downloads, N6 capture and deployed identifier invocation.

Uses the existing shared experiment lock. No core workload, route, subscription
or QoS policy is changed. The temporary source is closed after its bounded run.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request
from uuid import uuid4
import zipfile

UPF = 'free5gc-helm-free5gc-upf-upf'
ADDRESS, PORT = '192.168.244.128', 18772
CLIENT = r'''
use strict;
my ($server,$port,$local,$out)=@ARGV;
$SIG{ALRM}=sub { die "HTTP transfer deadline exceeded\n" }; alarm(10);
socket(my $sock,2,1,6) or die "socket: $!";
bind($sock,pack('S n a4 x8',2,0,pack('C4',split(/\./,$local)))) or die "bind: $!";
connect($sock,pack('S n a4 x8',2,$port,pack('C4',split(/\./,$server)))) or die "connect: $!";
my ($family,$localport)=unpack('S n',getsockname($sock));
my $request="GET /sample HTTP/1.1\r\nHost: test-source\r\nConnection: close\r\n\r\n";
my $sent=0;
while($sent<length($request)) { my $n=syswrite($sock,$request,length($request)-$sent,$sent); die "write" unless $n; $sent+=$n; }
my $header='';
while($header!~/\r\n\r\n$/) { my $b; my $n=sysread($sock,$b,1); die "header" unless $n; $header.=$b; die "header bound" if length($header)>16384; }
die "HTTP status" unless $header=~/^HTTP\/1\.[01] 200 /;
my ($length)=$header=~/\r\nContent-Length:\s*(\d+)\r\n/i;
die "length" unless defined($length) && $length<=16777216;
open(my $file,'>',$out) or die "output: $!"; binmode($file);
my $received=0;
while($received<$length) { my $b; my $want=$length-$received; $want=65536 if $want>65536; my $n=sysread($sock,$b,$want); die "incomplete" unless $n; print $file $b or die "output write"; $received+=$n; }
close($file) or die "output close"; close($sock); alarm(0);
print "{\"received_bytes\":$received,\"local_ip\":\"$local\",\"local_port\":$localport,\"remote_ip\":\"$server\",\"remote_port\":$port}";
'''


def _release_module(release, group, name):
    """Load matching function code from current or already-deployed layouts."""
    import importlib
    root = Path(release)
    candidates = [
        (root / 'services/cnf_functions' / group / (name + '.py'), 'services.cnf_functions.' + group),
        (root / 'services/cnf_agent/runtime' / (name + '.py'), 'services.cnf_agent.runtime'),
        (root / 'services/cnf_agent' / (name + '.py'), 'services.cnf_agent'),
    ]
    package = next((package for path, package in candidates if path.is_file()), None)
    if package is None:
        raise RuntimeError('Function module missing from selected release: ' + name)
    return importlib.import_module(package + '.' + name)


def now():
    return datetime.now(timezone.utc).isoformat()


def kube(*args, timeout=30):
    return subprocess.check_output(['kubectl', '--request-timeout=8s', '-n', 'free5gc', *args],
                                   text=True, stderr=subprocess.PIPE, timeout=timeout)


def write(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)


def identity():
    value = json.loads(kube('get', 'pods', '-o', 'json'))
    return {p['metadata']['name']: [p['metadata']['uid'],
        [[c['containerID'], c['restartCount']] for c in p['status'].get('containerStatuses', [])]]
        for p in value['items']}


def main():
    os.environ.setdefault('KUBECONFIG', str(Path.home() / '.kube/config'))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('--video', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    deployment = json.loads(args.deployment.read_text())
    os.sys.path.insert(0, deployment['release'])
    _module = _release_module(deployment['release'], 'common', 'function_instance')
    RecordStore = _module.RecordStore
    store = RecordStore(deployment['state'])
    entry = Path(deployment['release']) / 'scripts/cnf-identify-instance.py'
    instance = [os.sys.executable, str(entry), '--state', deployment['state']]
    lock = Path.home() / '.work/cnf-planner-live.lock'
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if (Path.home() / '.work/cnf-native-qos/window.json').exists():
        raise RuntimeError('Another maintenance window is active')
    initial = identity()
    upf = json.loads(kube('get', 'pod', next(n for n in initial if n.startswith(UPF + '-')), '-o', 'json'))
    node = json.loads(subprocess.check_output(['kubectl', 'get', 'node', upf['spec']['nodeName'], '-o', 'json'], text=True))
    cluster = json.loads(subprocess.check_output(['kubectl', 'get', 'namespace', 'kube-system', '-o', 'json'], text=True))
    source_video = args.video.read_bytes()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_STORED) as stream:
        stream.writestr('payload.bin', bytes(range(256)) * 2048)
    samples = {'video': source_video, 'file_transfer': archive.getvalue(), 'unknown': b'unsupported opaque content\n' * 100}
    selected = ['video']

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = samples[selected[0]]
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((ADDRESS, PORT), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    run_id = uuid4().hex
    planned = {}
    for slot, dep in [('ue1', 'ueransim-ue'), ('ue2', 'cnf-a-ue2')]:
        names = [name for name in initial if name.startswith(dep + '-')]
        if len(names) != 1:
            raise RuntimeError('UE carrier is ambiguous')
        runtime = {'type': 'kubernetes', 'api_version': 'v1', 'kind': 'Pod',
                   'name': names[0], 'uid': initial[names[0]][0], 'namespace': 'free5gc'}
        for index, category in enumerate(['video', 'video', 'file_transfer', 'unknown']):
            planned[slot + '-' + str(index)] = {'service_id': 'test-' + slot + '-' + category + '-' + run_id,
                'user_slot': slot, 'expected_type': category, 'runtime_binding': runtime}
    plan = store.put({'version': 'r3-identify-business-test-plan-v1', 'created_at': now(), 'cases': planned})
    jobs, pending = [], []
    capture_path = args.out / 'n6.pcap'
    started_at = now()
    command = ['kubectl', '-n', 'free5gc', 'exec', upf['metadata']['name'], '--',
               'timeout', '--signal=INT', '25', 'tcpdump', '-U', '-n', '-s', '0', '-i', 'upfdata',
               '-w', '-', 'tcp and host ' + ADDRESS + ' and port ' + str(PORT)]
    capture = None
    try:
        with capture_path.open('xb') as raw, (args.out / 'capture.stderr').open('xb') as err:
            capture = subprocess.Popen(command, stdout=raw, stderr=err)
            deadline = time.monotonic() + 5
            while capture_path.stat().st_size < 24:
                if capture.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('N6 capture did not become ready')
                time.sleep(.05)
            for slot, dep in [('ue1', 'ueransim-ue'), ('ue2', 'cnf-a-ue2')]:
                addresses = json.loads(kube('exec', 'deploy/' + dep, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))
                local = addresses[0]['addr_info'][0]['local']
                for index, category in enumerate(['video', 'video', 'file_transfer', 'unknown']):
                    case_id = slot + '-' + str(index)
                    selected[0] = category
                    target = '/tmp/r3-identify-' + run_id + '-' + case_id
                    pending.append((dep, target))
                    client_started = now()
                    result = json.loads(kube('exec', 'deploy/' + dep, '--', 'perl', '-e', CLIENT,
                                            ADDRESS, str(PORT), local, target, timeout=15))
                    received_hash = kube('exec', 'deploy/' + dep, '--', 'sha256sum', target).split()[0]
                    expected_hash = hashlib.sha256(samples[category]).hexdigest()
                    if result['received_bytes'] != len(samples[category]) or received_hash != expected_hash:
                        raise RuntimeError('UE payload did not match the actual source bytes')
                    jobs.append({'user_slot': slot, 'deployment': dep, 'expected_type': category,
                        'test_case_id': case_id, 'service_id': planned[case_id]['service_id'],
                        'runtime_binding': planned[case_id]['runtime_binding'],
                        'started_at': client_started, 'ended_at': now(), 'sha256': received_hash, **result})
            code = capture.wait(timeout=30)
            if code not in (0, 124):
                raise RuntimeError('Packet capture failed')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        if capture is not None and capture.poll() is None:
            # The remote timeout is bounded even if the kubectl channel closes.
            capture.wait(timeout=30)
        for dep, target in pending:
            # Exact UUID-owned client artifacts only; no recursive cleanup.
            kube('exec', 'deploy/' + dep, '--', 'rm', '-f', target)
        os.close(fd)
    ended_at = now()
    final = identity()
    if initial != final:
        raise RuntimeError('Core workload identity/restart state changed during identification test')
    write(args.out / 'traffic.json', {'run_id': run_id, 'jobs': jobs, 'initial_identity': initial, 'final_identity': final})
    write(args.out / 'point.json', {'version': 'r3-capture-point-v1', 'cluster_ref': cluster['metadata']['uid'],
        'node_binding': {'name': node['metadata']['name'], 'uid': node['metadata']['uid']},
        'path_stage': 'upf_n6_upfdata_observation', 'interface': 'upfdata',
        'runtime_bindings': [{'type': 'kubernetes', 'api_version': 'v1', 'kind': 'Pod',
            'name': upf['metadata']['name'], 'uid': upf['metadata']['uid'], 'namespace': 'free5gc'}]})
    write(args.out / 'collection.json', {'version': 'r3-pcap-collection-evidence-v1',
        'started_at': started_at, 'ended_at': ended_at, 'command': command, 'returncode': capture.returncode,
        'bytes': capture_path.stat().st_size, 'sha256': hashlib.sha256(capture_path.read_bytes()).hexdigest()})
    imported = json.loads(subprocess.check_output(instance + ['import-capture', '--pcap', str(capture_path),
        '--point', str(args.out / 'point.json'), '--collection-evidence', str(args.out / 'collection.json')], text=True))
    subprocess.run(instance + ['request', '--task-id', 'identify-' + run_id, '--traffic-ref', imported['ref'],
                              '--output', str(args.out / 'request.json')], check=True)
    request = (args.out / 'request.json').read_bytes()
    http = urllib.request.Request('http://127.0.0.1:' + str(deployment['port']) + '/invoke',
        data=request, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(http, timeout=30) as response:
        receipt = json.load(response)
    write(args.out / 'result.json', receipt)
    if receipt['status'] != 'completed':
        raise RuntimeError('Identifier invocation failed: ' + str(receipt['error']))
    flows = receipt['result']['flow_records']
    comparisons = []
    proof_refs = []
    for job in jobs:
        matching = [flow for flow in flows.values() if flow['transport_tuple']['src_ip'] == job['local_ip']
                    and flow['transport_tuple']['src_port'] == job['local_port']
                    and flow['transport_tuple']['dst_ip'] == job['remote_ip']
                    and flow['transport_tuple']['dst_port'] == job['remote_port']]
        actual = matching[0]['classifications'][0]['detected_type'] if len(matching) == 1 else None
        comparisons.append({'user_slot': job['user_slot'], 'expected_type': job['expected_type'],
                            'actual_type': actual, 'flow_ids': [flow['flow_id'] for flow in matching],
                            'passed': actual == job['expected_type']})
        if len(matching) == 1:
            client = store.put({'version': 'r3-ue-http-transfer-v1', 'service_id': job['service_id'],
                'test_case_id': job['test_case_id'], 'plan_ref': plan['ref'],
                'transport_tuple': matching[0]['transport_tuple'], 'received_bytes': job['received_bytes'],
                'received_sha256': job['sha256'], 'started_at': job['started_at'], 'ended_at': job['ended_at'],
                'runtime_binding': job['runtime_binding']})
            proof = store.put({'version': 'r3-flow-association-v1', 'flow_id': matching[0]['flow_id'],
                'point_ref': imported['point_ref'], 'capture_blob_ref': imported['blob_ref'],
                'service_id': job['service_id'], 'session_refs': None, 'client_ref': client['ref'], 'plan_ref': plan['ref']})
            proof_refs.append(proof['ref'])
    associated_sample = store.put({**{k: v for k, v in imported.items() if k != 'ref'},
                                  'evidence_refs': imported['evidence_refs'] + proof_refs})
    association_results = []
    for service_id in sorted({job['service_id'] for job in jobs}):
        wanted = [proof['flow_id'] for ref in proof_refs if (proof := store.get(ref))['service_id'] == service_id]
        bound = store.put({**{k: v for k, v in json.loads(request).items() if k != 'ref'},
            'task_id': 'business-' + service_id, 'service_id': service_id,
            'scope': {'mode': 'known_flows', 'flow_ids': wanted}, 'traffic_refs': [associated_sample['ref']]})
        body = json.dumps(bound).encode()
        url = 'http://127.0.0.1:' + str(deployment['port']) + '/invoke'
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}), timeout=30) as response:
            value = json.load(response)
        write(args.out / (bound['task_id'] + '.json'), value)
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}), timeout=30) as response:
            replayed = json.load(response)
        matched = value['status'] == 'completed' and not value['result']['unresolved_flows'] and not value['result']['unresolved_samples']
        matched = matched and set(value['result']['flow_records']) == set(wanted) and all(
            flow['service_ids'] == [service_id] for flow in value['result']['flow_records'].values())
        association_results.append({'service_id': service_id, 'flows': len(wanted), 'passed': matched,
                                    'replay_identical': replayed == value, 'result_ref': value['ref']})
    report = {'version': 'r3-identify-instance-verification-v1', 'comparisons': comparisons,
        'passed': len(comparisons) == 8 and all(v['passed'] for v in comparisons) and all(v['passed'] and v['replay_identical'] for v in association_results),
        'scope': 'Two simulated UEs, eight HTTP downloads, same server/path/MIME, N6 packet evidence',
        'business_binding_verified': all(v['passed'] for v in association_results),
        'session_continuity_verified': False, 'associations': association_results,
        'core_identity_unchanged': initial == final,
        'temporary_source_closed': True, 'client_artifacts_removed': True,
        'sample_ref': imported['ref'], 'result_ref': receipt['ref']}
    write(args.out / 'summary.json', report)
    print(json.dumps(report))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
