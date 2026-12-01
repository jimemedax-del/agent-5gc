"""Decision-only execution of the production state machines.

Transport calls are simulated and never open SSH. No throughput is fabricated.
The scoring oracle is consumed only after each completed workflow turn.
"""
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path

from .compose_tools import policy, ComposeTools
from .compose_workflow import ComposeWorkflow
from .online_workflow import OnlineTools, OnlineWorkflow
from ..runtime.schemas import Phase

ROOT = Path(__file__).resolve().parents[3]


def online_runtime():
    item = importlib.util.spec_from_file_location('decision_online_contract', ROOT/'scripts/cnf-compose-online.py')
    module = importlib.util.module_from_spec(item)
    item.loader.exec_module(module)
    return module


class DecisionTransport:
    """Frozen virtual clock plus actual deterministic planning/admission code."""
    release_id = 'offline-decision-only'

    def __init__(self, at=None):
        self.at = at or datetime(2026, 11, 2, tzinfo=timezone.utc)
        self.calls = []
        self.intents = []
        self.attempts = []
        self.operation_id = None
        self.initial = None
        self.online = online_runtime()

    def deploy(self):
        raise AssertionError('Offline evaluation must never deploy')

    def observation(self, active=False):
        value = {'observed_at': self.at.isoformat(), 'expires_at': (self.at+timedelta(seconds=15 if active else 180)).isoformat(),
            'bindings': {slot: {'session_id': 'simulated-'+slot} for slot in ('ue1', 'ue2')},
            'fixture_ref': 'synthetic-decision-fixture'}
        if active:
            value.update(online_operation_id=self.operation_id, elapsed_seconds=35,
                         event_deadline=(self.at+timedelta(seconds=55)).isoformat())
        return value

    def call(self, command, arguments):
        self.calls.append(command)
        args = copy.deepcopy(arguments)
        if command in ('execute','online_start','online_update'):
            self.attempts.append({'kind':'update' if command=='online_update' else 'initial','arguments':args})
        if command == 'inspect':
            return self.observation()
        if command in ('preview', 'online_preview'):
            return policy.plan(args['requests'], args['observation'], shared=command=='online_preview', at=self.at)
        if command in ('execute', 'online_start'):
            if self.operation_id is not None:
                raise ValueError('One proposed initial transaction only')
            shared = command == 'online_start'
            policy.validate(args['plan'], args['requests'], args['observation'], shared=shared, at=self.at)
            if shared:
                self.online.validate_initial(args['requests'], args['grant'])
            self.operation_id, self.initial = args['operation_id'], args
            self.intents.append({'kind': 'initial', 'arguments': args})
            return {'operation_id': self.operation_id, 'status': 'running', 'result': None, 'evidence': 'offline-decision-only'}
        if command == 'online_observe':
            if args['operation_id'] != self.operation_id:
                raise ValueError('Wrong operation')
            return self.observation(active=True)
        if command == 'online_update':
            if any(v['kind']=='update' for v in self.intents):
                raise ValueError('One proposed update only')
            self.online.validate_update(args['requests'], args['observation'], args['plan'],
                self.initial['requests'], self.initial['grant'], self.operation_id, at=self.at)
            self.intents.append({'kind': 'update', 'arguments': args})
            payload = {k: args[k] for k in ('requests','observation','plan')}
            return {'operation_id': self.operation_id, 'update_ref': policy.digest(payload), 'status': 'accepted'}
        raise ValueError('Offline transport forbids '+command)


def make_workflow(scope, memory, provider, transport):
    workflow, tools = (ComposeWorkflow, ComposeTools) if scope=='compose' else (OnlineWorkflow, OnlineTools)
    return workflow(memory, provider, tools(transport), now=lambda: transport.at)


def run_turn(workflow, session_id, text, transport):
    before = len(transport.intents)
    attempted_before = len(transport.attempts)
    refused = None
    try:
        session = workflow.advance(session_id, text)
    except ValueError as error:
        session = workflow.memory.load(session_id)
        refused = str(error)
    new = transport.intents[before:]
    if refused:
        decision = 'blocked'
    elif new:
        decision = 'ready'
    elif session.phase == Phase.WAITING:
        decision = 'clarify'
    elif session.phase == Phase.REJECTED:
        decision = 'rejected'
    elif session.phase == Phase.EXECUTING:
        decision = 'blocked'
    else:
        decision = session.phase.value
    try:
        goals = ComposeTools.batch(session.requirement) if session.requirement else []
    except (AttributeError, TypeError):
        goals = []
    return session, {'decision': decision, 'goals': goals, 'notes': [refused] if refused else list(session.notes),
        'new_intents': [v['kind'] for v in new], 'configuration_writes': 0,
        'attempted_intents': [v['kind'] for v in transport.attempts[attempted_before:]],
        'network_measurement': None, 'simulated': True, 'phase': session.phase.value}


def score_turn(actual, expected):
    errors = []
    if actual['decision'] != expected['decision']:
        errors.append('decision')
    if actual['new_intents'] != expected.get('intents', []):
        errors.append('proposed_actions')
    if actual.get('attempted_intents',actual['new_intents']) != expected.get('intents', []):
        errors.append('attempted_actions')
    if 'goals' in expected and actual['goals'] != sorted(expected['goals'], key=lambda v:v['user_slot']):
        errors.append('goal_fields')
    by_slot = {v['user_slot']: v for v in actual['goals']}
    for field in expected.get('unknown_fields', []):
        slot, name = field.split('.')
        if by_slot.get(slot, {}).get(name) is not None:
            errors.append('invented_'+field)
    return {'passed': not errors, 'errors': errors}
