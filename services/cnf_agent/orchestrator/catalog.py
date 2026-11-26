"""Formal R3 function catalog reflecting the four verified host_worker instances."""

from __future__ import annotations

from typing import Any

from .contracts import (
    CapabilityEntry,
    ContractRecord,
    FunctionCatalog,
    FunctionCatalogEntry,
    make_ref,
)

# Verified R3 host_worker endpoints (docs/实施方案.md#功能实例实现与验证).
R3_INSTANCE_ENDPOINTS: dict[str, dict[str, Any]] = {
    'traffic-identification': {
        'kind': 'identify',
        'instance_id': 'r3-identify-03',
        'ssh_alias': 'free5gc-vm-1',
        'node': 'lhm-virtual-machine',
        'location': 'core',
        'control_url': 'http://127.0.0.1:8775',
        'health_path': '/healthz',
        'profile_path': '/profile',
    },
    'business-steering': {
        'kind': 'steer',
        'instance_id': 'r3-steer-01',
        'ssh_alias': 'free5gc-vm-1',
        'node': 'lhm-virtual-machine',
        'location': 'core',
        'control_url': 'http://127.0.0.1:8777',
        'health_path': '/healthz',
        'data_endpoint': '192.168.244.128:18774/data',
    },
    'edge-video-processing': {
        'kind': 'video_process',
        'instance_id': 'r3-video-03',
        'ssh_alias': 'free5gc-vm-3',
        'node': 'ran-test',
        'location': 'edge',
        'control_url': 'http://127.0.0.1:8781',
        'health_path': '/healthz',
    },
    'native-assurance': {
        'kind': 'assure',
        'instance_id': 'r3-assure-01',
        'ssh_alias': 'free5gc-vm-1',
        'node': 'lhm-virtual-machine',
        'location': 'core',
        'control_url': 'http://127.0.0.1:8783',
        'health_path': '/healthz',
    },
}


