"""基于标准 kubeconfig 的 R3 业务功能 K8s 运行时驱动与节点时延选点。

职责边界：
- 运行态完全通过标准 Kubernetes API（kubeconfig）感知节点、管理 Pod 按需启停与跨节点迁移，
  不依赖任何宿主机 SSH 别名或本地路径。
- 镜像构建与离线分发仍由交付层（infra/containers/build.py）负责。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import socket
import statistics
import time
from typing import Any

from ..runtime.configuration import runtime_configuration

DEFAULT_KUBECONFIG = Path(os.environ.get('KUBECONFIG') or runtime_configuration().local_path('kubeconfig'))
R3_FUNCTIONS_NAMESPACE = 'r3-functions'

# R3 三类动态业务功能的标准 K8s Deployment/Service 映射
FUNCTION_DEPLOYMENTS: dict[str, dict[str, Any]] = {
    'identify': {
        'function_id': 'traffic-identification',
        'deployment': 'r3-identify',
        'service': 'r3-identify',
        'control_node_port': 30775,
        'cpu_request_m': 100,
        'mem_request_mi': 64,
        'cpu_limit_m': 500,
        'mem_limit_mi': 256,
    },
    'steer': {
        'function_id': 'business-steering',
        'deployment': 'r3-steer',
        'service': 'r3-steer',
        'control_node_port': 30777,
        'data_node_port': 30774,
        'cpu_request_m': 100,
        'mem_request_mi': 64,
        'cpu_limit_m': 500,
        'mem_limit_mi': 256,
    },
    'video_process': {
        'function_id': 'edge-video-processing',
        'deployment': 'r3-video',
        'service': 'r3-video',
        'control_node_port': 30781,
        'data_node_port': 30782,
        'cpu_request_m': 250,
        'mem_request_mi': 128,
        'cpu_limit_m': 1000,
        'mem_limit_mi': 512,
    },
}


def parse_cpu_millicores(raw: str | int | None) -> int:
    """将 K8s CPU 配额字符串（如 '250m'、'2'）解析为毫核（millicores）。"""
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw * 1000
    text = str(raw).strip()
    if not text:
        return 0
    if text.endswith('m'):
        return int(float(text[:-1]))
    if text.endswith('n'):
        return int(float(text[:-1]) / 1_000_000)
    return int(round(float(text) * 1000))


def parse_memory_mib(raw: str | int | None) -> float:
    """将 K8s 内存配额字符串（如 '128Mi'、'4096Ki'、'1Gi'）解析为 MiB。"""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw) / (1024 * 1024)
    text = str(raw).strip()
    if not text:
        return 0.0
    units = {
        'Ki': 1.0 / 1024,
        'Mi': 1.0,
        'Gi': 1024.0,
        'Ti': 1024.0 * 1024.0,
        'K': 1000.0 / (1024 * 1024),
        'M': 1_000_000.0 / (1024 * 1024),
        'G': 1_000_000_000.0 / (1024 * 1024),
    }
    for suffix, factor in units.items():
        if text.endswith(suffix):
            return round(float(text[:-len(suffix)]) * factor, 2)
    return round(float(text) / (1024 * 1024), 2)


@dataclass(frozen=True)
class NodeMetrics:
    name: str
    internal_ip: str
    ready: bool
    allocatable_cpu_m: int
    allocatable_mem_mi: float
    requested_cpu_m: int
    requested_mem_mi: float
    cpu_request_ratio: float
    mem_request_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FunctionPodStatus:
    kind: str
    deployment: str
    pod_name: str | None
    node_name: str | None
    pod_ip: str | None
    phase: str
    ready: bool
    replicas_desired: int
    replicas_ready: int
    cpu_request_m: int
    mem_request_mi: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NodeLatencyProbe:
    node_name: str
    ip: str
    port: int
    rtt_ms: float | None
    reachable: bool
    samples_ms: tuple[float, ...]
    injected_delay_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlacementDecision:
    kind: str
    selected_node: str
    action_plan: str  # reuse | scale_up | migrate
    reason: str
    candidates: tuple[NodeLatencyProbe, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data['candidates'] = [c.to_dict() for c in self.candidates]
        return data


@dataclass(frozen=True)
class LifecycleActionResult:
    kind: str
    deployment: str
    action: str  # reused | scaled_up | migrated | scaled_down
    previous_node: str | None
    target_node: str | None
    previous_replicas: int
    target_replicas: int
    pod_ip: str | None
    ready: bool
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tcp_probe_rtt_ms(ip: str, port: int, *, samples: int = 3, timeout_s: float = 1.5) -> tuple[bool, tuple[float, ...]]:
    """使用标准 TCP 握手测量到目标节点的网络 RTT（毫秒），不依赖 ICMP 权限或 SSH。"""
    measured: list[float] = []
    for _ in range(max(1, samples)):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((ip, port), timeout=timeout_s):
                measured.append(round((time.perf_counter() - t0) * 1000.0, 3))
        except OSError:
            continue
    return (len(measured) > 0), tuple(measured)


class K8sRuntimeDriver:
    """基于 kubeconfig 的标准 Kubernetes 集群感知与 R3 功能按需生命周期驱动。"""

    def __init__(
        self,
        kubeconfig_path: str | Path | None = None,
        *,
        namespace: str = R3_FUNCTIONS_NAMESPACE,
        core_api: Any | None = None,
        apps_api: Any | None = None,
    ) -> None:
        self.namespace = namespace
        if core_api is not None and apps_api is not None:
            self._core = core_api
            self._apps = apps_api
            self.kubeconfig_path = str(kubeconfig_path or 'injected')
            return

        from kubernetes import client, config

        resolved = kubeconfig_path or os.environ.get('KUBECONFIG') or DEFAULT_KUBECONFIG
        self.kubeconfig_path = str(resolved)
        cfg = client.Configuration()
        config.load_kube_config(config_file=self.kubeconfig_path, client_configuration=cfg)
        cfg.proxy = None
        # 连接失败由上层报告；禁止客户端自动重试让观测查询长时间悬挂。
        cfg.retries = 0
        api_client = client.ApiClient(cfg)
        self._core = client.CoreV1Api(api_client)
        self._apps = client.AppsV1Api(api_client)

    def list_nodes(self) -> list[NodeMetrics]:
        """采集集群所有节点的健康状态、可分配配额及当前 Pod 资源请求占比。"""
        nodes = self._core.list_node().items
        pods = self._core.list_pod_for_all_namespaces().items

        req_cpu: dict[str, int] = {}
        req_mem: dict[str, float] = {}
        for pod in pods:
            phase = getattr(pod.status, 'phase', None)
            node_name = getattr(pod.spec, 'node_name', None)
            if not node_name or phase in ('Succeeded', 'Failed'):
                continue
            for c in getattr(pod.spec, 'containers', None) or ():
                reqs = getattr(getattr(c, 'resources', None), 'requests', None) or {}
                req_cpu[node_name] = req_cpu.get(node_name, 0) + parse_cpu_millicores(reqs.get('cpu'))
                req_mem[node_name] = req_mem.get(node_name, 0.0) + parse_memory_mib(reqs.get('memory'))

        result: list[NodeMetrics] = []
        for node in nodes:
            name = node.metadata.name
            ip = ''
            for addr in getattr(node.status, 'addresses', None) or ():
                if addr.type == 'InternalIP':
                    ip = addr.address
                    break
            ready = any(
                c.type == 'Ready' and c.status == 'True'
                for c in (getattr(node.status, 'conditions', None) or ())
            )
            alloc = getattr(node.status, 'allocatable', None) or {}
            alloc_cpu = parse_cpu_millicores(alloc.get('cpu'))
            alloc_mem = parse_memory_mib(alloc.get('memory'))
            used_cpu = req_cpu.get(name, 0)
            used_mem = round(req_mem.get(name, 0.0), 2)
            result.append(NodeMetrics(
                name=name,
                internal_ip=ip,
                ready=ready,
                allocatable_cpu_m=alloc_cpu,
                allocatable_mem_mi=alloc_mem,
                requested_cpu_m=used_cpu,
                requested_mem_mi=used_mem,
                cpu_request_ratio=round(used_cpu / alloc_cpu, 4) if alloc_cpu > 0 else 0.0,
                mem_request_ratio=round(used_mem / alloc_mem, 4) if alloc_mem > 0 else 0.0,
            ))
        return result

    def list_function_status(self) -> dict[str, FunctionPodStatus]:
        """采集 r3-functions 命名空间中三类业务功能的 Deployment 副本与运行 Pod 状态。"""
        deploys = {
            d.metadata.name: d
            for d in self._apps.list_namespaced_deployment(self.namespace, _request_timeout=(3, 8)).items
        }
        pods = self._core.list_namespaced_pod(self.namespace, _request_timeout=(3, 8)).items

        statuses: dict[str, FunctionPodStatus] = {}
        for kind, meta in FUNCTION_DEPLOYMENTS.items():
            dep_name = meta['deployment']
            dep = deploys.get(dep_name)
            desired = int(getattr(dep.spec, 'replicas', 0) or 0) if dep else 0
            ready_reps = int(getattr(dep.status, 'ready_replicas', 0) or 0) if dep else 0

            # 找到归属该 Deployment 且处于 Running 的活跃 Pod
            matched = [
                p for p in pods
                if (getattr(p.metadata, 'labels', None) or {}).get('app.kubernetes.io/name') == dep_name
                and getattr(p.metadata, 'deletion_timestamp', None) is None
                and getattr(p.status, 'phase', None) not in ('Succeeded', 'Failed')
            ]
            active_pod = None
            for p in matched:
                if any(c.type == 'Ready' and c.status == 'True' for c in (getattr(p.status, 'conditions', None) or ())):
                    active_pod = p
                    break
            if active_pod is None and matched:
                active_pod = matched[0]

            pod_ready = bool(
                active_pod
                and any(c.type == 'Ready' and c.status == 'True' for c in (getattr(active_pod.status, 'conditions', None) or ()))
            )
            statuses[kind] = FunctionPodStatus(
                kind=kind,
                deployment=dep_name,
                pod_name=active_pod.metadata.name if active_pod else None,
                node_name=getattr(active_pod.spec, 'node_name', None) if active_pod else None,
                pod_ip=getattr(active_pod.status, 'pod_ip', None) if active_pod else None,
                phase=getattr(active_pod.status, 'phase', 'ScaledToZero') if active_pod else 'ScaledToZero',
                ready=pod_ready,
                replicas_desired=desired,
                replicas_ready=ready_reps,
                cpu_request_m=meta['cpu_request_m'] if desired > 0 else 0,
                mem_request_mi=float(meta['mem_request_mi']) if desired > 0 else 0.0,
            )
        return statuses

    def measure_node_latencies(
        self,
        nodes: list[NodeMetrics],
        *,
        candidate_names: tuple[str, ...] | None = None,
        probe_port: int = 10250,
        samples: int = 3,
        timeout_s: float = 1.5,
        injected_delays_ms: dict[str, float] | None = None,
        ip_overrides: dict[str, str] | None = None,
        probe_fn: Any | None = None,
    ) -> list[NodeLatencyProbe]:
        """探测候选节点的网络 RTT（支持跨网段地址映射与可控人工时延注入）。"""
        delays = injected_delays_ms or {}
        overrides = ip_overrides or {}
        prober = probe_fn or _tcp_probe_rtt_ms
        probes: list[NodeLatencyProbe] = []
        for node in nodes:
            if candidate_names is not None and node.name not in candidate_names:
                continue
            target_ip = overrides.get(node.name) or node.internal_ip
            if not node.ready or not target_ip:
                probes.append(NodeLatencyProbe(node.name, target_ip, probe_port, None, False, (), 0.0))
                continue
            ok, raw_samples = prober(target_ip, probe_port, samples=samples, timeout_s=timeout_s)
            extra = float(delays.get(node.name, 0.0))
            eff_rtt = round(statistics.median(raw_samples) + extra, 3) if ok and raw_samples else None
            probes.append(NodeLatencyProbe(
                node_name=node.name,
                ip=target_ip,
                port=probe_port,
                rtt_ms=eff_rtt,
                reachable=ok,
                samples_ms=raw_samples,
                injected_delay_ms=extra,
            ))
        return probes

    def select_fastest_node(
        self,
        kind: str,
        nodes: list[NodeMetrics],
        latencies: list[NodeLatencyProbe],
        current_statuses: dict[str, FunctionPodStatus],
        *,
        max_cpu_ratio: float = 0.85,
    ) -> PlacementDecision:
        """基于节点时延与资源余量选出最快可用节点，并给出 reuse / scale_up / migrate 决策。"""
        if kind not in FUNCTION_DEPLOYMENTS:
            raise ValueError(f'Unsupported containerized function kind: {kind}')
        node_map = {n.name: n for n in nodes}
        eligible = [
            p for p in latencies
            if p.reachable
            and p.rtt_ms is not None
            and p.node_name in node_map
            and node_map[p.node_name].ready
            and node_map[p.node_name].cpu_request_ratio < max_cpu_ratio
        ]
        if not eligible:
            raise RuntimeError(f'No reachable healthy candidate node with CPU headroom for {kind}')

        eligible.sort(key=lambda p: (p.rtt_ms, node_map[p.node_name].cpu_request_ratio, p.node_name))
        best = eligible[0]
        cur = current_statuses.get(kind)

        if cur and cur.ready and cur.replicas_ready >= 1 and cur.node_name == best.node_name:
            action_plan = 'reuse'
            reason = f'节点 {best.node_name} 时延最优（{best.rtt_ms} ms）且 {kind} 已就绪，直接复用现有实例'
        elif not cur or cur.replicas_desired == 0 or cur.replicas_ready == 0:
            action_plan = 'scale_up'
            reason = f'节点 {best.node_name} 时延最优（{best.rtt_ms} ms）但当前无运行实例，触发按需拉起'
        else:
            action_plan = 'migrate'
            reason = (
                f'节点 {best.node_name}（{best.rtt_ms} ms）显著快于当前所在节点 {cur.node_name}，'
                f'触发跨节点迁移部署'
            )

        return PlacementDecision(
            kind=kind,
            selected_node=best.node_name,
            action_plan=action_plan,
            reason=reason,
            candidates=tuple(latencies),
        )

    def ensure_function_on_node(
        self,
        kind: str,
        target_node: str,
        *,
        timeout_s: float = 60.0,
        poll_interval_s: float = 0.5,
    ) -> LifecycleActionResult:
        """确保指定业务功能在目标节点上处于 Ready 状态（支持复用、冷启动拉起、跨节点迁移）。"""
        if kind not in FUNCTION_DEPLOYMENTS:
            raise ValueError(f'Unsupported containerized function kind: {kind}')
        t0 = time.monotonic()
        dep_name = FUNCTION_DEPLOYMENTS[kind]['deployment']
        before = self.list_function_status()[kind]

        if before.ready and before.replicas_ready >= 1 and before.node_name == target_node:
            return LifecycleActionResult(
                kind=kind,
                deployment=dep_name,
                action='reused',
                previous_node=before.node_name,
                target_node=target_node,
                previous_replicas=before.replicas_desired,
                target_replicas=1,
                pod_ip=before.pod_ip,
                ready=True,
                elapsed_s=round(time.monotonic() - t0, 3),
            )

        action = 'scaled_up' if before.replicas_desired == 0 else 'migrated'
        patch_body = {
            'spec': {
                'replicas': 1,
                'template': {
                    'spec': {
                        'nodeSelector': {
                            'kubernetes.io/hostname': target_node,
                        },
                    },
                },
            },
        }
        self._apps.patch_namespaced_deployment(name=dep_name, namespace=self.namespace, body=patch_body)

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cur = self.list_function_status()[kind]
            if cur.ready and cur.replicas_ready >= 1 and cur.node_name == target_node:
                return LifecycleActionResult(
                    kind=kind,
                    deployment=dep_name,
                    action=action,
                    previous_node=before.node_name,
                    target_node=target_node,
                    previous_replicas=before.replicas_desired,
                    target_replicas=1,
                    pod_ip=cur.pod_ip,
                    ready=True,
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            time.sleep(poll_interval_s)

        raise TimeoutError(f'Timed out waiting for {dep_name} to become Ready on {target_node}')

    def scale_function(
        self,
        kind: str,
        replicas: int,
        *,
        timeout_s: float = 45.0,
        poll_interval_s: float = 0.5,
    ) -> LifecycleActionResult:
        """按需扩缩容业务功能副本数（replicas=0 表示空闲回收释放资源）。"""
        if kind not in FUNCTION_DEPLOYMENTS:
            raise ValueError(f'Unsupported containerized function kind: {kind}')
        if replicas < 0:
            raise ValueError('replicas must be >= 0')
        t0 = time.monotonic()
        dep_name = FUNCTION_DEPLOYMENTS[kind]['deployment']
        before = self.list_function_status()[kind]

        self._apps.patch_namespaced_deployment(
            name=dep_name,
            namespace=self.namespace,
            body={'spec': {'replicas': replicas}},
        )

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cur = self.list_function_status()[kind]
            if replicas == 0 and cur.replicas_desired == 0 and cur.pod_name is None:
                return LifecycleActionResult(
                    kind=kind,
                    deployment=dep_name,
                    action='scaled_down',
                    previous_node=before.node_name,
                    target_node=None,
                    previous_replicas=before.replicas_desired,
                    target_replicas=0,
                    pod_ip=None,
                    ready=True,
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            if replicas > 0 and cur.replicas_ready >= replicas and cur.ready:
                return LifecycleActionResult(
                    kind=kind,
                    deployment=dep_name,
                    action='scaled_up',
                    previous_node=before.node_name,
                    target_node=cur.node_name,
                    previous_replicas=before.replicas_desired,
                    target_replicas=replicas,
                    pod_ip=cur.pod_ip,
                    ready=True,
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            time.sleep(poll_interval_s)

        raise TimeoutError(f'Timed out scaling {dep_name} to {replicas}')

    def snapshot_r3_resources(self) -> dict[str, Any]:
        """汇总当前 r3-functions 命名空间活跃业务 Pod 占用的 CPU/内存配额。"""
        statuses = self.list_function_status()
        active_kinds = [k for k, s in statuses.items() if s.replicas_desired > 0]
        total_cpu_req = sum(FUNCTION_DEPLOYMENTS[k]['cpu_request_m'] for k in active_kinds)
        total_mem_req = sum(FUNCTION_DEPLOYMENTS[k]['mem_request_mi'] for k in active_kinds)
        total_cpu_lim = sum(FUNCTION_DEPLOYMENTS[k]['cpu_limit_m'] for k in active_kinds)
        total_mem_lim = sum(FUNCTION_DEPLOYMENTS[k]['mem_limit_mi'] for k in active_kinds)
        return {
            'active_functions': active_kinds,
            'active_count': len(active_kinds),
            'cpu_request_m': total_cpu_req,
            'mem_request_mi': total_mem_req,
            'cpu_limit_m': total_cpu_lim,
            'mem_limit_mi': total_mem_lim,
            'details': {k: s.to_dict() for k, s in statuses.items()},
        }

    def submit_function_placements(self, placements: dict[str, str]) -> dict[str, dict[str, Any]]:
        """阶段 ③ 下发：核对动态容器现状，仅向 K8s API 提交扩缩容/选点 PATCH 指令，不阻塞等待 Pod 启动。"""
        before_map = self.list_function_status()
        dispatched: dict[str, dict[str, Any]] = {}
        for kind, target_node in placements.items():
            if kind not in FUNCTION_DEPLOYMENTS:
                continue
            dep_name = FUNCTION_DEPLOYMENTS[kind]['deployment']
            before = before_map[kind]
            if before.ready and before.replicas_ready >= 1 and before.node_name == target_node:
                dispatched[kind] = {
                    'kind': kind,
                    'deployment': dep_name,
                    'action': 'reused',
                    'previous_node': before.node_name,
                    'target_node': target_node,
                    'previous_replicas': before.replicas_desired,
                    'pod_ip': before.pod_ip,
                    'pod_name': before.pod_name,
                    'patched': False,
                }
                continue
            action = 'scaled_up' if before.replicas_desired == 0 else ('migrated' if before.node_name and before.node_name != target_node else 'scaled_up')
            patch_body = {
                'spec': {
                    'replicas': 1,
                    'template': {
                        'spec': {
                            'nodeSelector': {
                                'kubernetes.io/hostname': target_node,
                            },
                        },
                    },
                },
            }
            self._apps.patch_namespaced_deployment(name=dep_name, namespace=self.namespace, body=patch_body)
            dispatched[kind] = {
                'kind': kind,
                'deployment': dep_name,
                'action': action,
                'previous_node': before.node_name,
                'target_node': target_node,
                'previous_replicas': before.replicas_desired,
                'pod_ip': None,
                'pod_name': None,
                'patched': True,
            }
        return dispatched

    def await_function_placements(
        self,
        dispatched: dict[str, dict[str, Any]],
        *,
        timeout_s: float = 60.0,
        poll_interval_s: float = 0.35,
    ) -> list[LifecycleActionResult]:
        """阶段 ④ 拉镜像或复用：等待已下发容器从 0 拉起至 Ready（冷启动），或确认既有实例可复用（热复用）。"""
        if not dispatched:
            return []
        t0 = time.perf_counter()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cur_map = self.list_function_status()
            all_ok = True
            for kind, meta in dispatched.items():
                cur = cur_map.get(kind)
                if not (cur and cur.ready and cur.replicas_ready >= 1 and cur.node_name == meta['target_node']):
                    all_ok = False
                    break
            if all_ok:
                elapsed_s = round(time.perf_counter() - t0, 4)
                return [
                    LifecycleActionResult(
                        kind=kind,
                        deployment=meta['deployment'],
                        action=meta['action'],
                        previous_node=meta['previous_node'],
                        target_node=meta['target_node'],
                        previous_replicas=meta['previous_replicas'],
                        target_replicas=1,
                        pod_ip=cur_map[kind].pod_ip,
                        ready=True,
                        elapsed_s=elapsed_s,
                    )
                    for kind, meta in dispatched.items()
                ]
            time.sleep(poll_interval_s)
        raise TimeoutError(f'Timed out waiting for K8s functions to become Ready: {list(dispatched)}')

    def scale_all_functions(
        self,
        replicas: int = 0,
        *,
        timeout_s: float = 45.0,
        poll_interval_s: float = 0.35,
    ) -> list[LifecycleActionResult]:
        """有序撤场归零：批量将 r3-functions 下动态容器缩容回 0 副本休眠态并等待旧 Pod 退出。"""
        t0 = time.perf_counter()
        before_map = self.list_function_status()
        to_scale = [k for k, st in before_map.items() if st.replicas_desired != replicas or (replicas == 0 and st.pod_name is not None)]
        for kind in reversed(to_scale):
            dep_name = FUNCTION_DEPLOYMENTS[kind]['deployment']
            self._apps.patch_namespaced_deployment(
                name=dep_name,
                namespace=self.namespace,
                body={'spec': {'replicas': replicas}},
            )
        if not to_scale:
            return []
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cur_map = self.list_function_status()
            if replicas == 0 and all(cur_map[k].replicas_desired == 0 and cur_map[k].pod_name is None for k in to_scale):
                elapsed_s = round(time.perf_counter() - t0, 4)
                return [
                    LifecycleActionResult(
                        kind=k,
                        deployment=FUNCTION_DEPLOYMENTS[k]['deployment'],
                        action='scaled_down',
                        previous_node=before_map[k].node_name,
                        target_node=None,
                        previous_replicas=before_map[k].replicas_desired,
                        target_replicas=0,
                        pod_ip=None,
                        ready=True,
                        elapsed_s=elapsed_s,
                    )
                    for k in reversed(to_scale)
                ]
            time.sleep(poll_interval_s)
        raise TimeoutError(f'Timed out scaling down functions: {to_scale}')
