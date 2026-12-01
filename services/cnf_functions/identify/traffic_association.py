"""Associate observed connections using trusted execution and received-byte proof.

Test plan labels identify the business owner, never the detected content type.
The proof must match this capture's SYN lifetime, actual client tuple and a
complete observed HTTP body hash. PDU-session continuity is not inferred.
"""
from services.cnf_functions.common.function_instance import exact, instant, strings


def association(store, proof, sample, flow_id, transport, analyses):
    exact(proof, {'version', 'ref', 'flow_id', 'point_ref', 'capture_blob_ref',
                  'service_id', 'session_refs', 'client_ref', 'plan_ref'})
    if (proof['flow_id'], proof['point_ref'], proof['capture_blob_ref']) != (
            flow_id, sample['point_ref'], sample['blob_ref']):
        raise ValueError('Ownership proof refers to another captured TCP generation')
    if not isinstance(proof['service_id'], str) or not proof['service_id']:
        raise ValueError('Ownership proof has no business identity')
    if proof['session_refs'] is not None:
        raise ValueError('This source does not prove PDU-session lifecycle continuity')
    client = store.get(proof['client_ref'], 'r3-ue-http-transfer-v1')
    exact(client, {'version', 'ref', 'service_id', 'test_case_id', 'plan_ref', 'transport_tuple',
                   'received_bytes', 'received_sha256', 'started_at', 'ended_at', 'runtime_binding'})
    plan = store.get(proof['plan_ref'], 'r3-identify-business-test-plan-v1')
    case = plan['cases'].get(client['test_case_id'])
    if not case or client['plan_ref'] != plan['ref'] or case['service_id'] != proof['service_id'] or client['service_id'] != proof['service_id']:
        raise ValueError('Client execution does not match its predeclared business plan')
    if instant(plan['created_at']) > instant(client['started_at']) or instant(client['ended_at']) < instant(client['started_at']):
        raise ValueError('Ownership plan does not precede actual client execution')
    if client['runtime_binding'] != case['runtime_binding']:
        raise ValueError('Client runtime differs from the planned UE carrier')
    if client['transport_tuple'] != transport:
        raise ValueError('Client tuple has no verified projection at this capture point')
    if type(client['received_bytes']) is not int or client['received_bytes'] <= 0:
        raise ValueError('Business ownership requires actual received payload')
    supported = [item for item in analyses if item['body_complete'] and
                 item['classification']['observedBodyBytes'] == client['received_bytes'] and
                 item['body_sha256'] == client['received_sha256']]
    if not supported:
        raise ValueError('Observed HTTP bytes do not match the business client receipt')
    return proof['service_id']


def apply_associations(store, sample, flows, analyses_by_flow):
    issues = []
    proofs = [store.get(ref) for ref in sample['evidence_refs']]
    for flow_id, flow in flows.items():
        owners, proof_refs = set(), []
        for proof in proofs:
            if proof.get('version') != 'r3-flow-association-v1' or proof.get('flow_id') != flow_id:
                continue
            try:
                owner = association(store, proof, sample, flow_id, flow['transport_tuple'], analyses_by_flow[flow_id])
                owners.add(owner)
                proof_refs.append(proof['ref'])
            except (ValueError, KeyError) as error:
                issues.append({'sample_ref': sample['ref'], 'reason': str(error), 'evidence_ref': proof['ref']})
        if len(owners) == 1:
            flow['service_ids'] = list(owners)
            flow['evidence_refs'] = list(dict.fromkeys(flow['evidence_refs'] + proof_refs))
        elif len(owners) > 1:
            issues.append({'sample_ref': sample['ref'], 'reason': 'Conflicting business owners without a shared-transport contract',
                           'evidence_ref': proof_refs[0]})
    return issues


def check_read_context(store, request):
    """Check optional controlled-test dispatch; direct existing-data reads need none."""
    if request['operation_id'] is None and request['execution_context_ref'] is None:
        return
    if request['operation_id'] is None or request['execution_context_ref'] is None:
        raise ValueError('Parent operation and dispatch context must be supplied together')
    context = store.get(request['execution_context_ref'], 'r3-dispatch-context-v1')
    exact(context, {'version', 'ref', 'operation_id', 'origin', 'task_id', 'request_projection',
        'accepted_intent_ref', 'allowed_effects', 'resource_scope_ref', 'impact_service_ids', 'expires_at'})
    projection = {k: v for k, v in request.items() if k not in ('ref', 'execution_context_ref')}
    if context['request_projection'] != projection or context['task_id'] != request['task_id'] or context['operation_id'] != request['operation_id']:
        raise ValueError('Dispatch projection or operation identity differs from the task')
    from services.cnf_functions.common.function_instance import now
    if instant(context['expires_at']) <= instant(now()):
        raise ValueError('Dispatch context has expired')
    strings(context['allowed_effects'], nonempty=True)
    if context['allowed_effects'] != ['read']:
        raise ValueError('Capture identification accepts no mutation or probe effects')
    exact(context['origin'], {'kind', 'ref'})
    if context['origin']['kind'] != 'controlled_test':
        raise ValueError('Validated-business dispatch requires the later orchestration adapter')
    boundary = store.get(context['origin']['ref'], 'r3-controlled-test-scope-v1')
    if projection not in boundary['allowed_requests'] or boundary['resource_scope_ref'] != context['resource_scope_ref']:
        raise ValueError('Task lies outside its controlled-test request/resource boundary')
    if boundary['impact_service_ids'] != context['impact_service_ids'] or instant(boundary['expires_at']) < instant(context['expires_at']):
        raise ValueError('Dispatch expands the allowed impact or deadline')
    if request['service_id'] is not None and request['service_id'] not in context['impact_service_ids']:
        raise ValueError('Business lies outside the dispatch impact scope')
    store.get(context['resource_scope_ref'], 'r3-resource-scope-v1')
    for ref in boundary['evidence_refs']:
        store.get(ref)
