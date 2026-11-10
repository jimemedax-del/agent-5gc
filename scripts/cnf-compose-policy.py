#!/usr/bin/env python3
"""Pure, finite CNF composition planner. No model, shell or network access."""
import hashlib
import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def now():
    return datetime.now(timezone.utc)


def spec():
    return json.loads((ROOT/'infra/cnfs/compose-experiment.json').read_text(encoding='utf-8'))


def instant(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    need(stamp.tzinfo is not None, 'Naive timestamp')
    return stamp


def validate_requests(requests, *, shared=False):
    need(isinstance(requests, list) and len(requests) == 2, 'Exactly two explicit requests are required')
    expected = {'user_slot', 'service_id', 'destination', 'max_mbps', 'min_mbps', 'priority'}
    need(all(isinstance(r, dict) and set(r) == expected for r in requests), 'Unexpected request fields')
    need({r['user_slot'] for r in requests} == {'ue1', 'ue2'}, 'Unknown/duplicate user')
    need({r['service_id'] for r in requests} == {'video-test', 'download-test'}, 'Unknown/duplicate service')
    for r in requests:
        need(r['destination'] in ('core', 'edge'), 'Unsupported destination')
        need(type(r['max_mbps']) in (int, float) and math.isfinite(r['max_mbps']) and r['max_mbps'] in (2, 5, 8), 'Unsupported cap')
        need(r['priority'] in ('high', 'normal', 'low'), 'Unknown priority')
        need(r['min_mbps'] is None or (type(r['min_mbps']) in (int, float) and math.isfinite(r['min_mbps'])
             and 0 <= r['min_mbps'] <= r['max_mbps']), 'Invalid lower bound')
        if not shared:
            need(r['min_mbps'] is None and r['priority'] == 'normal', 'F3b supports binding and caps only')
    return sorted(requests, key=lambda r:r['user_slot'])


def queues(requests, shared):
    if not shared:
        return {'capacity': 100, 'classes': {r['user_slot']: {'rate': r['max_mbps'], 'ceil': r['max_mbps'], 'prio':0} for r in requests}}
    need(all(r['min_mbps'] is not None for r in requests), 'Shared lower bounds must be explicit')
    need(sum(r['min_mbps'] for r in requests) + .5 <= 10, 'Insufficient shared capacity')
    candidates = [dict(zip(('video-test','download-test'), values)) for values in (
        ({'rate':4,'ceil':8,'prio':0},{'rate':4,'ceil':8,'prio':0}),
        ({'rate':6,'ceil':8,'prio':0},{'rate':2,'ceil':2,'prio':1}),
    )]
    for candidate in candidates:
        # Conservative fixture envelopes must be verified on this TCP/Envoy path before use.
        floors = {'video-test': 4 if candidate['video-test']['rate'] == 4 else 6, 'download-test':1.5}
        priorities = {'video-test':'normal','download-test':'normal'} if candidate['video-test']['rate']==4 else {'video-test':'high','download-test':'low'}
        if all(candidate[r['service_id']]['ceil'] <= r['max_mbps'] and floors[r['service_id']] >= r['min_mbps']
               and r['priority']==priorities[r['service_id']] for r in requests):
            return {'capacity':10, 'classes':{r['user_slot']:candidate[r['service_id']] for r in requests}}
    raise ValueError('No compatible shared allocation')


def plan(requests, observation, *, shared=False, at=None):
    at = at or now()
    need(instant(observation['observed_at']) <= at < instant(observation['expires_at']), 'Expired observation')
    requests = validate_requests(requests, shared=shared)
    body = {'version':'cnf-compose-plan-v1', 'requests':requests, 'shared':shared,
            'observation_ref':digest(observation), 'bindings':observation['bindings'],
            'fixture_ref':observation['fixture_ref'], 'queues':queues(requests, shared),
            'created_at':at.isoformat(), 'expires_at':min(at+timedelta(seconds=30),instant(observation['expires_at'])).isoformat()}
    return {**body,'plan_ref':digest(body)}


def validate(plan_value, requests, observation, *, shared=False, at=None):
    at = at or now()
    need(instant(plan_value['created_at']) <= at < instant(plan_value['expires_at']), 'Expired/future plan')
    expected = plan(requests, observation, shared=shared, at=instant(plan_value['created_at']))
    need(plan_value == expected, 'Plan/requests/observation binding differs')
    need(instant(observation['observed_at']) <= at < instant(observation['expires_at']), 'Expired observation')
    return plan_value
