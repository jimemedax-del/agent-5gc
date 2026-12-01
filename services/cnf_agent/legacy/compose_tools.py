"""Thin typed bridge to the deterministic TCP composition planner and executor."""
from datetime import datetime
import importlib.util
import math
from pathlib import Path
from ..runtime.compose_contracts import ComposeObservation,ComposePlan,ComposeClock
from ..runtime.live_contracts import OperationSnapshot
from ..runtime.schemas import Check,OperationResult,fingerprint

_item=importlib.util.spec_from_file_location('agent_compose_policy',Path(__file__).resolve().parents[3]/'scripts/cnf-compose-policy.py')
policy=importlib.util.module_from_spec(_item);_item.loader.exec_module(policy)


class ComposeTools:
    def __init__(self,transport):self.transport=transport

    @staticmethod
    def batch(requirement):
        return sorted([dict(user_slot=r.user_slot,service_id=r.service_id,destination=r.destination,
            max_mbps=r.max_bandwidth_mbps,min_mbps=r.min_bandwidth_mbps,priority=r.priority) for r in requirement.requests],key=lambda r:r['user_slot'])

    def inspect_network(self):
        if self.transport.release_id is None:self.transport.deploy()
        value=self.transport.call('inspect',{})
        return ComposeObservation(ref=policy.digest(value),observed_at=datetime.fromisoformat(value['observed_at']),
            expires_at=datetime.fromisoformat(value['expires_at']),release_id=self.transport.release_id,document=value)

    def read_clock(self,fallback):
        reader=getattr(self.transport,'clock_now',None)
        if reader is None:
            return ComposeClock(observed_at=fallback(),domain='injected_fixture',release_id=self.transport.release_id)
        value=reader()
        policy.need(value['domain']=='vm1' and value['release_id']==self.transport.release_id,'Clock authority differs')
        return ComposeClock(observed_at=datetime.fromisoformat(value['observed_at']),domain='vm1',release_id=value['release_id'])

    def preview_policy(self,requirement,version,observation):
        plan=self.transport.call('preview',{'requests':self.batch(requirement),'observation':observation.document})
        return ComposePlan(ref=plan['plan_ref'],requirement_ref=fingerprint(requirement),requirement_version=version,
            observation_ref=observation.ref,expires_at=datetime.fromisoformat(plan['expires_at']),
            release_id=observation.release_id,document=plan)

    def execute_experiment(self,operation_id,plan,observation):
        return OperationSnapshot.model_validate(self.transport.call('execute',{'operation_id':operation_id,'requests':plan.document['requests'],
            'observation':observation.document,'plan':plan.document,'mode':'compose'}))

    def get_operation_result(self,operation_id):
        return OperationSnapshot.model_validate(self.transport.call('result',{'operation_id':operation_id}))


def result(snapshot,plan,observation):
    raw=snapshot.result
    payload={'requests':plan.document['requests'],'observation':observation.document,'plan':plan.document,'mode':'compose'}
    if raw is None or raw.get('payload_hash')!=policy.digest(payload) or raw.get('plan_ref')!=plan.ref:
        raise ValueError('Result is not bound to this transaction')
    summary=raw['summary'];checks=[]
    restored=summary.get('restoration')=='restored' and summary.get('strict_final') is True
    targets=summary.get('targets',{})
    for req in plan.document['requests']:
        value=targets.get(req['user_slot'])
        if value:
            rate=value['mbps'];policy.need(type(rate) in (int,float) and math.isfinite(rate),'Invalid receiver rate')
            policy.need(value['cap_mbps']==req['max_mbps'],'Target cap differs')
            passed=.8*req['max_mbps']<=rate<=1.15*req['max_mbps'] and value['passed'] is True
            checks.append(Check(name=req['user_slot'],expected=f"{.8*req['max_mbps']}–{1.15*req['max_mbps']} Mbps",actual=str(rate)+' Mbps',passed=passed))
    success=(not raw.get('error') and summary.get('outcome')=='passed' and not summary.get('unshaped_preflight')
             and summary.get('plan_ref')==plan.ref and restored and len(checks)==2 and all(c.passed for c in checks))
    return OperationResult(operation_id=snapshot.operation_id,mode='live',plan_ref=plan.ref,
        outcome='succeeded' if success else ('unknown' if summary.get('outcome')=='unknown' else 'failed'),
        restoration='restored' if restored else ('failed' if summary.get('restoration')=='failed' else 'unknown'),
        checks=tuple(checks),evidence=snapshot.evidence,detail='F3b 受控 TCP 后端绑定与限速；非保底或原生 5G QoS'+('；'+str(summary['error']) if summary.get('error') else ''))
