"""Durable receipts for individual mutating functions, without planning logic."""
from contextlib import closing
from dataclasses import dataclass, field

from services.cnf_functions.common.function_instance import FunctionInstance, exact, instant, now, strings


@dataclass
class FunctionOutcome:
    result: dict | None
    evidence_refs: list[str] = field(default_factory=list)
    status: str = 'completed'
    change_state: str = 'none'
    error: dict | None = None


class ChangeAttempt:
    def __init__(self, store, request):
        self.store, self.request = store, request
        self.started, self.evidence_refs = False, []

    def begin(self, resource_ref, before_state_ref):
        item = self.store.put({'version': 'r3-function-change-intent-v1',
            'request_ref': self.request['ref'], 'operation_id': self.request['operation_id'],
            'task_id': self.request['task_id'], 'execution_context_ref': self.request['execution_context_ref'],
            'resource_ref': resource_ref, 'before_state_ref': before_state_ref, 'recorded_at': now()})
        self.evidence_refs.append(item['ref'])
        self.started = True


class MutatingFunctionInstance(FunctionInstance):
    def invoke(self, request):
        self.handler.validate(request)
        self.store.put(request)
        with self.guard:
            with closing(self.store.connect()) as db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT request_ref,result_ref FROM tasks WHERE task_id=?', (request['task_id'],)).fetchone()
                if old:
                    if old[0] != request['ref']:
                        raise ValueError('Task identifier is bound to another request')
                    if old[1]:
                        return self.store.get(old[1])
                    return {'version': 'r3-function-task-status-v1', 'task_id': request['task_id'],
                        'request_ref': request['ref'], 'status': 'running' if request['task_id'] in self.running else 'unknown',
                        'reason': 'Reconcile the original attempt; do not replay a possible mutation'}
                db.execute('INSERT INTO tasks VALUES(?,?,?,NULL)', (request['task_id'], request['ref'], 'running'))
                db.commit()
            self.running.add(request['task_id'])
        attempt = ChangeAttempt(self.store, request)
        try:
            try:
                outcome = self.handler.execute(request, self.store, self.implementation_ref, attempt)
                if not isinstance(outcome, FunctionOutcome) or outcome.status not in ('completed', 'failed', 'not_executed', 'unknown') or outcome.change_state not in ('none', 'changed', 'unknown'):
                    raise ValueError('Function returned an invalid outcome')
                if outcome.status == 'completed' and (outcome.result is None or outcome.error is not None):
                    raise ValueError('Completed function requires a result and no error')
                if outcome.status != 'completed' and outcome.error is None:
                    raise ValueError('Non-completed function requires an explicit error')
                if outcome.status == 'not_executed' and (attempt.started or outcome.change_state != 'none'):
                    raise ValueError('An attempted mutation cannot be reported as never executed')
                strings(outcome.evidence_refs, nonempty=True)
                for ref in outcome.evidence_refs:
                    self.store.get(ref)
            except Exception as error:
                failure = self.store.put({'version': 'r3-function-write-failure-evidence-v1',
                    'request_ref': request['ref'], 'change_attempt_refs': attempt.evidence_refs,
                    'error': {'code': type(error).__name__, 'message': str(error)}, 'recorded_at': now()})
                outcome = FunctionOutcome(None, [failure['ref']],
                    status='failed' if attempt.started else 'not_executed',
                    change_state='unknown' if attempt.started else 'none',
                    error={'code': type(error).__name__, 'message': str(error)})
            receipt = self.store.put({'version': 'r3-' + self.kind.replace('_', '-') + '-result-v1',
                'request_ref': request['ref'], 'task_id': request['task_id'], 'operation_id': request['operation_id'],
                'service_id': request['service_id'], 'status': outcome.status, 'change_state': outcome.change_state,
                'result': outcome.result, 'error': outcome.error, 'recorded_at': now(),
                'evidence_refs': list(dict.fromkeys(attempt.evidence_refs + outcome.evidence_refs))})
            with closing(self.store.connect()) as db:
                db.execute('UPDATE tasks SET status=?,result_ref=? WHERE task_id=?',
                           (receipt['status'], receipt['ref'], request['task_id']))
                db.commit()
            return receipt
        finally:
            with self.guard:
                self.running.discard(request['task_id'])


