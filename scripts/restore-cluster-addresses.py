#!/usr/bin/env python3
"""Operator repair: append the original cluster address while retaining DHCP.

Default is read-only. --apply needs local administrator authentication on each
VM. This changes neither the DHCP method nor gateway/DNS nor Tailscale settings.
Apply only after reserving the existing shared cluster maintenance window.
"""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import time

HOSTS = {
    'lhm-virtual-machine': ('192.168.244.128/24', 'k3s'),
    'lhm2-virtual-machine': ('192.168.244.129/24', 'k3s-agent'),
    'lhm3-virtual-machine': ('192.168.244.130/24', 'k3s-agent'),
}
INTERFACE = 'ens33'


def run(*args):
    process = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', timeout=25, check=False,
                             env=dict(os.environ, LC_ALL='C.UTF-8'))
    if process.returncode:raise RuntimeError(process.stderr.strip() or process.stdout.strip())
    return process.stdout.strip()


def snapshot():
    uuid = run('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', INTERFACE)
    link = json.loads(run('ip', '-j', '-4', 'addr', 'show', 'dev', INTERFACE))[0]
    addresses = [a['local'] + '/' + str(a['prefixlen']) for a in link.get('addr_info', [])]
    return {'version': 'r3-network-address-backup-v1', 'hostname': socket.gethostname(),
        'interface': INTERFACE, 'profile_uuid': uuid,
        'method': run('nmcli', '-g', 'ipv4.method', 'connection', 'show', uuid),
        'static_addresses': run('nmcli', '-g', 'ipv4.addresses', 'connection', 'show', uuid),
        'profile_settings': run('nmcli', '-g', 'ipv4.gateway,ipv4.dns,ipv4.dns-search,ipv4.routes,ipv4.never-default', 'connection', 'show', uuid),
        'active_addresses': addresses, 'default_routes': json.loads(run('ip', '-j', '-4', 'route', 'show', 'default'))}


def conflict(packet, own_mac, target):
    if len(packet) < 42:return False
    offset = 14
    protocol = packet[12:14]
    if protocol == b'\x81\x00':
        if len(packet) < 46:return False
        protocol = packet[16:18];offset = 18
    if protocol != b'\x08\x06':return False
    arp = packet[offset:offset + 28]
    if arp[:6] != b'\x00\x01\x08\x00\x06\x04':return False
    if arp[8:14] == own_mac:return False
    return arp[14:18] == target or (arp[6:8] == b'\x00\x01' and arp[14:18] == b'\0' * 4 and arp[24:28] == target)


def duplicate_address_check(address):
    own_mac = bytes.fromhex(Path('/sys/class/net', INTERFACE, 'address').read_text().strip().replace(':', ''))
    target = socket.inet_aton(address)
    arp = struct.pack('!HHBBH', 1, 0x0800, 6, 4, 1) + own_mac + b'\0' * 4 + b'\0' * 6 + target
    frame = b'\xff' * 6 + own_mac + b'\x08\x06' + arp + b'\0' * 18
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806)) as probe:
        probe.bind((INTERFACE, 0));probe.setblocking(False)
        for _ in range(3):
            probe.send(frame);deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if select.select([probe], [], [], max(0, deadline - time.monotonic()))[0]:
                    if conflict(probe.recv(4096), own_mac, target):
                        raise RuntimeError('Another host claims the requested cluster address; no address was added')


def contains(text, cidr):return cidr in [a.strip() for a in text.replace('\n', ',').split(',')]


