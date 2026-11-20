#!/usr/bin/env python3
"""Bounded VM1-only downlink experiment: baseline, native GBR, role swap, withdrawal.

Requires the already installed experimental UPF, a held maintenance window and
its 10000 kbps native scheduler. Does not install queues or change subscriptions.
"""
import argparse
import concurrent.futures
import json
import os
import re
from pathlib import Path
import subprocess
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

UES = [('ue1', 'ueransim-ue', 'imsi-208930000000001', 31601),
       ('ue2', 'cnf-a-ue2', 'imsi-208930000000002', 31602)]


def kube(*args):
    env = dict(os.environ, KUBECONFIG=str(Path.home() / '.kube/config'))
    return subprocess.check_output(['kubectl', '-n', 'free5gc', *args],
                                   stderr=subprocess.PIPE, env=env, timeout=40, text=True)


def write(path, value):
    with path.open('x', encoding='utf-8') as f:
        json.dump(value, f, indent=2, allow_nan=False)


def api(url, method, value):
    request = urllib.request.Request(url, data=json.dumps(value).encode(), method=method,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read()
            return {'status': response.status, 'location': response.headers.get('Location'),
                    'body': json.loads(data) if data else None}
    except urllib.error.HTTPError as error:
        return {'status': error.code, 'body': error.read().decode()}


def media(gbr):
    return {'0': {'medCompN': 0, 'medType': 'VIDEO', 'fStatus': 'ENABLED',
                  'marBwDl': '8000 Kbps', 'marBwUl': '8000 Kbps',
                  'mirBwDl': str(gbr) + ' Kbps',
                  'medSubComps': {'0': {'fNum': 0, 'fDescs': [
                      'permit out ip from 192.168.244.128 to assigned'],
                      'fStatus': 'ENABLED', 'flowUsage': 'NO_INFO'}}}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--marker', default='899212ebdbc04320af2141c512a8aef8')
    parser.add_argument('--image', default='docker.io/local/oai-upf@sha256:1d1ff235c2765c5cc7fb83e050f4ad97deeec003dc6c81505367a9258637dd53')
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    window = json.loads((Path.home() / '.work/cnf-native-qos/window.json').read_text())
    assert window['marker'] == args.marker
    deployment = json.loads(kube('get', 'deploy', 'free5gc-helm-free5gc-upf-upf', '-o', 'json'))
    container = deployment['spec']['template']['spec']['containers'][0]
    assert container['image'] == args.image
    assert {'name': 'OAI_QOS_TEST_CAPACITY_KBPS', 'value': '10000'} in container['env']
    service = json.loads(kube('get', 'svc', 'free5gc-helm-free5gc-pcf-service', '-o', 'json'))
    base = 'http://' + service['spec']['clusterIP'] + ':8080'
    endpoint = base + '/npcf-policyauthorization/v1/app-sessions'
    initial_pods = json.loads(kube('get', 'pods', '-o', 'json'))
    sessions = {}
    for ue, dep, supi, port in UES:
        addr = json.loads(kube('exec', 'deploy/' + dep, '--', 'ip', '-j', '-4',
                              'addr', 'show', 'uesimtun0'))[0]['addr_info'][0]['local']
        sessions[ue] = {'ip': addr, 'supi': supi, 'deployment': dep, 'port': port}
    write(args.out / 'initial.json', {'at': time.time(), 'sessions': sessions,
                                     'pods': initial_pods, 'upf': deployment,
                                     'scope': 'Two TCP downlink flows; native shared 10 Mbps link model; no radio SLA'})
    active = {}
    phases = []
    capfile = (args.out / 'pfcp.pcap').open('wb')
    caperr = (args.out / 'pcap.stderr').open('wb')
    env = dict(os.environ, KUBECONFIG=str(Path.home() / '.kube/config'))
    capture = subprocess.Popen(['kubectl', '-n', 'free5gc', 'exec',
        'deploy/free5gc-helm-free5gc-upf-upf', '--', 'timeout', '420', 'tcpdump',
        '-U', '-n', '-i', 'eth0', '-w', '-', 'udp port 8805'], stdout=capfile, stderr=caperr, env=env)

    def measure(ue):
        info = sessions[ue]
        started = time.time()
        raw = kube('exec', 'deploy/' + info['deployment'], '--', 'iperf3', '-c',
                   '192.168.244.128', '-p', str(info['port']), '-B', info['ip'],
                   '-R', '-t', '15', '-b', '20M', '-J', '--connect-timeout', '3000')
        value = json.loads(raw)
        if value.get('error') or not value.get('end', {}).get('sum_received', {}).get('bytes'):
            raise RuntimeError('Incomplete business result for ' + ue)
        assert value['start']['test_start']['omit'] == 0, 'Omit-time summaries are not accepted'
        received = value['end']['sum_received']
        assert 14 <= received['seconds'] <= 20, 'Unexpected receiver measurement window'
        expected = received['bytes'] * 8 / received['seconds']
        assert abs(expected - received['bits_per_second']) < 1, 'Receiver byte/time mismatch'
        return {'ue': ue, 'startedAt': started, 'finishedAt': time.time(), 'iperf': value}

    def phase(name):
        folder = args.out / name
        folder.mkdir()
        rounds = []
        for index in range(3):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(measure, ['ue1', 'ue2']))
            write(folder / ('business-' + str(index) + '.json'), results)
            # iproute2 6.1's HTB class printer may ignore -j and return plain text.
            counters = kube('exec', 'deploy/free5gc-helm-free5gc-upf-upf',
                            '--', 'tc', '-s', 'class', 'show', 'dev', 'eth0')
            record = {'index': index, 'flows': results, 'nativeClasses': counters}
            write(folder / ('round-' + str(index) + '.json'), record)
            rounds.append({r['ue']: r['iperf']['end']['sum_received']['bits_per_second'] / 1e6
                           for r in results})
        result = {'phase': name, 'receivedMbps': rounds}
        phases.append(result)
        print(json.dumps(result), flush=True)

    def change(values, create):
        results = []
        if not create:
            # The deployed PCF's media-component PATCH leaves the earlier PCC
            # rule in the SMF. Use its working delete/create API pair instead.
            # This is a controlled policy replacement between traffic windows.
            withdraw()
            create = True
        for ue, _, _, _ in UES:
            if create:
                request = {'ascReqData': {'supi': sessions[ue]['supi'],
                    'ueIpv4': sessions[ue]['ip'], 'dnn': 'internet',
                    'sliceInfo': {'sst': 1, 'sd': '010203'}, 'suppFeat': '0',
                    'notifUri': 'http://192.168.244.128:18999/r3-qos/' + ue,
                    'medComponents': media(values[ue])}}
                response = api(endpoint, 'POST', request)
                if response['status'] == 201:
                    active[ue] = base + urllib.parse.urlsplit(response['location']).path
            else:
                request = {'medComponents': media(values[ue])}
                response = api(active[ue], 'PATCH', request)
            results.append({'ue': ue, 'request': request, 'response': response})
            write(args.out / ('policy-' + str(values['ue1']) + '-' + ue + '.json'), results[-1])
            assert response['status'] in [200, 201], response
        # The PCF HTTP reply is not proof of SMF/PFCP application; save raw wire,
        # native classes and business in addition to this response.
        time.sleep(2)

    def withdraw():
        results = []
        for ue, url in list(active.items()):
            response = api(url + '/delete', 'POST', {})
            results.append({'ue': ue, 'response': response})
            if response['status'] == 204:
                del active[ue]
        write(args.out / ('withdraw-' + str(time.time_ns()) + '.json'), results)
        assert not active, 'An application policy still needs cleanup'
        deadline = time.monotonic() + 12
        while True:
            classes = kube('exec', 'deploy/free5gc-helm-free5gc-upf-upf', '--',
                           'tc', '-s', 'class', 'show', 'dev', 'eth0')
            rows = re.findall(r'^class htb (\S+).*? rate (\S+)', classes, re.M)
            if len(rows) == 5 and all(rate == '1Kbit' for handle, rate in rows if handle != '1:fffe'):
                break
            if time.monotonic() > deadline:
                raise RuntimeError('Native GBR classes remain after application policy withdrawal')
            time.sleep(1)

    result = {'ok': False}
    try:
        phase('baseline')
        change({'ue1': 6000, 'ue2': 2000}, True)
        phase('gbr-6-2')
        change({'ue1': 2000, 'ue2': 6000}, False)
        phase('gbr-2-6')
        withdraw()
        time.sleep(2)
        phase('withdrawn')
        final_pods = json.loads(kube('get', 'pods', '-o', 'json'))
        def identities(pods):
            return {p['metadata']['name']: (p['metadata']['uid'], [
                (c['containerID'], c['restartCount']) for c in p['status'].get('containerStatuses', [])])
                for p in pods['items']}
        stable = identities(initial_pods) == identities(final_pods)
        by_name = {p['phase']: p['receivedMbps'] for p in phases}
        gbr_met = all(r[ue] >= target for name, targets in [
            ('gbr-6-2', {'ue1': 6, 'ue2': 2}), ('gbr-2-6', {'ue1': 2, 'ue2': 6})]
            for r in by_name[name] for ue, target in targets.items())
        reversed_roles = all(r['ue1'] > r['ue2'] for r in by_name['gbr-6-2']) and all(
            r['ue2'] > r['ue1'] for r in by_name['gbr-2-6'])
        recovered = all(abs(sum(r[ue] for r in by_name['withdrawn']) /
            sum(r[ue] for r in by_name['baseline']) - 1) < 0.25 for ue in ['ue1', 'ue2'])
        checks = {'podContainersStable': stable, 'applicationReceivedAtLeastRequestedGbr': gbr_met,
                  'priorityRolesReversed': reversed_roles, 'withdrawalReturnedToBaseline': recovered}
        result = {'ok': all(checks.values()), 'executionComplete': True, 'checks': checks,
                  'phases': phases, 'podContainersStable': stable,
                  'sessions': sessions, 'finishedAt': time.time(),
                  'policyReplacement': 'delete_then_create_between_traffic_windows',
                  'inPlaceMediaComponentPatchVerified': False,
                  'formalQosGates': 'not_evaluated_thresholds_not_supplied'}
    except Exception as error:
        result = {'ok': False, 'phases': phases, 'error': str(error), 'traceback': traceback.format_exc()}
    finally:
        if active:
            try:
                withdraw()
            except Exception as error:
                result['cleanupError'] = str(error)
        capture.terminate()
        try:
            capture.wait(timeout=8)
        except subprocess.TimeoutExpired:
            capture.kill(); capture.wait(timeout=8)
        capfile.close(); caperr.close()
        result['remainingApplicationPolicies'] = active
        write(args.out / 'result.json', result)
    print(json.dumps(result), flush=True)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
