"""Bound model context to decision evidence; keep full originals in the ledger."""
import copy


def diagnosis_evidence(document):
    keys=('observed_at','expires_at','configuration','owned_configuration','telemetry_status','telemetry','telemetry_source')
    value={k:copy.deepcopy(document[k]) for k in keys if k in document}
    value['bindings']={slot:{'ip':binding['ip']} for slot,binding in document['bindings'].items()}
    return value
