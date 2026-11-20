#!/usr/bin/env python3
"""VM1 synthetic RTT experiment; no radio/one-way/SLA claim or queue mutation.

Requires a guarded OAI window. Uses a temporary VM1 TCP echo service, a static
UE measurement client and ping. All raw observations are retained, including failures.
"""
import argparse
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import re
import socketserver
import subprocess
import threading
import time
import traceback
import urllib.parse

spec = importlib.util.spec_from_file_location('bandwidth', Path(__file__).with_name('measure-oai-native-qos.py'))
bw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bw)
HOST, PORT = '192.168.244.128', 18998
IMAGE = 'docker.io/local/oai-upf@sha256:1d1ff235c2765c5cc7fb83e050f4ad97deeec003dc6c81505367a9258637dd53'



def identity(pods):
    return {p['metadata']['name']: [p['metadata']['uid'], [
        [c['containerID'], c['restartCount']] for c in p['status'].get('containerStatuses', [])]]
        for p in pods['items']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--marker', required=True)
    parser.add_argument('--image', default=IMAGE)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=False, parents=True)
    guard = Path.home()/'.work/cnf-native-qos/window.json'
    assert json.loads(guard.read_text())['marker'] == args.marker
    deployment = json.loads(bw.kube('get', 'deploy', 'free5gc-helm-free5gc-upf-upf', '-o', 'json'))
    c = deployment['spec']['template']['spec']['containers'][0]
    assert c['image'] == args.image and {'name': 'OAI_QOS_TEST_CAPACITY_KBPS', 'value': '10000'} in c['env']
    service = json.loads(bw.kube('get', 'svc', 'free5gc-helm-free5gc-pcf-service', '-o', 'json'))
    base = 'http://'+service['spec']['clusterIP']+':8080'
    endpoint = base+'/npcf-policyauthorization/v1/app-sessions'
    initial_pods = json.loads(bw.kube('get', 'pods', '-o', 'json'))
    sessions = {}
    for ue, dep, supi, port in bw.UES:
        ip = json.loads(bw.kube('exec', 'deploy/'+dep, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))[0]['addr_info'][0]['local']
        sessions[ue] = {'ip': ip, 'deployment': dep, 'supi': supi, 'port': port}
    bw.write(args.out/'initial.json', {'at': time.time(), 'sessions': sessions,
        'podIdentity': identity(initial_pods), 'image': args.image,
        'nativeFlowFqCodel': {'name': 'OAI_QOS_FLOW_FQ_CODEL', 'value': '1'} in c['env'],
        'contract': {'route': 'simulated UE/gNB -> UPF -> VM1 host synthetic TCP echo (bypasses Envoy)',
        'icmp': {'payloadBytes': 56, 'count': 150, 'intervalSeconds': 0.1, 'replyWaitSeconds': 1,
                 'commandDeadlineUsed': False},
        'tcp': {'requestBytes': 64, 'responseBytes': 64, 'durationSeconds': 15,
                'maxRateHz': 20, 'deadlineMs': 1000, 'newConnectionPerRequest': True},
        'bulk': {'direction': 'TCP downlink', 'offeredMbpsPerUe': 20, 'seconds': 20},
        'roundsPerPhase': 3, 'capacityMbps': 10, 'formalLatencyThresholdMs': None,
        'quantile': 'nearest-rank', 'radioOrOneWay': False, 'tcpTimeoutIsPacketLoss': False}})
    echo_rows = []
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            data = b''
            try:
                while len(data)<64:
                    part = self.request.recv(64-len(data))
                    if not part: break
                    data += part
                self.request.sendall(data)
                echo_rows.append({'at': time.time(), 'peer': self.client_address[0], 'payload': data.decode('ascii'), 'bytes': len(data)})
            except OSError as error:
                echo_rows.append({'at': time.time(), 'error': str(error)})
    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
    server = Server((HOST, PORT), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    active = {}
    client_path = '/tmp/r3-latency-'+args.marker
    binary = Path(__file__).with_name('qos-latency-client').read_bytes()
    for info in sessions.values():
        p = subprocess.run(['kubectl','-n','free5gc','exec','-i','deploy/'+info['deployment'],'--',
            'sh','-c','umask 077; set -C; cat > '+client_path+' && chmod 700 '+client_path],input=binary,capture_output=True,timeout=15)
        assert p.returncode == 0, p.stderr.decode()
    # Durable policy cleanup journal, written before any later operation can fail.
    def journal():
        target = args.out/'active-policies.json'
        temp = target.with_suffix('.tmp'); temp.write_text(json.dumps(active)); temp.replace(target)
    journal()
    def classes():
        return bw.kube('exec', 'deploy/free5gc-helm-free5gc-upf-upf', '--', 'tc', '-s', 'class', 'show', 'dev', 'eth0')
    def withdraw():
        responses = []
        for ue, url in list(active.items()):
            response = bw.api(url+'/delete', 'POST', {})
            responses.append({'ue': ue, 'response': response})
            if response['status'] == 204: del active[ue]; journal()
        bw.write(args.out/('withdraw-'+str(time.time_ns())+'.json'), responses)
        assert not active, 'Policy cleanup incomplete'
        deadline = time.monotonic()+15
        while True:
            rows = re.findall(r'^class htb (?!1:fffe)(\S+).*? rate (\S+)', classes(), re.M)
            if len(rows)==4 and all(rate=='1Kbit' for _,rate in rows): break
            if time.monotonic()>deadline: raise RuntimeError('Old native GBR classes remain')
            time.sleep(1)
    def change(values):
        if active: withdraw()
        for ue, info in sessions.items():
            request = {'ascReqData': {'supi': info['supi'], 'ueIpv4': info['ip'], 'dnn': 'internet',
                'sliceInfo': {'sst': 1, 'sd': '010203'}, 'suppFeat': '0',
                'notifUri': 'http://'+HOST+':18999/r3-qos/'+ue, 'medComponents': bw.media(values[ue])}}
            response = bw.api(endpoint, 'POST', request)
            if response['status']==201:
                path = urllib.parse.urlsplit(response['location']).path
                assert path.startswith('/npcf-policyauthorization/v1/app-sessions/')
                active[ue] = base+path; journal()
            bw.write(args.out/('policy-'+str(values['ue1'])+'-'+ue+'.json'), {'ue':ue,'request':request,'response':response})
            assert response['status']==201, response
        time.sleep(2)
    def bulk(ue):
        info=sessions[ue]; start=time.time()
        value=json.loads(bw.kube('exec','deploy/'+info['deployment'],'--','iperf3','-c',HOST,
            '-p',str(info['port']),'-B',info['ip'],'-R','-t','20','-b','20M','-J','--connect-timeout','3000'))
        assert not value.get('error') and value['end']['sum_received']['bytes']>0, value.get('error')
        return {'ue':ue,'startedAt':start,'finishedAt':time.time(),'iperf':value}
    def tcp(ue):
        info=sessions[ue]; start=time.time()
        result=json.loads(bw.kube('exec','deploy/'+info['deployment'],'--',client_path,
            info['ip'],HOST,str(PORT),'15'))
        return {'ue':ue,'startedAt':start,'finishedAt':time.time(),'client':result}
    def ping(ue):
        info=sessions[ue]; start=time.time()
        # Exit 1 means measured packet loss, not an invalid experiment.
        p=subprocess.run(['kubectl','-n','free5gc','exec','deploy/'+info['deployment'],'--',
            'ping','-n','-D','-O','-I',info['ip'],'-c','150','-i','0.1','-s','56','-W','1',HOST],
            capture_output=True,text=True,timeout=25)
        assert p.returncode in (0,1), p.stderr
        return {'ue':ue,'startedAt':start,'finishedAt':time.time(),'exitCode':p.returncode,'stdout':p.stdout,'stderr':p.stderr}
    def phase(name, congested):
        folder=args.out/name; folder.mkdir()
        for index in range(3):
            before=classes()
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                loads=[pool.submit(bulk,u) for u in sessions] if congested else []
                if congested: time.sleep(2)
                pings=[pool.submit(ping,u) for u in sessions]
                clients=[pool.submit(tcp,u) for u in sessions]
                record={'index':index,'phase':name,'congested':congested,'nativeClassesBefore':before,
                        'ping':[f.result() for f in pings],'tcp':[f.result() for f in clients],
                        'flows':[f.result() for f in loads]}
            record['nativeClassesAfter']=classes()
            record['qdiscAfter']=bw.kube('exec','deploy/free5gc-helm-free5gc-upf-upf','--','tc','-s','qdisc','show','dev','eth0')
            bw.write(folder/('round-'+str(index)+'.json'),record)
            print(json.dumps({'phase':name,'round':index,'tcpSamples':{x['ue']:len(x['client']['rows']) for x in record['tcp']}}),flush=True)
    env=dict(os.environ,KUBECONFIG=str(Path.home()/'.kube/config'))
    capfile=(args.out/'pfcp.pcap').open('xb'); caperr=(args.out/'pcap.stderr').open('xb')
    cap=subprocess.Popen(['kubectl','-n','free5gc','exec','deploy/free5gc-helm-free5gc-upf-upf','--',
        'timeout','600','tcpdump','-U','-n','-i','eth0','-w','-','udp port 8805'],stdout=capfile,stderr=caperr,env=env)
    result={'executionComplete':False}
    try:
        time.sleep(1)
        phase('idle',False)
        phase('congested',True)
        change({'ue1':6000,'ue2':2000}); phase('gbr-6-2',True)
        change({'ue1':2000,'ue2':6000}); phase('gbr-2-6',True)
        withdraw(); phase('withdrawn',True)
        final_identity=identity(json.loads(bw.kube('get','pods','-o','json')))
        bw.write(args.out/'final-pod-identity.json',final_identity)
        result={'executionComplete':True,'podContainersStable':identity(initial_pods)==final_identity,
                'formalLatencySlaEvaluated':False,'policyReplacement':'delete_then_create_between_rounds'}
    except Exception as error:
        result.update(error=str(error),traceback=traceback.format_exc())
    finally:
        if active:
            try: withdraw()
            except Exception as error: result['cleanupError']=str(error)
        cap.terminate()
        try: cap.wait(timeout=8)
        except subprocess.TimeoutExpired: cap.kill(); cap.wait(timeout=8)
        capfile.close(); caperr.close()
        server.shutdown(); server.server_close(); thread.join(timeout=3)
        for info in sessions.values():
            try: bw.kube('exec','deploy/'+info['deployment'],'--','rm','--',client_path)
            except Exception as error: result.setdefault('clientCleanupErrors',[]).append(str(error))
        bw.write(args.out/'echo-server.json',echo_rows)
        result.update(remainingApplicationPolicies=active,finishedAt=time.time())
        bw.write(args.out/'result.json',result)
    print(json.dumps(result),flush=True)
    return 0 if result['executionComplete'] and not active else 1


if __name__=='__main__':
    os.environ['KUBECONFIG']=str(Path.home()/'.kube/config')
    raise SystemExit(main())