def verify_preserved(before, after, cidr, *, present):
    if before['profile_uuid'] != after['profile_uuid'] or before['method'] != after['method']:
        raise RuntimeError('Network profile identity or DHCP method changed')
    if before['default_routes'] != after['default_routes']:
        raise RuntimeError('The default route changed; inspect the retained snapshot')
    if before['profile_settings'] != after['profile_settings']:
        raise RuntimeError('Gateway, DNS or configured routes changed')
    expected = {a.strip() for a in before['static_addresses'].replace('\n', ',').split(',') if a.strip()}
    if present:expected.add(cidr)
    else:expected.discard(cidr)
    actual = {a.strip() for a in after['static_addresses'].replace('\n', ',').split(',') if a.strip()}
    if actual != expected:
        raise RuntimeError('Unrelated persistent addresses changed')
    if not set(before['active_addresses']) <= set(after['active_addresses']):
        raise RuntimeError('An original address disappeared')
    if (cidr in after['active_addresses']) != present or contains(after['static_addresses'], cidr) != present:
        raise RuntimeError('Persistent and active cluster-address states do not agree')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--apply', action='store_true');actions.add_argument('--rollback', type=Path)
    parser.add_argument('--restart-k3s', action='store_true', help='Explicitly restart the local original K3s role after address verification')
    args = parser.parse_args()
    if args.restart_k3s and not args.apply:raise ValueError('--restart-k3s is only valid with --apply')
    host = socket.gethostname()
    if host not in HOSTS:raise ValueError('This tool is restricted to the three registered VMs')
    cidr, service = HOSTS[host];current = snapshot()
    if not any(ipaddress.ip_interface(a).ip in ipaddress.ip_network('192.168.1.0/24') for a in current['active_addresses']):
        raise ValueError('Expected current LAN address is missing; no automatic network change is allowed')
    if current['method'] != 'auto':raise ValueError('Expected DHCP profile changed; review it before applying')
    if not args.apply and args.rollback is None:
        print(json.dumps({'mode': 'read_only_plan', 'before': current, 'add': cidr,
            'restart_service_only_if_requested': service, 'requires_admin': True}));return
    if os.geteuid() != 0:raise PermissionError('Run this exact script with sudo in this VM; no password is stored')
    os.umask(0o077)
    directory = Path(__file__).resolve().parent
    with (directory / 'address-repair.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = snapshot()
        if current != locked:raise RuntimeError('Network changed during preflight; inspect it and retry')
        if args.rollback is not None:
            before = json.loads(args.rollback.read_text())
            if before['version'] != 'r3-network-address-backup-v1' or before['hostname'] != host or before['profile_uuid'] != current['profile_uuid']:
                raise ValueError('Backup belongs to another host/profile')
            if contains(before['static_addresses'], cidr) or cidr in before['active_addresses']:
                raise ValueError('This address predates the repair; it must not be removed')
            if contains(current['static_addresses'], cidr):
                run('nmcli', 'connection', 'modify', current['profile_uuid'], '-ipv4.addresses', cidr)
                run('nmcli', 'device', 'reapply', INTERFACE)
            verify_preserved(before, snapshot(), cidr, present=False)
            print(json.dumps({'state': 'rolled_back', 'hostname': host, 'removed_only': cidr}));return
        if (cidr in current['active_addresses']) != contains(current['static_addresses'], cidr):
            raise ValueError('Cluster address has a partial pre-existing configuration; review it before applying')
        if cidr not in current['active_addresses']:duplicate_address_check(str(ipaddress.ip_interface(cidr).ip))
        stamp = str(time.time_ns());backup = directory / ('network-before-' + stamp + '.json')
        with backup.open('x') as stream:json.dump(current, stream, indent=2)
        added = not contains(current['static_addresses'], cidr)
        try:
            if added:run('nmcli', 'connection', 'modify', current['profile_uuid'], '+ipv4.addresses', cidr)
            run('nmcli', 'device', 'reapply', INTERFACE)
            after = snapshot();verify_preserved(current, after, cidr, present=True)
        except Exception:
            if added:
                run('nmcli', 'connection', 'modify', current['profile_uuid'], '-ipv4.addresses', cidr)
                run('nmcli', 'device', 'reapply', INTERFACE)
            raise
        if args.restart_k3s:run('systemctl', 'restart', '--no-block', service)
        result = {'state': 'address_restored', 'hostname': host, 'added': cidr,
            'before_backup': str(backup), 'after': after,
            'k3s_restart_requested': service if args.restart_k3s else None,
            'cluster_ready_verified': False}
        with (directory / ('network-result-' + stamp + '.json')).open('x') as stream:json.dump(result, stream, indent=2)
        print(json.dumps(result))


if __name__ == '__main__':main()