def build_r3_catalog(
    instance_profiles: dict[str, dict[str, Any]] | None = None,
) -> FunctionCatalog:
    """Build the immutable r3-function-catalog-v1 from verified R3 function evidence.

    If live instance profiles are supplied (keyed by function_id), their verified
    implementation_ref and configuration_ref are bound into the catalog entries.
    """
    profiles = instance_profiles or {}

    def _ref(fid: str, key: str, fallback: str) -> str:
        item = profiles.get(fid) or {}
        value = item.get(key)
        return value if isinstance(value, str) and value else fallback

    contracts: dict[str, ContractRecord] = {
        'r3-cap-identify-http1-v1': ContractRecord(
            role='capability',
            function_id='traffic-identification',
            implementation_ref=_ref('traffic-identification', 'implementation_ref', 'r3-identify-03'),
            content={
                'scope': 'bounded classic PCAP, IPv4/TCP, cleartext HTTP/1 MP4/ZIP/unknown',
                'excludes': ['TLS decryption', 'UDP/QUIC', 'large_transfer size classification'],
            },
        ),
        'r3-cap-steer-http1-post-v1': ContractRecord(
            role='capability',
            function_id='business-steering',
            implementation_ref=_ref('business-steering', 'implementation_ref', 'r3-steer-01'),
            content={
                'scope': 'bounded HTTP/1 POST dual-gated (business credential + real content) core/edge steering',
                'excludes': ['arbitrary transparent TCP steering', 'HTTPS decryption'],
            },
        ),
        'r3-cap-video-mp4-320x180-v1': ContractRecord(
            role='capability',
            function_id='edge-video-processing',
            implementation_ref=_ref('edge-video-processing', 'implementation_ref', 'r3-video-03'),
            content={
                'scope': 'bounded MP4 single H.264 track scaled to 320x180 preserving FPS/duration and AAC audio',
                'excludes': ['live streaming transcode', 'arbitrary codec/container'],
            },
        ),
        'r3-cap-assure-dl-bandwidth-v1': ContractRecord(
            role='capability',
            function_id='native-assurance',
            implementation_ref=_ref('native-assurance', 'implementation_ref', 'r3-assure-01'),
            content={
                'scope': '192.168.244.128 to registered PDU IPv4 downlink explicit bandwidth via PCF->SMF->PFCP->UPF',
                'shared_root_capacity_mbps': 10.0,
                'one_service_per_pdu_session': True,
                'update_mode': 'delete_then_create',
                'excludes': ['uplink GBR', 'strict latency SLA', 'packet loss SLA', 'in-place PATCH'],
            },
        ),
    }

    functions = (
        FunctionCatalogEntry(
            id='traffic-identification',
            kind='identify',
            requires=(),
            allowed_nodes=('lhm-virtual-machine',),
            preferred_node='lhm-virtual-machine',
            implementation_ref=_ref('traffic-identification', 'implementation_ref', 'r3-identify-03'),
            input_contract_ref='r3-identify-request-v1',
            output_contract_ref='r3-identify-result-v1',
            configuration_contract_ref=_ref('traffic-identification', 'configuration_ref', 'r3-identify-profile-v1'),
            capabilities=(
                CapabilityEntry(
                    id='http1_content_classification',
                    support_status='verified_supported',
                    contract_ref='r3-cap-identify-http1-v1',
                    evidence_refs=(
                        'results/20261125-r3-function-instances/identify-contract-audit.json',
                        'results/20261125-r3-function-instances/identify-live-attempt-05-status.json',
                    ),
                    limitations=('Cleartext HTTP/1 MP4/ZIP/unknown only; encrypted traffic remains unknown.',),
                ),
                CapabilityEntry(
                    id='encrypted_traffic_classification',
                    support_status='unsupported',
                    contract_ref=None,
                    evidence_refs=(),
                    limitations=('Encrypted payloads are not decrypted and remain unknown.',),
                ),
            ),
        ),
        FunctionCatalogEntry(
            id='business-steering',
            kind='steer',
            requires=('identify',),
            allowed_nodes=('lhm-virtual-machine',),
            preferred_node='lhm-virtual-machine',
            implementation_ref=_ref('business-steering', 'implementation_ref', 'r3-steer-01'),
            input_contract_ref='r3-steer-request-v1',
            output_contract_ref='r3-steer-result-v1',
            configuration_contract_ref=_ref('business-steering', 'configuration_ref', 'r3-steer-profile-v1'),
            capabilities=(
                CapabilityEntry(
                    id='http1_post_core_edge_steering',
                    support_status='verified_supported',
                    contract_ref='r3-cap-steer-http1-post-v1',
                    evidence_refs=(
                        'results/20261125-r3-function-instances/steer-contract-audit.json',
                        'results/20261125-r3-function-instances/steer-live-attempt-03-analysis.json',
                    ),
                    limitations=('Applies to new bounded HTTP/1 POST requests; existing connections keep prior snapshot.',),
                ),
            ),
        ),
        FunctionCatalogEntry(
            id='edge-video-processing',
            kind='video_process',
            requires=('identify', 'steer'),
            allowed_nodes=('ran-test',),
            preferred_node='ran-test',
            implementation_ref=_ref('edge-video-processing', 'implementation_ref', 'r3-video-03'),
            input_contract_ref='r3-video-process-request-v1',
            output_contract_ref='r3-video-process-result-v1',
            configuration_contract_ref=_ref('edge-video-processing', 'configuration_ref', 'r3-video-profile-v1'),
            capabilities=(
                CapabilityEntry(
                    id='mp4_h264_320x180_aac_preserve',
                    support_status='verified_supported',
                    contract_ref='r3-cap-video-mp4-320x180-v1',
                    evidence_refs=(
                        'results/20261125-r3-function-instances/video-contract-audit.json',
                        'results/20261125-r3-function-instances/video-live-01/summary.json',
                    ),
                    limitations=('Bounded MP4 files serialized on 1 logical CPU, 512 MiB RAM on VM3.',),
                ),
            ),
        ),
        FunctionCatalogEntry(
            id='native-assurance',
            kind='assure',
            requires=('identify', 'steer'),
            allowed_nodes=('lhm-virtual-machine',),
            preferred_node='lhm-virtual-machine',
            implementation_ref=_ref('native-assurance', 'implementation_ref', 'r3-assure-01'),
            input_contract_ref='r3-assure-request-v1',
            output_contract_ref='r3-assure-result-v1',
            configuration_contract_ref=_ref('native-assurance', 'configuration_ref', 'r3-assure-profile-v1'),
            capabilities=(
                CapabilityEntry(
                    id='downlink_bandwidth_native_qos',
                    support_status='verified_supported',
                    contract_ref='r3-cap-assure-dl-bandwidth-v1',
                    evidence_refs=(
                        'results/20261125-r3-function-instances/assure-contract-audit-04.json',
                        'results/20261125-r3-function-instances/assure-live-04/summary.json',
                    ),
                    limitations=(
                        'Downlink IPv4 only; 10 Mbps shared root capacity; max 1 registered service per PDU session.',
                        'Max-only downlink targets reserve budget equal to effective max_mbps under current PCF VIDEO mapping.',
                    ),
                ),
                CapabilityEntry(
                    id='uplink_bandwidth_native_qos',
                    support_status='unsupported',
                    contract_ref=None,
                    evidence_refs=(),
                    limitations=('Uplink native GBR/MBR is not verified on current OAI UPF baseline.',),
                ),
                CapabilityEntry(
                    id='strict_latency_sla',
                    support_status='unverified',
                    contract_ref=None,
                    evidence_refs=(),
                    limitations=('End-to-end 5QI/PDB latency SLA contract is not yet established.',),
                ),
                CapabilityEntry(
                    id='packet_loss_sla',
                    support_status='unverified',
                    contract_ref=None,
                    evidence_refs=(),
                    limitations=('Packet loss SLA enforcement is not yet verified.',),
                ),
            ),
        ),
    )

    body = {
        'version': 'r3-function-catalog-v1',
        'route': 'R3',
        'functions': [f.model_dump(mode='json') for f in functions],
        'contracts': {k: v.model_dump(mode='json') for k, v in contracts.items()},
    }
    return FunctionCatalog(
        ref=make_ref('r3-catalog', body),
        functions=functions,
        contracts=contracts,
        unresolved=(
            'End-to-end two-gate formal QoS acceptance and containerization of video/steer remain pending.',
        ),
        limitations=(
            'Single shared 3-node testbed; only one active traffic/mutation window at a time.',
            'Native QoS shared downlink root capacity is 10 Mbps across both UEs.',
        ),
    )