def authorize_test_change(store, request, effect, resource_ref):
    """Validate the existing S3/S4 controlled-test dispatch, not a new approval flow."""
    if request['operation_id'] is None or request['execution_context_ref'] is None or request['service_id'] is None:
        raise ValueError('Mutation requires an explicit business, operation and dispatch context')
    context = store.get(request['execution_context_ref'], 'r3-dispatch-context-v1')
    exact(context, {'version', 'ref', 'operation_id', 'origin', 'task_id', 'request_projection',
        'accepted_intent_ref', 'allowed_effects', 'resource_scope_ref', 'impact_service_ids', 'expires_at'})
    if context['operation_id'] != request['operation_id'] or context['task_id'] != request['task_id']:
        raise ValueError('Dispatch operation/task identity differs from this call')
    projection = {k: v for k, v in request.items() if k not in ('ref', 'execution_context_ref')}
    if context['request_projection'] != projection or instant(context['expires_at']) <= instant(now()):
        raise ValueError('Dispatch projection differs or its deadline expired')
    strings(context['allowed_effects'], nonempty=True)
    if effect not in context['allowed_effects'] or request['service_id'] not in context['impact_service_ids']:
        raise ValueError('Dispatch does not allow this effect or business impact')
    exact(context['origin'], {'kind', 'ref'})
    if context['origin']['kind'] != 'controlled_test':
        raise ValueError('This independent-function stage accepts controlled tests; business orchestration dispatch is not yet enabled')
    boundary = store.get(context['origin']['ref'], 'r3-controlled-test-scope-v1')
    exact(boundary, {'version', 'ref', 'basis_ref', 'purpose', 'deferred_steps', 'allowed_requests',
        'resource_scope_ref', 'impact_service_ids', 'expires_at', 'evidence_refs'})
    if boundary['purpose'] not in ('capability', 'chain_integration') or projection not in boundary['allowed_requests']:
        raise ValueError('Request is outside its controlled-test purpose/projections')
    if boundary['resource_scope_ref'] != context['resource_scope_ref'] or boundary['impact_service_ids'] != context['impact_service_ids'] or instant(boundary['expires_at']) < instant(context['expires_at']):
        raise ValueError('Dispatch expands the test resource scope, impact or deadline')
    basis = store.get(boundary['basis_ref'])
    if basis.get('mode') == 'fixture' or basis.get('dispatchable') is False:
        raise ValueError('Fixture plans cannot authorize live changes')
    strings(boundary['evidence_refs'], nonempty=True)
    for ref in boundary['evidence_refs']:
        item = store.get(ref)
        if item.get('mode') == 'fixture' or item.get('dispatchable') is False:
            raise ValueError('Synthetic fixture evidence supplies no live execution qualification')
    scope = store.get(context['resource_scope_ref'], 'r3-resource-scope-v1')
    exact(scope, {'version', 'ref', 'cluster_ref', 'observation_ref', 'resources', 'impact_service_ids', 'evidence_refs'})
    if scope['impact_service_ids'] != context['impact_service_ids']:
        raise ValueError('Resource impact differs from dispatch impact')
    observed = store.get(scope['observation_ref'], 'r3-observation-v1')
    if observed['mode'] != 'observed' or instant(observed['expires_at']) < instant(context['expires_at']):
        raise ValueError('Resource observation is synthetic or cannot support this deadline')
    resources = [r for r in scope['resources'] if r['resource_ref'] == resource_ref]
    if len(resources) != 1 or resources[0]['owner_service_ids'] != [request['service_id']] or resources[0]['dependent_service_ids'] != []:
        raise ValueError('Resource ownership/dependencies are unknown, shared or outside this task')
    if resources[0]['base_state'] == 'unknown':
        raise ValueError('Unknown baseline cannot authorize a configuration overwrite')
    resource = resources[0]
    exact(resource, {'resource_ref', 'kind', 'base_state', 'state_ref', 'owner_service_ids',
        'dependent_service_ids', 'allowed_actions', 'rule_refs', 'evidence_refs'})
    kinds = {'install_route': 'route', 'install_policy': 'native_policy', 'create_output': 'media_output'}
    if effect in kinds:
        if resource['kind'] != kinds[effect]:
            raise ValueError('Dispatch effect and actual resource kind differ')
        action = 'create' if resource['base_state'] == 'absent' else 'update'
        if action not in resource['allowed_actions']:
            raise ValueError('Resource scope does not allow the required create/update action')
    strings(resource['evidence_refs'], nonempty=True)
    for ref in resource['evidence_refs']:
        store.get(ref)
    return context, resources[0]
