#!/usr/bin/env python3
"""Adapt the candidate inside its Pod only; never change host interfaces or routes."""
import json
import os
from pathlib import Path
import subprocess


def run(*args):
    subprocess.run(args, check=True)


routes = json.loads(subprocess.check_output(['ip', '-j', 'route', 'show', 'default']))
assert len(routes) == 1 and routes[0]['dev'] == 'eth0', 'Expected the existing single-CNI Pod'
ue_pool = '10.60.0.0/16'
# A container can restart inside the same Pod network namespace. Reset only
# our verified N6 pair and its N3 attachment; the host namespace is untouched.
links = {v['ifname']: v for v in json.loads(subprocess.check_output(['ip', '-j', '-d', 'link', 'show']))}
if 'upfn6' in links or 'upfdata' in links:
    assert {'upfn6', 'upfdata'} <= set(links), 'Incomplete pre-existing N6 pair'
    for name, address in [('upfn6', '169.254.77.1'), ('upfdata', '169.254.77.2')]:
        assert links[name].get('linkinfo', {}).get('info_kind') == 'veth', 'Foreign N6 interface'
        addresses = json.loads(subprocess.check_output(['ip', '-j', '-4', 'addr', 'show', 'dev', name]))
        assert [a['local'] for a in addresses[0].get('addr_info', [])] == [address], 'Foreign N6 address'
    run('ip', 'link', 'set', 'dev', 'eth0', 'xdpgeneric', 'off')
    qdiscs = json.loads(subprocess.check_output(['tc', '-j', 'qdisc', 'show', 'dev', 'eth0']))
    for qdisc in qdiscs:
        if qdisc.get('root') and qdisc['kind'] != 'noqueue':
            assert qdisc['kind'] == 'htb' and qdisc['handle'] == '1:', 'Foreign root queue'
            run('tc', 'qdisc', 'del', 'dev', 'eth0', 'root', 'handle', '1:')
    rules = json.loads(subprocess.check_output(['ip', '-j', 'rule', 'show']))
    for priority, arguments in [(80, ['iif', 'upfdata', 'lookup', 'main']),
                                (90, ['from', ue_pool, 'lookup', '60'])]:
        rows = [r for r in rules if r.get('priority') == priority]
        if rows:
            assert len(rows) == 1, 'Ambiguous owned routing priority'
            row = rows[0]
            source = row.get('src', '')
            if '/' not in source and 'srclen' in row:
                source += '/' + str(row['srclen'])
            assert ((priority == 80 and row.get('iif', row.get('iifname')) == 'upfdata' and row['table'] in ('main', 254)) or
                    (priority == 90 and source == ue_pool and row['table'] in (60, '60'))), 'Foreign routing rule'
            run('ip', 'rule', 'del', 'priority', str(priority), *arguments)
    run('ip', 'link', 'del', 'upfn6')
run('ip', 'link', 'add', 'upfn6', 'type', 'veth', 'peer', 'name', 'upfdata')
for interface, address in [('upfn6', '169.254.77.1/30'), ('upfdata', '169.254.77.2/30')]:
    run('ip', 'addr', 'add', address, 'dev', interface)
    run('ip', 'link', 'set', interface, 'up')
    Path('/proc/sys/net/ipv4/conf/' + interface + '/rp_filter').write_text('0')
for interface in ['all', 'default', 'eth0']:
    Path('/proc/sys/net/ipv4/conf/' + interface + '/rp_filter').write_text('0')
Path('/proc/sys/net/ipv4/ip_forward').write_text('1')
for interface, peer, opposite in [('upfn6', '169.254.77.2', 'upfdata'),
                                   ('upfdata', '169.254.77.1', 'upfn6')]:
    mac = Path('/sys/class/net/' + opposite + '/address').read_text().strip()
    run('ip', 'neigh', 'replace', peer, 'lladdr', mac, 'nud', 'permanent', 'dev', interface)
# XDP's uplink FIB lookup sends the decapsulated UE packet to the in-Pod N6 peer.
# After it enters Linux through upfdata, the normal CNI route and NAT apply.
run('ip', 'route', 'add', 'table', '60', '169.254.77.0/30', 'dev', 'upfn6')
run('ip', 'route', 'add', 'table', '60', 'default', 'via', '169.254.77.2', 'dev', 'upfn6')
run('ip', 'rule', 'add', 'priority', '80', 'iif', 'upfdata', 'lookup', 'main')
run('ip', 'rule', 'add', 'priority', '90', 'from', ue_pool, 'lookup', '60')
# Reverse NAT returns through the peer, entering N6 XDP before GTP encapsulation.
run('ip', 'route', 'add', ue_pool, 'via', '169.254.77.1', 'dev', 'upfdata')
nat_rule = ['POSTROUTING', '-s', ue_pool, '-o', 'eth0', '-j', 'MASQUERADE']
existing = subprocess.run(['iptables', '-t', 'nat', '-C', *nat_rule], capture_output=True)
assert existing.returncode in (0, 1), 'NAT inspection failed'
if existing.returncode == 1:
    run('iptables', '-t', 'nat', '-A', *nat_rule)
Path('/sys/fs/bpf').mkdir(exist_ok=True)
if subprocess.run(['mountpoint', '-q', '/sys/fs/bpf']).returncode:
    run('mount', '-t', 'bpf', 'bpf', '/sys/fs/bpf')
config = Path('/r3/config.json').read_text().replace('__POD_IP__', os.environ['POD_IP'])
Path('/tmp/oai-config.json').write_text(config)
os.environ['OAI_XDP_MODE'] = 'skb'
os.execv('/openair-upf/bin/oai_upf', ['oai_upf', '-c', '/tmp/oai-config.json', '-o'])
