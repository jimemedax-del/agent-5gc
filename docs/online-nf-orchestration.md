# 网络功能在线编排第一版的方向调整与后续工作

> 更新于 2026-11-20，适用路线 R3。完整清理见第 5.3 节；第 5.4 节保留专项测试及恢复记录，并登记用户最新决定：采用已验证的 OAI 原生 QoS UPF 作为常驻开发底座。
> 本文集中维护本次方向调整的实施方案、工作安排、阶段产出与后续问题。路线版本与阶段状态的主记录见[研究路线](03-research-roadmap.md)。

## 1. 调整依据与文档关系

2026-11-16 的《第一版实施交接说明》明确了第一版范围、映射方式、两类示范业务及并行推进安排。2026-11-17 完成现场恢复和第一批 8 项冗余资源移除，随后扩大核查到历史运行环境、控制点和工具依赖，11-19 按完整清单实施清理并完成回归。研究决策对象和验收边界已有实质调整，本仓库登记为 R3。[本地交接说明](../tmp/第一版实施交接说明.md)

交接说明指定《网络功能在线编排系统第一版实施讨论稿》V0.2.3 为实施与改稿基准，当前状态为完整讨论稿。需求 V0.1 提供需求来源，对账材料说明已回答的问题，项目评审意见提供风险与建议，任务 2 摘录提供正式考核口径。

本轮已核读交接说明。V0.2.3、对账、评审、任务 2 摘录及需求 V0.1 原文仍待提供或定位。具体接口字段、校验细则、指标数值及 QoS 两关判据需对照原文确认。本文先落实交接说明已经明确的边界，并记录实施中需要确认的事项。

后续方向讨论、跨模块方案、实现进展和验收结论集中写入本文对应章节。既有模块文档提供历史能力、实现入口和证据，故障详情归入 `problem solve.md`，原始材料归入 `results/`。阶段状态统一更新到总路线。

## 2. 第一版目标与继承关系

第一版面向视频和大传输两类业务，在既有 Python Agent 上实现网络功能的选择、顺序、放置、实例下发、实际效果验证与恢复。

```text
业务需求与流量观测
→ 模型在约定格式和功能目录内生成结构化方案
→ 确定性校验
→ 受控 YAML 与执行适配
→ 功能实例及业务路径
→ 实际测量、反馈与恢复
```

| 继承基础 | R3 继续建设的能力 |
|---|---|
| 三节点 Kubernetes、5GC、当前 gtp5g UPF、UERANSIM 接入与会话 | 在现有底座上部署和编排业务功能 |
| core/edge 后端选择、受控带宽与优先级配置、事务和恢复 | 功能级选择、排序、放置及实例生命周期 |
| Python Agent、结构化合同、确定性校验、VM1 worker | 模型生成受目录约束的功能方案，执行层编译和下发 |
| 预设端口的分类、代理和引导实验 | 从流量本身识别两类示范业务，并形成可验证的功能链 |
| Session-AMBR 与历史 `tc` 对照、测量能力 | 原生 5G QoS 的专项验证及保障后端接入 |

过渡映射可以先为任务 2.2 提供输入，标准化院任务 2.1 正式成果到位后再按约定衔接。模型生成结果首先满足约定的结构与约束，全局最优作为后续研究问题。

原 R2 的独立留出、模型收益评估和入口融合等后续安排，结合 R3 的实际功能与验收任务重新排期。既有实验结论按其原有范围引用。

## 3. 功能目录与两条示范链

### 3.1 四类功能

| 功能 | 第一版职责 | 实现中需要明确的内容 |
|---|---|---|
| 流量识别 | 从流量本身区分视频和大传输，向后续处理提供可追溯的分类结果 | 引擎、特征、业务样本、识别结果与实例的绑定方式 |
| 业务引导 | 将已识别业务引导到结构化方案指定的路径或处理实例 | 引导接口、路径验证、与代理转发的职责边界 |
| 边缘视频处理 | 在视频链中执行可观察的实际视频处理，优先放置到 VM3 | 处理功能、输入输出、部署形态和效果证据 |
| 保障 | 提供保障接口，目标后端为原生 5G QoS | 关卡验证、能力反馈、策略执行与恢复 |

5GC、UPF 和接入承担底座职责。现有 Envoy 的端口分类、TCP proxy 和 upstream cluster 引导分别有对应的历史证据，R3 在这些职责基础上补齐真实流量识别与功能级编排。

需求语义映射处理用户的业务描述与目标，流量识别处理实际业务流。两者通过约定的结构化结果关联。具体数值、复用、占用及容量不足的精确规则在方案讨论后冻结。

### 3.2 示范链与编排证据

```text
视频业务
识别 → 引导到边缘 → 边缘视频处理 → 保障

大传输业务
识别 → 引导到合适路径 → 保障
```

视频链的部署清单包含边缘视频处理，大传输链的实例清单只包含识别、引导和保障。两类请求产生的功能选择、顺序或放置差异，需要同时体现在结构化方案、实际部署与流量证据中。

每次走通记录至少关联需求、识别结果、结构化方案、校验结果、部署实例、路径与处理效果、恢复结果。保障接口的接入和验证状态随结果如实记录，原生后端的接入时机见下一节。

## 4. 推进路线与并行关系

阶段编号用于实施导航，依赖关系按图和本节安排执行。各阶段状态以总路线表为准。

```mermaid
flowchart TB
    S1["R3.S1 现场核查与局部清理"]

    subgraph A["编排与 Agent 线"]
        S2["R3.S2 过渡映射与结构化合同<br/>预留保障接口"]
        S3["R3.S3 功能实现与执行适配<br/>识别、引导、边缘视频处理"]
        S4["R3.S4 两条差异化功能链走通<br/>实例、真实业务、恢复与验收"]
        S2 --> S3 --> S4
    end

    subgraph B["R3.S5 原生 QoS 验证线"]
        Q0["快照与恢复演练"]
        Q1["快照窗口切换 OAI eBPF/XDP UPF<br/>验证第一关"]
        Q2["验证第二关<br/>每个窗口结束恢复环境"]
        Q0 --> Q1
        Q1 -->|通过| Q2
    end

    S1 --> S2
    S1 --> Q0
    J["R3.S6 真实保障后端接入<br/>接口具备且第一关通过"]
    S2 -.->|接口具备| J
    Q1 -.->|第一关通过| J
    E["R3.S6 端到端原生保障验收"]
    J --> E
    Q2 -->|第二关通过| E
    S4 --> E
    T["任务级测量工具与口径准备<br/>2 分钟、利用率提升 10%"]
    S2 -.->|可并行准备| T
```

### 4.1 R3.S2 过渡映射与结构化合同

梳理四类功能的目录项、依赖、可部署位置及当前能力，形成输入输出合同草案。模型在目录和格式内生成方案，确定性逻辑检查方案与现场约束，再由受控执行层生成 YAML。

交付功能目录、结构化方案格式、校验规则草案和正反例。具体阈值及复用、占用、容量不足规则对照 V0.2.3 和讨论结论确认后冻结。

### 4.2 R3.S3 功能实现与执行适配

围绕两类真实业务样本完成识别技术提案与验证，确定引导接口和边缘视频处理实现，并接入已有执行、测量与恢复机制。S2 与 S3 可通过合同草案和能力反馈交叉迭代。

交付可独立验证的功能、受控部署输入、能力状态和效果证据。应用代码继续位于 `services/cnf_agent/`，底层执行适配复用 `scripts/` 与 `infra/` 中的已有逻辑。

### 4.3 R3.S4 两条功能链走通

在现有三节点和当前 UPF 上，将结构化方案连接到实例下发与真实业务。验收覆盖两条链的功能差异、顺序、放置、业务效果、失败处理及恢复，保障接口随这一过程预留。

### 4.4 R3.S5 原生 QoS 验证

该线与 S2—S4 并行开展准备和开发，同一张试验床同一时刻安排一类过流量工作。编排线的业务验收使用当前 UPF，QoS 专项使用独立实验窗口。

2026-11-20 用户进一步决定常驻采用已验证的 OAI UPF，接受当前样本中的少量异常用于后续开发，无缝切换暂缓。自该决定实施后，“当前 UPF/恢复基线”指下方登记的原生 QoS 开发底座；此前专项“测后恢复原 free5GC”的记录是历史操作。正式两关及端到端 SLA 的证据边界继续保留，Agent 保障接口的实现与联合验收另行推进。

虚拟机快照与恢复由用户在实际虚拟化平台中操作。正式换 UPF 前先完成一次快照—轻改—恢复演练，随后在快照窗口中切换 OAI eBPF/XDP UPF，依次验证关卡并恢复环境。每个窗口保存变更前后状态、验证结果和恢复证据，失败结果归档后再决定后续路径。

第一关、第二关的具体检查项与通过判据待核对 V0.2.3。控制面和接入的进一步选型依据验证结果评估。

### 4.5 R3.S6 保障接入与联合验收

保障接口具备且第一关通过后，即可接入真实后端并安排联调。端到端原生保障的完成结论需要第二关及实际联合验收证据支撑。联调与各线过流量实验按窗口排期。

保障能力的目标实现为原生 5G QoS，`tc` 继续承担对照和测量。交接说明将 2 分钟和利用率提升 10% 列为任务级正式考核指标，第一版先按功能链走通口径验收。测量工具可以先建设，正式指标的测量起止点、基线、负载和统计口径另行对齐，示范结果按已验证范围表述。

## 5. 已完成的准备与证据

2026-11-16—17 的现场核查和首批实际清理作为 R3.S1 的已有成果，原始元数据中的 R2 表明继承试验床来源。当时验收为三节点、34 个 Pod 就绪，UE1/UE2 会话为 `10.60.0.2/.1`。进一步核查形成第 5.2 节清单，11-19 的执行、收尾与更新后现场见第 5.3 节。

- 已实际移除 `mvp-lab` 临时故障演示 Pod、配置及整套演示配套环境，移除旧 M1 Envoy 闲置 ConfigMap，并保存恢复清单。默认生成的固定 Profile 使用精简清单，旧现场与旧快照具备兼容验证。
- 已梳理三套 Envoy 的 8 个运行时监听入口和 13 处整形执行位置，当时 Python Agent 的事务与预检依赖基础链、双 UE、C1/C2 及组合链。
- 已修复实网预检对历史累计重启的误拒绝，并修复组合代理重启后旧 LDS 文件的写入权限问题。代理受控重建一次，初始化命令在 root 所有文件上重放两次通过。
- 最终独立批次完成 16 次低负载 TCP 业务、32 条正确代理连接、严格收尾与原始证据复核。34 个 Pod 的稳定性比较以重启及代理恢复后的起点计算，旧快照真实恢复入口通过。自动检查 497 项，496 通过、1 项条件跳过。

原始证据、配置版本、代码哈希和恢复清单见[清理验收汇总](../results/20261116-onsite-inspection/resource-cleanup/summary.json)。现场技术记录见[CNF 模块](cnf-service-chain-orchestration.md)，故障与失败材料见[问题记录](../problem%20solve.md)。

此前出现的间歇丢包、秒级延迟和一次严格收尾失败已保留。后续阶段继续进行相应回归，长期稳定性结论仍需专项证据。真实流量识别、边缘视频处理、完整功能级编排及端到端原生保障仍需按 R3 建设和验收。

### 5.1 清理前资源关系与精简评估

2026-11-17 14:51（北京时间）只读实查确认 3 个节点、34 个 Pod 全部就绪。VM1 为 25 个，VM2 为 1 个，VM3 为 8 个。集群有 35 个 Service、9 条 NetworkPolicy 和 1 个 PVC。业务配置的 3 份 ConfigMap 均被运行工作负载引用，15 个实验 Service 均有 Ready 端点。三套 Envoy 的运行时配置合计有 8 个 Listener，组合链当前为 UE1→edge、UE2→core。两个 UE 的 iperf3 客户端均处于空闲。

![现有集群资源与连接关系](../results/20261117-cluster-resource-map/cluster-resource-map.png)

图中合并展示控制面内部网元和系统服务，实线表示已配置的业务连接，虚线表示管理与代码检查依赖。本次核查覆盖资源、配置、端点绑定和代理运行时，业务过流量结论引用上一批验收。采集原文、审计与图像来源见[本轮汇总](../results/20261117-cluster-resource-map/summary.json)。

| 实验环境 | 运行资源 | 现有用途与精简建议 |
|---|---|---|
| `cnf-lab`，3 Pod | 一个代理，以及 `cnf-m1-backend`、`cnf-m2-edge` 两个 iperf3 后端 | 保留了早期 core/edge 对照和固定 Profile 验证，列入解除依赖后的退役候选 |
| `cnf-multi-ue`，5 Pod | 一个代理和每个 UE 各自的 core/edge 后端，共四个后端 | 保留了独立双 UE 测试夹具，列入解除依赖后的退役候选。UE2 自身位于 `free5gc`，属于继续使用的接入资源 |
| `cnf-contention`、`cnf-contention-uplink`，各 1 Pod | 每个端点 Pod 内各有两套用户测试服务和 queue 容器 | 保留了 C1/C2 带宽控制对照和预检，列入解除依赖后的退役候选 |
| `cnf-agent-compose`，5 Pod | 一个动态代理及四个 core/edge 后端 | 可先承接现有 Agent 的开发与回归，随后按 R3 功能实现逐步替换测试端点 |

独立后端 Pod 共 10 个，分别来自基础链的 2 个、双 UE 夹具的 4 个、组合链的 4 个，均运行 iperf3。它们承担流量接收与路径、带宽测量，边缘视频处理仍需建设。

现有组合入口的 `inspect` 调用下行适配器预检，下行预检调用双 UE 夹具，双 UE 夹具再验证基础 `protected` Profile。状态观测还会读取 C2 上行端点。这些依赖分别位于 [组合运行时](../scripts/cnf-compose-runtime.py)、[现场适配器](../scripts/cnf-planner-live.py)、[下行夹具](../scripts/cnf-contention.py)和[双 UE 夹具](../scripts/cnf-multi-ue.py)。

后续建议先将 R3 所需的接入会话、功能实例和事务恢复检查从上述历史夹具中解耦，再备份并退役基础链 3 个、双 UE 夹具 5 个和 C1/C2 端点 2 个，共 10 个 Pod，同时回收各自的专用 Service、业务配置和策略。按当前资源计算，保留接入/核心网 16 个、系统服务 3 个和组合链 5 个，可形成 24 Pod 的过渡现场。实际迁移时记录保留与移除对象并执行业务及恢复回归，新增 R3 功能按需部署。该安排为精简提案，实施与验收结果在本节继续更新。

### 5.2 对照交接指南的完整清理清单

交接说明要求在线核查后完成局部清理，保住接入、会话和 Python Agent 主线，划清分类、代理、引导职责，并收住多处 `tc` 执行点。本次据此覆盖 30 类命名空间资源、集群级存储与权限引用、三台 VM 的服务和网络状态、VM1 Docker 环境、Agent/观测台代码依赖、远端 worker 及 Windows 本地入口。

此前将 R3.S1 整体记为完成过早。首批已移除的 8 项资源和通过的业务证据继续有效。以下为 11-17 的完整盘点和处理安排，11-19 已按本节实施，结果见第 5.3 节。逐对象名称、UID、自动回收对象和证据位置集中在[完整清理盘点](../results/20261117-cluster-resource-map/cleanup-inventory.json)。

#### 运行资源与配套对象

| 范围 | 已核实对象 | 处理安排与依赖 |
|---|---|---|
| 基础链 `cnf-lab` | Deployment/Service 各 3 个，名称均为 `cnf-m1-backend`、`cnf-m1-envoy`、`cnf-m2-edge`。业务 ConfigMap 为 `cnf-m2-envoy`。策略为 `cnf-backends-from-envoy`、`cnf-envoy-chain-and-dns` | 将基础 Profile 检查从 R3 主路径解耦，迁移观测台默认业务图与发流入口后整体退役。释放 NodePort 31201/31202 |
| 双 UE 夹具 `cnf-multi-ue` | Deployment/Service 各 5 个，名称为 `cnf-a-envoy`、`cnf-a-core-ue1`、`cnf-a-core-ue2`、`cnf-a-edge-ue1`、`cnf-a-edge-ue2`。ConfigMap 为 `cnf-a-envoy`。策略为 `cnf-a-backends`、`cnf-a-envoy` | 将 UE 身份、会话和接入检查独立出来，迁移发流映射后退役本命名空间。释放 NodePort 31301—31304。`free5gc/cnf-a-ue2` 的 UE2 Deployment 和配置继续承担接入职责 |
| 下行夹具 `cnf-contention` | Deployment、Service、NetworkPolicy 各 1 个，均名为 `cnf-c-endpoint` | 移除 Agent 主路径对 C1 环境和历史实验元数据的必需依赖，测试能力可按需作为对照工具使用。退役常驻端点，释放 NodePort 31401/31402 |
| 上行夹具 `cnf-contention-uplink` | Deployment、Service、NetworkPolicy 各 1 个，均名为 `cnf-c2-endpoint` | 将会话与恢复检查从 C2 端点中解耦，退役常驻端点，释放 NodePort 31403/31404 |
| 演示权限遗留 | `free5gc` 内另有 `mvp-reader` ServiceAccount、Role、RoleBinding 共 3 项。运行 Pod/控制器模板和现有项目代码均无引用，绑定仅指向同名账户 | 保存权限定义与引用核对结果后精确移除。这三项与此前已删除的 `mvp-lab` 内同名权限分别登记 |
| 组合链过渡资源 | `cnf-agent-compose` 中 `cnf-compose-envoy`、四个 `cnf-compose-{core,edge}-{ue1,ue2}` 后端及对应 Service，ConfigMap `cnf-compose-envoy`，策略 `compose-backends`、`compose-proxy` | 继续复用动态引导、执行、测量和恢复。四个 iperf3 后端随真实视频处理、大传输业务端点逐步替换，功能目录和实例清单按 R3 设计。NodePort 31601/31602 在迁移期间提供现有入口 |

前四行合计退役 10 个 Deployment、10 个 Service、2 个业务 ConfigMap、6 条 NetworkPolicy 和 4 个 Namespace，共 32 个主动管理对象，涉及 10 个运行 Pod。所属 ReplicaSet、Pod、Endpoints、EndpointSlice 和命名空间默认资源按所有者关系回收。`kube-root-ca.crt` 和默认 ServiceAccount 随命名空间生命周期管理。清单中另列上表 3 项演示权限。

#### 宿主机、旧 Docker 环境与存储

| 范围 | 已核实状态 | 处理安排 |
|---|---|---|
| VM1 旧 Docker 容器 | 共 20 个，全部停止。名称为 `gallant_merkle`、`hopeful_payne`、`ue2`、`ueransim`、`n3iwue`、`n3iwf`、`tngf`、`chf`、`amf`、`nef`、`udm`、`nssf`、`webui`、`smf`、`ausf`、`pcf`、`udr`、`nrf`、`mongodb`、`upf` | 归档旧 Compose 配置、必要日志和数据对应关系后，按容器 ID 移除。现有三节点业务运行在 k3s/containerd 中 |
| VM1 旧 Docker 网络 | `free5gc-compose_privnet`，网段 `10.100.200.0/24`，桥名 `br-free5gc`，当前网络端点为空 | 随旧容器退役，使用 Docker 网络管理入口回收网络及桥接资源，复核其关联规则 |
| VM1 Docker 卷和旧目录 | 22 个卷均挂接在已停止的旧容器定义中，包含 `free5gc-compose_dbdata` 及配置/证书匿名卷。旧绑定目录为 `/home/lhm/free5gc-lab/free5gc-compose/` | 先核对归档覆盖范围，再回收旧卷与可重建工作副本。历史订阅、证书和原始配置的归档与运行现场分别保存，卷内容及备份完整性仍待核实 |
| VM1 Docker 镜像 | 共 24 条镜像记录，包含旧 v4.2.1 镜像和当前使用过的 UPF 补丁、UERANSIM/iperf3、Envoy 镜像来源 | 核对固定 Digest、离线镜像归档与重建依赖后，逐 ID 回收已归档的旧镜像和构建缓存。当前 k3s/containerd 镜像及回滚所需镜像纳入保留清单 |
| VM1 宿主机测速服务 | `free5gc-iperf3.service` 正在运行且开机启用，监听 `192.168.244.128:5201`，由受控数据面测试脚本使用 | 改为测量窗口显式启停，将服务用途与容器业务端点一起登记。部署定义继续用于恢复和专项测试 |
| 空闲静态 PV | `free5gc-pv-mongo` 为 Available，目录 `/home/free5gc/mongo`，回收策略 Retain，由既有 Helm 声明管理。当前 MongoDB 使用另一已绑定动态 PV 和 `datadir-mongodb-0` PVC | 列入底座模板核对项，先确认旧目录的数据归属及 Chart/Profile 声明，再决定是否退役该空闲 PV。当前 MongoDB 已绑定卷、订阅和运行数据库纳入保留清单 |
| 历史控制器记录 | 共 93 个零副本 ReplicaSet，其中基础链 4 个、组合链 1 个、`free5gc` 88 个 | 退役命名空间的历史随所属控制器回收。继续使用的核心网和接入控制器保留回滚依据，数量由控制器历史保留策略管理 |

11-17 盘点时，13 处容器队列位置均为 `noqueue`，class/filter 为空，相关容器内 IFB 已撤销，三台 VM 的宿主机队列为默认类型。当时宿主机 `iptables-save` 需要 root，现有 SSH 账户的 `sudo -n` 要求交互凭据，因此规则核查列入实施项。11-19 已通过现有管理通路和临时只读核查任务补齐三台主机的规则检查，结果见第 5.3 节。k3s、Flannel、Service、Tailscale 与现有 UPF 转发分别按其所属组件维护。

#### Agent、观测台与本地工作目录

| 范围 | 清理或调整内容 | 涉及入口 |
|---|---|---|
| 嵌套预检 | 将接入、会话、工作负载身份、当前路由、队列所有权、锁和恢复检查提取为与实际运行实例对应的检查，解除组合入口对整套基础链、双 UE、C1/C2 现场及 2026-10-20 实验元数据的依赖 | `scripts/cnf-compose-runtime.py`、`cnf-planner-live.py`、`cnf-planner-policy.py`、`cnf-contention.py`、`cnf-contention-uplink.py`、`cnf-multi-ue.py`、`cnf-profile.py` |
| Envoy 职责与旧端口映射 | 现有监听端口提供实验分类，TCP proxy 提供转发，upstream cluster/放置提供引导。清理过渡期间明确这三项职责，R3 流量识别独立形成真实流量证据，再按实例和路径绑定引导 | 组合 fixture/runtime、`infra/cnfs/compose-experiment.json`、Agent 的 compose/online/feedback 合同、提示词与工具适配 |
| 多处 tc 执行 | 把基础链后端 TBF、C1 出口 HTB、C2 ingress/IFB、组合代理队列的执行位置和所有权集中登记。R3 常规编排以保障能力接口衔接，历史 tc 入口按对照/测量用途显式启用和恢复 | `cnf-m3.py`、`cnf-contention.py`、`cnf-contention-uplink.py`、`cnf-compose-runtime.py`、online/feedback 执行器 |
| 观测台拓扑与发流 | 当前总览默认指向 `cnf-lab`，发流只支持基础链、双 UE 两种环境。退役前将拓扑、采集、动态路由解析、发流目标和标签校验一起迁移到仍运行的实例 | `services/cluster_dashboard/collect.py`、`model.py`、`traffic.py`、`traffic_remote.py`、`web/app.js`、`web/traffic.js`、`web/index.html` |
| Worker 发布与旧操作 | VM1 存在 29 份内容寻址 release，85 个 Agent 操作均已有结果，14 个观测台任务均结束。本地历史会话引用其中 7 个不同 release | 核对全部会话和证据引用后归档可回收的代码副本、临时 inspection 和重复包。当前 worker 版本、旧操作回执、去重记录、失败证据和结果查询关系持续保留 |
| 本地残留状态 | 当前观测台 PID 46040 正常监听 8765。`agent/process.json` 记录 PID 69896，`demo-current.json` 记录 PID 103436，本轮均无对应存活进程。16443 转发和 kubectl-ai 当前按需启动 | 清除过期进程元数据和演示指针，保留正在运行的观测台、模型设置、实验 kubeconfig、SSH 配置及会话数据库 |
| 临时副本与构建目录 | Windows `.work/` 有 54 个 `cnf-*-negative-*` 目录，另有旧渲染、传输压缩包、构建和调试副本。VM1 `.work/` 也有对应历史包和构建目录 | 逐目录核对内容与证据引用后清理可重建临时副本，独有的原始数据先归档到 `results/`。历史源码、已跟踪文档、实验失败和正式证据继续按原入口维护 |

上述变化复用现有 `services/cnf_agent/`、Windows→VM1 worker 通路及其事务恢复机制。kubectl-ai 入口整合按后续实际需要评估。R3 新功能实现同步调整对应回归和合同版本，历史实验保留原判据与原结果。

#### 执行顺序与收尾条件

1. 保存对象、配置、代码版本、会话、路由和队列的清理前记录，核对旧 Docker 数据与证据归档。
2. 在现有代码中完成嵌套预检解耦、观测台默认拓扑和发流迁移、tc 控制点归属整理，验证现有 Python Agent 能继续执行、测量和恢复。
3. 移除 3 项孤立演示权限，按清单退役四个旧实验命名空间及其配套资源。旧 Docker 容器、网络、测速常驻服务和可回收副本按各自处理条件收敛。
4. 对两 UE 接入会话、现有 UPF 路径、Agent 工具、仍运行的 core/edge 路径、配置恢复、空闲队列与进程收尾做独立回归。同步实际资源清单、观测图和总路线状态。
5. 进入过渡映射及功能编排实现，同时准备快照演练和 QoS 验证窗口。组合链测试后端随真实功能到位逐步替换，QoS 换 UPF 按既定窗口与关卡执行。

24 Pod 是当时盘点提出的过渡规模，第一版最终规模由真实功能实例和业务端点决定。清理完成以依赖收敛、资源与入口一致、接入业务及 Agent 恢复回归通过为依据，执行结果见第 5.3 节。

### 5.3 2026-11-19 清理实施与验证结果

清理后现场为 3 个 Ready 节点、24 个 Ready Pod、25 个 Service、3 条 NetworkPolicy 和 1 个已绑定的 MongoDB 数据卷。UE1/UE2 地址为 `10.60.0.3/.4`，组合链生效路由为 UE1→edge、UE2→core。清理前两个 UE 的隧道探针均 5/5 丢包，受控重建两个 UE 后恢复，恢复期间其他 32 个 Pod 稳定，最终保留的 22 个非 UE Pod 从本次开始至收尾身份和重启数一致。故障与恢复过程见 [PS-010 §8](../problem%20solve.md#8-2026-11-19清理前再次出现会话在但业务不通)。

| 实施项 | 结果与证据 |
|---|---|
| 四套旧实验环境 | 已移除 `cnf-lab`、`cnf-multi-ue`、`cnf-contention`、`cnf-contention-uplink` 及配套资源，实际移除 10 个运行 Pod。退役前后其余 24 个 Pod 稳定。见[移除记录](../results/20261119-r3-cleanup/namespace-removal.json) |
| 演示权限与空闲 PV | 已移除 `free5gc/mvp-reader` 的账户、角色和绑定共 3 项，以及未绑定的 `free5gc-pv-mongo`。旧 PV 指向的目录实际缺席，当前 MongoDB 动态 PVC/PV 均 Bound。受控后处理器已过滤该旧 MicroK8s PV，实际 Helm 清单复核为 61→60 个资源，仅移除该 PV，重复处理一致。见[渲染验证](../results/20261119-r3-cleanup/post-render-verification.json) |
| 旧 Docker 环境 | 已移除 20 个停止容器、22 个卷、旧 Compose 网络和 20 个旧镜像。4 个镜像来源继续支持当前 Envoy、UE/iperf3 和补丁 UPF 的复建。镜像、卷、原配置及 18 份容器差异归档均有本地校验副本。见[备份目录](../results/20261119-r3-cleanup/remote-backups/)。另有[36 项 Kubernetes 对象恢复清单](../results/20261119-r3-cleanup/remote-backups/restore-retired-kubernetes.json)，已通过客户端校验 |
| 宿主机与队列 | VM1 测速服务已停用并取消自启，当前 inactive/disabled。三台宿主机已逐一读取规则，旧命名空间与旧 Docker 网络的相关规则缺席。剩余 5 处容器队列均无实验整形，临时核查 Pod 已回收。见[最终现场](../results/20261119-r3-cleanup/final-state.json)和[队列复核](../results/20261119-r3-cleanup/final-queues.json) |
| 版本、预检和工作副本 | 已归档 24 个旧 release、130 个旧 inspection、VM1 的 45 项旧工作副本、Windows 的 54 个负例目录及 33 项其他工作副本，另归档 11 项观测台旧演示、采集和调试副本。过期进程记录和演示指针已移出运行目录。VM2 旧构建目录及 VM3 旧实验目录也已归档。当前 9 个 release 对应历史会话、验收事务与本次版本，原操作回执及结果查询继续可用 |

新增[核心网与 UE 检查](../scripts/cnf-core-state.py)，将组合、在线调整和反馈执行器的锁、会话、资源、身份及恢复检查接到现有核心网与 UE。运行时已解除对四套旧实验环境的依赖，部署包同时解除对 2026-10-20 历史实验元数据的依赖。执行与恢复继续通过现有 Python Agent 和 VM1 worker。历史 E2/E3 的独立 C1 实验入口及原验收材料按其原范围维护，现有组合入口承接后续开发。

观测台默认展示 `cnf-agent-compose`，采集代理的实际生效路由，发流按每 UE 当前路由绑定 Service 和端点，启动前再次核对代理运行时。当前每 UE 同时一条流，双 UE 下载预设取代原四流预设。页面访问、两条路由、业务标签和无脚本异常均已实查，普通页面入口完成 10 秒混合发流，实际接收约 1.005/1.009 Mbps，任务正常结束。见[页面发流结果](../results/20261119-r3-cleanup/dashboard-traffic-result.json)。

同日按用户要求进一步限定当前观测台验收范围为页面和数据显示，5GC 智能体留待后续开发。实机浏览器复核总览、四种拓扑、资源清单、健康检查、流量页面与导览；3 节点、24 个就绪 Pod、2 条生效路由显示正确，详情展开、资源分类与筛选、自动更新、手动刷新、流量预设、历史结果和报告下载通过，未发现页面脚本报错。本次未新增发流任务。智能体诊断时发现其独立 16443 转发缺席；相关未完成源码调整已撤回，临时智能体与转发已停止，页面采集仍通过原 SSH 通路正常运行。此处页面验收结论不涵盖智能体能力。见[页面复查记录](../results/20261119-r3-cleanup/dashboard-recheck/page-acceptance.json)和同目录截图。

21:44（北京时间）开工条件复核：实时采集无错误，三节点无资源压力，24 个 Pod 就绪，11 项观测检查通过；两个 UE 均为已注册、PDU 会话激活状态，各自经 `uesimtun0` 到 VM1 的轻量探测均为 2 发 2 收。旧四套实验命名空间缺席，组合链两条路由解析正常。结合本节既有事务与恢复验收，当前具备进入 R3.S2 草案及相关实现准备的条件，无需再以全面清理、页面完善或 kubectl-ai 接入作为开工前置。该轻量复核不替代业务性能、长期稳定性及原生 QoS 专项验收；实施规则冻结前仍需对齐 V0.2.3。见[开工复核证据](../results/20261119-r3-cleanup/dashboard-recheck/development-readiness.json)。

组合入口完成 30 秒真实双 UE 事务，接收窗口分别约 4.768/4.768 Mbps，配置、路由和队列恢复及严格 5GC 复验通过，原始流量、代理、后端和 UPF 计数的独立审计通过。最终发布版本的预检通过，旧事务结果查询通过。自动检查共 500 项，499 通过、1 项条件跳过。初次默认临时数据库因 Windows C 盘无可用空间失败，本轮测试临时文件改放 E 盘。见[原始审计](../results/20261119-r3-cleanup/composition-raw-audit.json)及[测试结果](../results/20261119-r3-cleanup/unit-tests-final.log)。

当前四个组合链后端继续提供独立 core/edge 选择和测量，后续按 R3 实际功能逐步替换。核心网控制器历史由其回滚保留策略管理，当前订阅、MongoDB 数据卷、模型设置、SSH/kubeconfig、会话数据库和操作去重记录继续服务于运行及复核。原生保障的后端与验收按第 4 节关卡推进。

```mermaid
flowchart LR
    subgraph VM3["VM3 接入与边缘侧 · 5 Pod"]
        U1["UE1 · 10.60.0.3"]
        U2["UE2 · 10.60.0.4"]
        G["gNB"]
        E1["edge / UE1"]
        E2["edge / UE2"]
        U1 --> G
        U2 --> G
    end
    subgraph VM2["VM2 用户面 · 1 Pod"]
        U["当前 UPF"]
    end
    subgraph VM1["VM1 控制与业务入口 · 18 Pod"]
        C["控制网元、WebUI、MongoDB · 12"]
        S["系统服务 · 3"]
        P["组合代理 · 1"]
        C1["core / UE1"]
        C2["core / UE2"]
    end
    G -->|N3| U
    U -->|N6 · NodePort / Service| P
    P -->|UE1 当前路由| E1
    P -->|UE2 当前路由| C2
    P -. 可选目标 .-> C1
    P -. 可选目标 .-> E2
```

本批使用 `free5gc-3node-no-multus-v1` 和 `cnf-agent-compose-v1`，实际代码与配置变更由内容寻址 release 和文件哈希记录。15 项范围审计均通过，已核实清单内资源移除、依赖与入口迁移、备份完整性、接入业务和 Agent 恢复。汇总与逐项依据见[清理汇总](../results/20261119-r3-cleanup/summary.json)和[完成审计](../results/20261119-r3-cleanup/completion-audit.json)。

### 5.4 功能方案开发与原生 QoS 验证准备

2026-11-19 根据用户“并行推进 QoS 验证和开发”的要求，在现有 `services/cnf_agent/` 内推进两项实现。观测台智能体页面继续按前次要求暂缓。本节为开发记录；正式阶段状态统一见总路线。

#### 功能目录、模型方案与确定性校验

新增 `infra/cnfs/function-catalog.json`，标记为 R3 **草案**，只描述识别、业务引导、边缘视频处理和原生保障四类职责；实现选型、资源复用/占用、容量准入和指标阈值仍是未决项。既有端口分类与 `tc` 实验不会因此被登记为新的识别或原生保障能力。目录中的候选放置范围也属于草案，不能作为已批准的资源准入策略。

`functional_contracts.py`、`functional.py` 和 `prompts/functional_propose.txt` 接到现有 Agent 的模型提供器、SQLite 会话、预算、事件导出和 CLI。模型生成业务类型、功能选择、顺序和放置；确定性逻辑检查需求原话及归属、数值/单位/上下界、明确指标遗漏、需求/目录/观测绑定、有效期、目录和节点范围、视频处理差异及保障状态。校验器不会把错误方案静默改成固定链。当前合法结果为 `valid_draft`、`executable=False`；生成与校验草案不代表功能部署或业务效果通过。

```powershell
.work/cnf-agent/venv/Scripts/python.exe scripts/cnf-agent.py schema --scope functional
.work/cnf-agent/venv/Scripts/python.exe scripts/cnf-agent.py functional --message 'UE1 运行视频业务；UE2 运行大文件传输。先生成方案草案，不部署。'
```

实际使用既有 `deepseek-flash` 完成一次合成开发请求，生成视频四功能链及大传输三功能链，视频处理放在 `ran-test`，原生保障均为 `deferred`。模型一次调用，记录 5,069 token，未启动任何网络事务。该样例是开发验收，不是独立泛化或两条业务链的实网验收。方案、会话和原始事件见[模型开发证据](../results/20261119-r3-functional-development/model-proposal.json)及[事件](../results/20261119-r3-functional-development/model-proposal-events.jsonl)。

#### 功能合同与离线实例预览

本批在已有草案上补齐可审查的目录接口和实例预览。四个目录项均包含 `requires`、`inputs`、`outputs`、`configuration`、`acceptance` 和候选实现，目录依赖必须无环。字段职责如下；具体引擎、视频变换参数和部署资源仍属于提案。

| 功能 | 输入与输出职责 | 当前建议与实现边界 |
|---|---|---|
| 识别 | UE/业务流绑定、流量样本和识别配置 → 业务类别或 unknown、分类证据引用 | 先评估受控明文 HTTP 的内容结构证据，并与 nDPI 候选比较；不能依据端口或文件名直接判业务，无法识别时保留 unknown |
| 引导 | 流与分类证据、目标位置、就绪端点引用 → 路由绑定、生效配置和代理计数 | 扩展既有 Envoy/worker 事务，绑定识别结果，保存恢复引用；VM1 是引导适配器位置，不等于业务的 core/edge 目的位置 |
| 视频处理 | 输入视频、路由绑定和处理配置引用 → 处理后视频、输入输出元数据和效果证据 | FFmpeg/ffprobe 候选优先在 VM3 封装；实际变换和资源配置须对齐业务目标，本地候选证据见本节后文 |
| 保障 | UE 会话、原话中的指标、原生能力和关卡证据 → 延后/已绑定策略、映射及测量恢复证据 | 当前方案入口尚未消费原生能力证据，保持 deferred。VM1 表示控制适配器的位置，不新建 UPF，也不把保障画成视频处理之后的物理报文一跳 |

结构化合同由 `functional_contracts.py` 定义，可导出 JSON Schema：需求含业务标识、UE、业务类型、显式目的位置及四项可选指标，每个已知需求字段均附逐字来源；功能选择含目录 ID、适配器/处理实例候选节点、planned/deferred 状态与引导目的位置。视频引导必须到 edge，大传输方案不得含视频处理。指标未知时保持 null，不依据业务名称补默认 SLA。当前实现保守检查显式 UE 和常见指标表达，复杂否定、隐含归属或未覆盖的语言表达需要澄清，不构成通用语义准确率证明。

`preview_proposal()` 先重新校验原始需求、目录和观测绑定，再生成 `r3-functional-deployment-preview-draft-v1`：每项逻辑实例带业务归属、功能、节点、依赖、接口和待补配置；保留模型的选择，不静默修正错误方案。创建/复用、占用和容量策略仍标为未决，不凭空填 CPU/内存、镜像或副本。结果固定 `executable=false`、`native_guarantee_verified=false`，属于可审查的逻辑部署意图，尚不输出可下发的 Kubernetes YAML。拒绝或待澄清的方案不产生实例预览，新一轮失败也不保留旧预览冒充当前结果。

新增 `functional-check`，无需模型配置、SQLite 或集群连接即可校验保存的输入并输出报告。仓库提供视频、大传输和组合三份明确标注为 fixture 的合成输入。以下固定时间只用于重放该夹具，不用于证明当前集群新鲜度；`--at` 不允许用于 observed 输入。保存报告时使用 `--output <新文件>`，已有证据拒绝覆盖。

```powershell
python scripts/cnf-agent.py functional-check --input tests/fixtures/cnf-functional-video.json --at 2026-11-19T14:00:00+00:00
python scripts/cnf-agent.py functional-check --input tests/fixtures/cnf-functional-transfer.json --at 2026-11-19T14:00:00+00:00
python scripts/cnf-agent.py functional-check --input tests/fixtures/cnf-functional-paired.json --at 2026-11-19T14:00:00+00:00
python scripts/cnf-agent.py schema --scope functional-preview
```

真实模型入口增加 `--observation-file`（只接受 fixture，保留原采样时间）、`--preview-output` 与本次调用的 `--max-output-tokens`。不提供观测文件时仍沿用原来的只读观测台入口；本轮验证显式使用夹具，不访问 VM、集群或观测台。输出包含夹具标记和未决项，不能冒充现场部署。

三份离线输入分别生成 4、3、7 项逻辑实例，正反例检查覆盖选错功能/顺序/节点、视频引导到中心、大传输混入视频处理、漏用户、跨用户引用、指标遗漏与单位/上下界、绑定过期、非法保障激活和旧预览清理。真实 `deepseek-flash` 对带显式指标和位置的两 UE 合成请求生成两条差异化方案，通过确定性校验，保留最低 10 Mbps、最高 16 Mbps、时延上界 20 ms、丢包上界 0.5%；这些是合成输入，不是批准的 SLA 或已承诺的保障。首次试跑因原 4096 输出预算截断而失败，记录 6,893 token；独立的新会话以 8192 上限完成，记录 6,209 token。两次结果分别保留，没有覆盖失败，也没有进行网络事务。原始方案、实例预览、事件、Schema、离线报告与测试结果集中于[合同与预览证据](../results/20261119-r3-functional-development/contract-preview/)。旧模型记录继续作为原版本证据，目录内容变化通过哈希使旧提案不能直接按新目录视为通过。

最终自动检查共 544 项，543 通过、1 项因缺少 Linux Helm/Chart Git 条件跳过；三份正例和 14 个 CLI 反例的逐项交付审计通过，反例均没有产生实例预览，旧会话仍可读取。完整范围、文件哈希、模型两次用量及延后项见[本批交付审计](../results/20261119-r3-functional-development/contract-preview/completion-audit.json)，可用同目录 `verify-delivery.py` 离线复核。

#### 待对齐的规则与建议

| 待决项 | 当前建议及保留边界 |
|---|---|
| 引擎与视频处理目标 | 先对照已有候选样本/原型证据选明文内容识别和 FFmpeg 封装；明确支持的协议、内容范围与处理效果，再固定实现配置 |
| 实例复用与占用 | 预览先保持每业务的逻辑绑定；实际复用需证明参数兼容、业务隔离、引用归属和独立恢复，不能直接把逻辑实例数量当成 Pod 数 |
| 容量准入 | 后续以资源配置、现场可用量和当前占用计算；缺少配置或观测时不宣称容量足够，具体预留比例和阈值待对齐 |
| 数值与正式验收 | 使用原话中有来源的值，未给出的 SLA 保持未知；V0.2.3、任务 2.1 衔接和 QoS 两关口径仍需对齐后冻结 |

草案、接口框架与离线开发已可供审查。规则冻结和真实 YAML/执行适配继续按 R3.S2/S3 推进，保障后端按并行线的能力证据接入；本轮交付不改变 QoS 窗口，也不改观测台智能体页面。

#### 原生 QoS 实机条件与候选源码

`native_qos_collect.py` 通过现有 VM1/VM2 SSH 通路只读采集节点、工作负载、配置哈希、UE 会话、当前 UPF 和 BPF 条件，不输出 Secret、认证材料或完整业务配置。已实测三节点和 24 Pod 正常，两个 UE 注册/会话激活且空闲，当前原生开关为 0。VM2 的 BPF/BPF_SYSCALL/BPF_JIT/CGROUP_BPF/XDP_SOCKETS/DEBUG_INFO_BTF 为 `y`，BTF 与 bpftool 可用。这只说明可以继续准备，不证明候选 UPF 兼容或原生保障通过。见[实机基线](../results/20261119-r3-native-qos/baseline.json)。

候选来源核定为官方 `openairinterface/oai-cn5g-upf`，GitLab 官方镜像项目 5331，固定源码 `51aaa5086027e90c46ef250a1d93bb4c63d5a76c`，同时记录三个子模块提交。源码显示 N3/N6 使用各自的入口程序；当前单 CNI 接口不能直接套用示例的 `demo-n3/demo-n6`，接口适配仍需实现和验证。QER TC 代码根据 PFCP QER 的 MBR/GBR 创建 HTB 配置；其中无 GBR 时取 MBR 的 80% 的回退行为，不能被写成控制面显式下发了 GBR。后续原生验收需要 PFCP 字段、QER/BPF/队列映射与实际业务证据相互对应；此前直接配置 `tc` 的实验不承担该证明。

11-19 保存了官方 README、特性说明、配置、构建文件、相关控制与数据面源码及哈希。当时候选尚未构建或部署，见[候选核对记录](../results/20261119-r3-native-qos/candidate-review.json)。11-20 已实际构建并替换测试，见下文；正式两关判据仍未提供，不以本轮受控样例自行代替正式关卡验收。

#### 原生 QoS 替换与受控验证（2026-11-20）

用户明确要求修复候选、直接替换测试并给出实测结果。本轮在既有互斥窗口中工作，保存 UPF/SMF/接入 Deployment、UPF Service 及投射卷引用的 ConfigMap，完整备份仅保存在 VM1 的私有目录。未导出 Secret 或认证配置。快照来源仍为用户确认；恢复虚拟机快照的演练未执行，本次配置与业务恢复不计为该演练通过。

**构建与适配。** 固定 OAI 主仓库、三个子模块、八份第三方源码提交和 Ubuntu 官方 ECR 基础镜像，保留 TLS 验证。入口为 [`prepare-oai-upf-deps.py`](../scripts/prepare-oai-upf-deps.py)、[`prepare-oai-upf-source.py`](../scripts/prepare-oai-upf-source.py) 和 [`Dockerfile.oai-native-qos`](../infra/upf/Dockerfile.oai-native-qos)。源码归档强制 LF，拒绝不完整依赖缓存；补丁严格重放后的四个源码文件与实际编译输入哈希一致。最终试验镜像为 `docker.io/local/oai-upf@sha256:1d1ff235c2765c5cc7fb83e050f4ad97deeec003dc6c81505367a9258637dd53`。见[镜像与源码证据](../results/20261120-r3-native-qos-validation/final-image-provenance.json)。本轮固定了可执行镜像，并未证明以后从浮动系统软件源重建会得到同一个二进制 Digest。

候选的 N3/N4 继续使用 Pod 的 `eth0`，N6 使用 Pod 内 `upfn6 ↔ upfdata` veth，解封包经该命名空间的路由和 NAT 出网，反向回包进入 N6 XDP 后封装。采用显式 SKB XDP，修复跨节点 gNB 回程的 ARP 表键及无 QoS 元数据报文的误丢弃。原 Service 为 headless，换 Pod 后重新建立 SMF 关联和 UE 会话；没有验证保会话或无缝切换。未改宿主机 CNI、宿主机队列或 gtp5g 模块。

**原生控制路径。** 使用现有 PCF 的 N5 策略授权接口，明确提供 SUPI、当前 UE IP、DNN、切片与下行过滤条件，由 PCF 通知 SMF、SMF 下发 PFCP QER。正常请求已实际产生 QFI=2、DL GBR=6000/2000 kbps 和 MBR=8000/4000 kbps；[原始 PFCP](../results/20261120-r3-native-qos-validation/fix1-af-pfcp.pcap)及[字段解码](../results/20261120-r3-native-qos-validation/native-qer-wire.json)与原生队列映射相符。两条 TCP 下行初测实收约 7.42/3.73 Mbps，关闭 QoS 的基本转发对照约 20.09/20.13 Mbps。此处只证明互通与上限执行，竞争保底另行验证。

**共享调度边界。** 上游按虚拟网卡 10 Gbps 标称速率为每个会话建立父类，本轮补入可选 `OAI_QOS_TEST_CAPACITY_KBPS`，在 UPF 内建立统一测试链路和预留预算；非 GBR 流仅保留调度所需的最小非零权重，保障值取自真实 QER，不使用 80% MBR 作为 GBR。实验配置为总带宽 10 Mbps、两 UE 各请求 20 Mbps、两条专用流 MBR 均为 8 Mbps，依次观察无专用策略、GBR 6/2、GBR 2/6、撤回四种状态。按 UE 的队列由 UPF 自身随 PFCP 生成，实验脚本只调用策略接口和采集，不直接写各 UE 的 `tc` 速率。三个补丁及接口配置位于 [`infra/upf/`](../infra/upf/) 和 [`infra/patches/`](../infra/patches/)，这是经过本地修改的候选，不能宣传为原版上游已经具备全部保障能力。

**在线更新限制。** 部署版本 PCF 的媒体组件 PATCH 会返回 200，但旧 PCC 规则仍可留在 SMF；后续删除也不能完整撤掉此前遗留的规则。本轮将该路径记为失败，重新建立干净会话后，采用“撤销旧应用策略 → 确认原生 GBR 类消失 → 创建新策略”的受控替换方式。测试在各流量窗口之间替换策略，不宣称 PATCH 原地更新或连续业务无损切换。故障与测量口径问题见 [PS-016](../problem%20solve.md#ps-016oai-upf-与现有单-cni策略路径及测量工具的适配)。

**受控竞争结果。** 正式批 `competition-03` 四种状态各做 3 组并发测试，每组两个 UE 各有一个完整 15 秒 TCP 接收窗口，共 24 个接收结果。取消预热参数后，接收汇总的字节、秒数与全部分段闭合。平均实收如下，单位 Mbps：

| 状态 | UE1 | UE2 |
|---|---:|---:|
| 无专用 GBR 策略 | 4.649 | 4.649 |
| GBR 6/2，两流 MBR 均为 8 | 6.498 | 2.793 |
| 撤旧建新，GBR 2/6 | 2.797 | 6.506 |
| 撤销专用策略 | 4.651 | 4.653 |

每次受保障接收窗口均高于该样例请求的 6/2 Mbps；角色交换生效，撤回后旧原生 GBR 类消失、业务回到均分。PFCP QER 的 QFI、GBR、MBR、PDR 的 UE 地址与原生类速率和发送计数逐项对应。正式测试期间 Pod/容器身份和重启数稳定。独立审计全部通过，见[审计与范围](../results/20261120-r3-native-qos-validation/competition-03-audit.json)、[执行结果](../results/20261120-r3-native-qos-validation/competition-03/result.json)和[原始材料](../results/20261120-r3-native-qos-validation/competition-03/)。失败及诊断批保留，未并入正式成绩。

以上证明本地补丁候选在**双 UE、受控 10 Mbps 共享容量、TCP 下行**范围内可以执行控制面信令驱动的限速与带宽预留。尚未验证上行 GBR、无线调度、端到端时延/丢包 SLA、长期下界、任意用户规模或 PATCH 原地更新；未自行补造正式两关阈值，也未将保障后端自动开放给 Agent。维护辅助入口为 [`cnf-oai-upf-experiment.py`](../scripts/cnf-oai-upf-experiment.py)，正式测量和独立审计入口为 [`measure-oai-native-qos.py`](../scripts/measure-oai-native-qos.py)、[`audit-oai-native-qos.py`](../scripts/audit-oai-native-qos.py)。维护工具绑定本次窗口与私有备份，下一窗口须重新采集和备份，不得复用历史回滚数据。

**恢复与收尾。** 测完已还原原 free5GC UPF、SMF 配置和原工作负载规格，原生开关回到 0。5 份 Deployment、2 份 ConfigMap 和 UPF Service 与本轮备份逐项一致；与演练前基线的集群/节点身份、配置哈希、UPF 镜像和内核比较也一致。重新建立两个 UE 会话后，双 UE 上下行共 4 次 TCP 业务成功，实收下行各约 20.13 Mbps、上行各约 10.00 Mbps。临时导入 Pod、候选 ConfigMap、旧演练标记和本轮 3 个零副本候选 ReplicaSet 已删除，两个失败构建容器已回收；取消自有回滚守护并释放维护窗口及共享锁。候选镜像、固定源码及原始失败/成功材料保留作复建依据。最终三节点、24 Pod Ready，既有 Agent 组合入口只读预检通过，原 Envoy 路由和空闲队列正常，可恢复编排侧开发。见[配置恢复审计](../results/20261120-r3-native-qos-validation/original-restoration-audit.json)、[真实业务回归](../results/20261120-r3-native-qos-validation/original-business-regression.json)、[窗口关闭](../results/20261120-r3-native-qos-validation/window-closure.json)、[自有遗留清理](../results/20261120-r3-native-qos-validation/owned-runtime-cleanup.json)及[最终 Agent 预检](../results/20261120-r3-native-qos-validation/final-agent-inspect.json)。这仍是配置级还原，不能记为虚拟机快照恢复演练通过。

#### 模拟接入时延与原生排队验证（2026-11-20）

用户确认当前使用模拟接入后，继续在独立窗口测量拥塞下的往返体验。新增 [`cnf-oai-latency-window.py`](../scripts/cnf-oai-latency-window.py) 管理新鲜私有备份、共享锁、归属标记、独立回滚守护及原业务恢复；旧维护辅助入口增加 `--root`、`--marker` 和候选内部队列开关，后续窗口必须显式选择当次备份和归属，不复用旧回滚数据。

**测量合同。** 路径为模拟 UE → gNB → UPF → VM1 的临时 TCP 回显服务，服务直接位于 N6 外侧，绕过 Envoy 和视频处理。每次新建 TCP 连接，发送并核验 64 字节回显，使用 UE 本地单调时钟测量“连接 + 请求/响应”，单次截止时间 1 秒、闭环最多每秒 20 次、每窗 15 秒；超时会降低实际请求数，不按固定开放式到达率解释结果。同步测 56 字节 ICMP 回显，后两批每窗发送 150 次、间隔 0.1 秒。拥塞由两个既有代理路径各提供 20 Mbps 的 TCP 下行、持续 20 秒，在负载开始 2 秒后发起探测。空闲、无 GBR 拥塞、GBR 6/2、撤旧建新交换为 2/6、撤回五阶段各三轮，构成 30 个 UE 时延窗口及 24 个下行负载窗口。分位数用最近秩，只统计成功的完整 TCP 事务，失败次数单列；ICMP 未收回包与 TCP 超时分别报告，不直接等同业务数据包丢失率。

**发现与实现。** 原带宽候选在拥塞时仍出现大量近 1 秒请求和超时；6/2 配额下两 UE 成功请求 P99 约 984.50/986.36 ms，失败为 24/65、32/58。第一步由 UPF 根据 QER 类的创建/删除自动管理 `fq_codel` 叶队列，降到约 41.39/64.27 ms，但仍失败 8/748、19/535；队列流激活计数显示封装后的业务仍聚在同一隧道流。第二步在 UPF 原生 TC 分类器中，为当前生成的 IPv4/GTP-U/PDU 容器布局计算内层地址、协议和 TCP/UDP 端口的流哈希，保留 QER 的 GBR/MBR，改善同一 QoS Flow 内大小传输的排队。实现集中在 [`oai-upf-native-flow-queue.patch`](../infra/patches/oai-upf-native-flow-queue.patch)，叶队列由 `OAI_QOS_FLOW_FQ_CODEL=1` 开启。内层哈希仅覆盖本次支持的 IPv4 布局，不能外推到任意扩展头、IPv6、分片或上行。队列的内核默认 `target 5ms / interval 100ms` 是排队参数，不是获准的时延 SLA。

最终候选镜像为 `docker.io/local/oai-upf@sha256:8e8e5bd2f3bb3e022fec64443e36d2ab341e4cad614146cf6a39d3291c078fe9`，沿用固定 OAI 上游与依赖，四份补丁严格重放后的源码、实际编译输入、运行镜像的二进制和 BPF 对象哈希一致。采用已固定构建层增量编译；完整构建入口也包含新补丁，未声称浮动系统软件源支持位级复建。见[源码重放](../results/20261120-r3-native-qos-latency/inner-flow-source-replay.json)和[镜像来源核对](../results/20261120-r3-native-qos-latency/inner-flow-image-provenance.json)。

最终批次结果如下，UE1/UE2 分别列出；吞吐为各阶段三轮的大流接收均值，小请求的有效报文已逐条核验。

| 阶段 | 成功 TCP 请求 P99（ms，UE1/UE2） | TCP 失败/发起（UE1；UE2） | ICMP 未收回包（各发 450，UE1/UE2） | 大流实收（Mbps，UE1/UE2） |
|---|---|---|---|---|
| 空闲 | 4.26 / 4.01 | 0/900；0/900 | 0 / 0 | — |
| 拥塞、无 GBR | 14.91 / 12.21 | 0/900；0/900 | 0 / 0 | 4.549 / 4.551 |
| GBR 6/2 | 14.15 / 14.72 | 0/900；3/843 | 0 / 2 | 6.402 / 2.705 |
| GBR 2/6 | 15.97 / 13.11 | 0/900；0/900 | 4 / 0 | 2.695 / 6.387 |
| 撤回 GBR、保持拥塞 | 13.51 / 13.63 | 0/900；0/900 | 0 / 0 | 4.549 / 4.552 |

8,943 次小请求中 8,940 次成功，3 次为 UE2 在 6/2 阶段第二轮的连接超时；4,500 次 ICMP 探测有 6 个回包未收到。残余异常的具体触发点尚未归因，不能据此承诺零丢包或固定时延上界。12 个有 GBR 的大流接收窗口全部达到请求的 6/2 Mbps，角色交换、原生类计数及撤回成立，叶队列随 QER 类清理。正式批初末 Pod/容器身份与重启数相同。独立审计的 12 项测量完整性检查通过，验证的是数据与执行效果，**不表示所有请求成功或时延保障通过**。工具为 [`measure-oai-qos-latency.py`](../scripts/measure-oai-qos-latency.py)、静态 [`qos-latency-client.c`](../scripts/qos-latency-client.c) 和 [`audit-oai-qos-latency.py`](../scripts/audit-oai-qos-latency.py)；见[最终审计](../results/20261120-r3-native-qos-latency/run-03-final-audit.json)及[原始数据](../results/20261120-r3-native-qos-latency/run-03/)。

前两批数据、初版审计拒绝及修正后的重审均保留。首批 `ping -c/-w` 的语义造成实际发送数超过 count 参数，审计按真实发/收值对账；后续改为固定发送数。QFI 随策略撤旧建新递增、拥塞时接收端排空可能超过 25 秒、叶队列在类输出中增加 `leaf` 字段，初版审计的错误假设已纠正，未改写原始结果。TCP 字节/时长/速率仍逐窗核对。计时器用人为 50 ms 等待、错误回显和 1 秒截止时间验证；独立副本篡改成功回包字节数能被审计拒绝。测量语义与残余问题详情归入 [PS-016](../problem%20solve.md#ps-016oai-upf-与现有单-cni策略路径及测量工具的适配)。

本轮证明当前模拟路径上，UPF 内部排队管理与内层分流能显著改善观测到的拥塞响应，同时保留已测的原生下行带宽预留。改善也出现在无 GBR 阶段，不能全部归因于 GBR 信令本身。尚未建立由时延目标到 5QI/PDB、准入和资源调度的完整执行与验收合同；真实无线、单向时延、实际视频处理全路径和长期/规模保证未验证。后续先补残余连接超时的细粒度报文与队列关联，再按明确目标补真实业务路径测量；PATCH 原地更新、正式两关和快照恢复演练继续保持未通过/未验证状态，保障后端仍不自动向 Agent 开放。

**本轮恢复。** 三个独立窗口分别使用新鲜备份并已关闭，最终 5 份 Deployment、2 份 ConfigMap 和 UPF Service 与备份一致，原 UPF 镜像、内核、配置哈希及原生开关 0 已核对。双 UE 下行各约 20.27 Mbps，上行发送字节全部送达；上行代理接收汇总包含额外结束等待，本轮只据此验证完整送达，不作为稳态吞吐基准。最终 3 节点、24 Pod Ready，除受控重建的 UPF/SMF/双 UE 外，其余 20 个 Pod 身份和重启数一致。原 Agent 只读预检、UE1→edge / UE2→core 路由及空闲队列正常；临时导入 Pod、候选 ConfigMap、当次候选 ReplicaSet、回显服务、UE 测量程序和自有守护均已清理，共享锁可用。固定源码、镜像和原始数据继续保留。见[恢复对账](../results/20261120-r3-native-qos-latency/restoration-audit.json)、[最终回归](../results/20261120-r3-native-qos-latency/final-restoration-verification.json)、[运行残留复查](../results/20261120-r3-native-qos-latency/final-runtime-cleanup.json)及[汇总](../results/20261120-r3-native-qos-latency/summary.json)。这是配置级恢复，虚拟机快照恢复演练仍未验证。

#### 原生 QoS 常驻开发底座（2026-11-20）

**采用决定。** 用户明确表示前次 3 次超时可接受，要求直接更换到现有 QoS UPF，并以此作为后续开发基础，无需先实现无缝切换。本次按工程开发采用执行：保留异常原始记录，不把用户接受改写为“已经证明是测量误差”，不把未提供阈值的正式两关或无线/固定时延 SLA 登记为通过。研究目标和四类功能范围保持 R3；阶段当前状态统一见总路线。本节是当前运行基线，取代前文早期窗口“测试后默认恢复原 UPF”的运行安排。

**常驻配置。** 当前仍只有一个运行 UPF，Deployment/Service 名称及 VM2 放置保留，镜像固定为前次最终候选 `docker.io/local/oai-upf@sha256:8e8e5bd2f3bb3e022fec64443e36d2ab341e4cad614146cf6a39d3291c078fe9`。配置登记在 [`native-qos-development.json`](../infra/upf/native-qos-development.json)，标识 `r3-oai-qos-development-v1`：继续使用已验证的 10,000 kbps 共享链路模型、原生 QER GBR/MBR 与 UPF 自主管理的流队列/内层分流，日常日志设为 info。独立 ConfigMap `free5gc-oai-upf-native` 固定入口、ARP 适配及运行配置，SMF 保留已验证的空 DNAI 列表兼容调整。两 UE 的 6/2 配额仅用于资格复验，复验结束已经撤回；日常由需求经 PCF→SMF→PFCP→UPF 下发相应策略，默认不永久写死一组用户配额。

常驻部署是 Kubernetes 持久配置，Windows 终端或维护进程退出后继续运行。原镜像和原配置私有备份保留作回退依据，属于恢复材料，不是第二个运行后端。10 Mbps 是本开发基线的共享容量，不再沿用旧无约束双路各 20 Mbps 的验收预期，也不因此冻结业务需求、资源准入或 SLA 的新规则。

**实施和复验。** [`promote-native-upf.py`](../scripts/promote-native-upf.py) 在共享维护锁内新建私有备份与独立失败回滚守护，按顺序停 UE/SMF、切换 UPF、恢复 SMF/UE。成功后登记采用结果、解除维护窗口并保留新 UPF。第二次采用的 24 个接收窗口及独立 PFCP/队列/业务审计全部通过：

| 状态 | UE1 实收均值（Mbps） | UE2 实收均值（Mbps） |
|---|---:|---:|
| 无专用 GBR、共享竞争 | 4.630 | 4.633 |
| GBR 6/2 | 6.483 | 2.780 |
| 撤旧建新交换为 2/6 | 2.781 | 6.483 |
| 撤回专用 GBR | 4.630 | 4.635 |

12 个受保障接收窗口均达到相应 6/2 Mbps 请求，PFCP QER/PDR 与 UE、实际类速率/计数、交换及撤回对应；资格复验期间 Pod/容器身份和重启数稳定。见[复验原始数据](../results/20261120-r3-native-qos-promotion/qualification/)、[独立审计](../results/20261120-r3-native-qos-promotion/qualification-local-audit.json)和[采用结果](../results/20261120-r3-native-qos-promotion/adopted.json)。本次主要复验常驻生命周期、原生带宽与业务路径，前次时延观测和残余异常继续按上一节引用，不新增固定时延通过结论。

为常驻补齐同 Pod 内的容器重启：入口先核对本 Pod 自有 N6 veth、路由和队列，再恢复网络配置，NAT 规则保持一条。首次尝试因 `ip -j rule` 把网段拆为 `src/srclen` 而误拒绝重启，已自动还原原 UPF，失败记录保留；修复后隔离环境连续初始化两次及实机容器重启均通过。实际 UPF Pod UID 保持、容器重启计数由 0→1，随后重建会话并完成上下行业务、原生 QoS 复验。见[重复初始化检查](../results/20261120-r3-native-qos-promotion/entrypoint-repeat-initialization-check.json)及[实机重启](../results/20261120-r3-native-qos-promotion/container-restart.json)。这不等同于保会话、无缝迁移或虚拟机快照恢复。

**开发入口适配。** [`upf-runtime.py`](../scripts/upf-runtime.py) 统一核对固定镜像及实际镜像、配置源、运行开关、N3/N6 BPF 挂载与原生共享父类；已注册新基线后，意外回到原 UPF 会被识别为漂移。旧 `free5gc-profile.py verify`、当前 core/compose 预检及 QoS 只读采集支持新底座，旧 Helm 整网 apply 会拒绝覆盖已登记的原生基线。共享 CNF Profile 的受控工具哈希随兼容改动更新，并固定新校验器/开发配置输入；历史 Chart、Values 和原始实验记录保留。

内存保护按执行进程自己的 cgroup 读取，兼容特权容器暴露完整层级的情况，保持 512 MiB 保护阈值；不会把宿主机总量或读取失败当作零。业务计数使用 OAI 的 N6 `upfdata` 边界，观测台标明接口开销，保留原 gtp5g 历史兼容。旧 compose/online/feedback 的代理 `tc` 保障写入在新底座上拒绝执行，避免混用；真正的 Agent 原生保障适配仍待开发。固定工具的不加外部限速路径回归已通过：将 UE1→core、UE2→edge，双 UE 实收约 4.595/4.639 Mbps，再恢复 UE1→edge、UE2→core、代理队列为空及严格预检。该回归只验当前共享链路上的连通/路径与恢复，不将旧 10 Mbps 单用户预期或未下发的代理上限记作通过。见[路径回归](../results/20261120-r3-native-qos-promotion/routing-regression-result.json)和[最终固定工具预检](../results/20261120-r3-native-qos-promotion/final-agent-inspect.json)。

**当前收尾与维护。** 最终 3 节点、24 Pod Ready，除本次重建的 UPF/SMF/双 UE 外，其余 20 Pod 身份及重启数一致；配置变化限于 UPF Deployment、SMF 兼容 ConfigMap 和新增的原生 UPF ConfigMap。维护锁可用、窗口关闭、自有守护和测量进程退出，首次失败的运行资源与临时诊断随旧 Pod 清理；原生 UPF 和其固定 ConfigMap 则作为底座保留。观测台已适配并重启，11 项当前观测检查通过；本地代码检查 551 项中 550 通过、1 条件跳过。见[配置差异审计](../results/20261120-r3-native-qos-promotion/configuration-change-audit.json)、[运行收尾](../results/20261120-r3-native-qos-promotion/final-runtime-closure.json)、[观测台结果](../results/20261120-r3-native-qos-promotion/dashboard-native-state.json)、[自动检查](../results/20261120-r3-native-qos-promotion/final-offline-checks-551.log)及[汇总](../results/20261120-r3-native-qos-promotion/summary.json)。

操作入口包含 `verify` 和显式 `rollback`。本次原配置备份位于 VM1 `/home/lhm/.work/native-qos-adoption-02/rollback`，归属标记及实际部署代码版本见[采用意图](../results/20261120-r3-native-qos-promotion/adoption-intent-02.json)，当前校验代码版本见固定工具预检记录。回退会还原备份中的 UPF、SMF 配置及接入工作负载并重建会话，不宣称无损；后续有配置/策略变更时须对照当时状态维护恢复记录，不能盲目套用历史备份。UPF Pod IP 变化后，SMF/UE 仍需按顺序重新连接；本轮已验证容器重启和受控重连，没有建立无缝更新要求。后续开发直接基于本常驻底座，优先推进功能编排和原生保障接口，异常跟踪、正式关卡及长期/全路径验证继续保留。

#### 快照恢复演练与共享试验窗口

新增 `scripts/cnf-native-qos.py`，应用逻辑位于 `services/cnf_agent/native_qos.py`。`capture` 保存新的只读基线；`preflight` 判断是否满足恢复演练准备条件，明确不授予换 UPF 或原生保障通过状态。输出文件采用独占创建，保留旧证据。

```powershell
python scripts/cnf-native-qos.py capture --out results/20261119-r3-native-qos/pre-snapshot.json
python scripts/cnf-native-qos.py preflight --inventory results/20261119-r3-native-qos/pre-snapshot.json
```

实际快照与恢复仍由用户操作。统一暂停集群变更，为 VM1、VM2、VM3 创建可恢复快照，覆盖 VM1 数据盘；优先保存三个节点名到真实快照名称/引用的 JSON 映射，并核对创建时间。用户明确确认三台快照已完成时，也可保存有时间和覆盖范围的 `r3-snapshot-confirmation-v1` 确认记录；未提供的名称保持 `null`，来源标为用户确认，不冒充虚拟化平台自动核验。不得使用历史快照或编造引用代替本次快照。快照后，`begin-drill --baseline <基线文件> --snapshots <引用或用户确认记录> --journal <新日志文件> --out <新标记结果文件>` 会复采现场并核对配置，先持久保存意图，再创建专用 ConfigMap 作为轻改标记。SSH 结果不明时核对原日志和标记，不重复创建。

恢复窗口由 VM1 上持有 `cnf-planner-live.lock` 的独立进程保护，并保存窗口归属文件。当前核心预检、历史 E2 入口及观测台发流入口同时检查窗口标记；进程意外退出时也不自动解除窗口。相同共享锁可阻止旧内容寻址 worker 同时发流。隔离临时目录的实机 Linux 测试确认了持锁进程、互斥及自有进程清理行为，未修改集群，见[锁测试](../results/20261119-r3-native-qos/guardian-lifecycle.json)。

用户恢复三台 VM 后，`verify-drill --journal <原日志> --out <新恢复结果>` 重新采集，检查轻改 ConfigMap、窗口文件、集群/节点身份、配置哈希、UPF 镜像和开关、内核及实时会话。容器生命周期变化单列记录，不将正常重启计数变化误判为镜像不同。该工具没有删除标记来伪装恢复的入口；配置恢复对比通过后仍须执行现有真实业务与严格恢复回归，才能记录恢复演练完成。

用户已确认三台快照全部完成，原话及未知名称见[用户快照确认](../results/20261119-r3-native-qos/operator-snapshot-confirmation.json)。11-19 开始演练前发现 VM3 反向管理连接缺席，受控重连后会话查询恢复，原有 24 Pod 的身份、容器和重启数不变，临时任务已清理；详情见 [PS-015](../problem%20solve.md#ps-015vm3-节点-ready-但容器查询返回-502)。随后按[演练日志](../results/20261119-r3-native-qos/restore-drill-journal.json)创建轻改 ConfigMap 与互斥窗口，见[标记结果](../results/20261119-r3-native-qos/restore-drill-marker.json)。11-20 按用户后续直接替换测试的明确要求承接此窗口，不再把等待恢复当作正在执行的步骤；恢复演练仍未通过。采集器将会话“查询不可用”与实际“未注册/未激活”分开，但可读的状态仍须配合真实业务核查。

#### 识别与视频处理候选的本地验证

在 `services/cnf_agent/` 内增加两个候选模块，尚未冻结选型、接入目录的执行能力或部署到集群。它们提供后续执行适配所需的独立能力证据，现有目录继续保持 `verified=false`。

- `video_processing.py` 与 `scripts/cnf-video-process.py` 调用固定参数的 FFmpeg/ffprobe，限制本地输入协议，禁止覆盖已有输出，记录二进制版本/哈希、输入输出哈希、帧数、编码和尺寸，独立解码核验实际处理效果。使用 4 秒、640×360、12 fps 的合成视频完成 320×180 H.264 输出，48 帧保留且可解码；数字是本次样本/作业参数，不是 SLA 阈值。见[实际视频处理记录](../results/20261119-r3-functional-development/video-candidate/processing.json)。边缘放置、服务封装、资源与时延仍需后续验证。
- `http_traffic_candidate.py` 从观察到的 MP4 容器/视频 handler 或 ZIP 文件结构识别内容，不读取端口、URL、文件名来赋予类别。`scripts/evaluate-http-traffic-candidate.py` 在 Windows 本机两个回环端口依次实际上传视频与 8 MiB 文件样本，协议、路径和 MIME 完全相同，第二个端口交换顺序；四次收到的完整内容哈希与预期类别一致。见[四次实际流量结果](../results/20261119-r3-functional-development/http-candidate/evaluation.json)。仅证明当前明文 HTTP 上传与支持的内容结构；加密、不完整或未知内容返回 `unknown`。`file_transfer` 不自行推断为“大传输”业务，尚需绑定示范业务合同并与 nDPI 候选比较，不作为识别准确率或集群能力验收。

#### 后续交付边界

编排侧继续推进识别与视频处理的选型提案、可独立验证实现及 YAML/执行适配；草案规则对齐后冻结。QoS 侧已按用户决定常驻采用原生开发底座；后续直接基于该底座开发原生保障接口与功能编排，保留残余异常、真实业务全路径及正式关卡验证。PATCH/无缝更新暂缓，不作为当前开发前置。快照恢复演练仍须实际验证。交接说明没有展开两关的具体判据，本轮不自行冻结或补造正式通过条件。保障后端接入与端到端结论继续遵守第 4 节的关卡关系。

## 6. 当前工作入口

| 范围 | 入口与用途 |
|---|---|
| Agent 应用 | `services/cnf_agent/`，复用现有 Python 工作流与工具适配 |
| VM1 worker 与传输 | `live_transport.py`、`compose_transport.py`、`compose_worker.py`，代码位于 Agent 目录 |
| 既有执行与资源 | `scripts/`、`infra/cnfs/`，已有规划、事务、夹具和受控配置 |
| 观测入口 | `python scripts/start-cluster-dashboard.py`，页面位于 `http://127.0.0.1:8765` |
| 节点与网络 | VM1 承担控制侧及引导入口，VM2 承载当前 UPF，VM3 承载 UERANSIM 和优先部署的边缘视频处理 |

三台 VM 位于同一物理宿主机，“边缘”对应试验放置划分。Windows 侧 Python Agent 与 VM1 worker 配合，kubectl-ai 的后续入口整合另行评估。访问与环境细节见[三节点模块](07-three-node-topology-and-acceptance.md)。

## 7. 下一步工作与待确认项

功能方案草案开发和 QoS 验证准备已启动，当前实现与证据见第 5.4 节。后续继续完成下列工作。

1. 定位并核对 V0.2.3 及配套原文，将已决范围对应到合同和验收项。
2. 审查第 5.4 节已有的四类目录、结构化方案、校验器及离线实例预览，结合 V0.2.3 对齐规则并冻结实施版本。
3. 对照已有识别与视频处理候选证据，明确选型、业务样本和处理目标，再推进服务封装、真实 YAML 与执行适配。
4. 基于已采用的原生 UPF 开发保障后端适配与联合链路；后续专项窗口恢复到本开发基线。异常、正式两关口径、其他方向/端到端验证及真实快照恢复演练继续跟踪；原地/无缝更新按用户要求暂缓。

需在实施讨论中确认的内容包括识别引擎与特征、指标数值、复用与占用规则、容量不足判定、任务 2.1 正式成果的衔接，以及任务级正式指标的测量口径。相关提案和后续实现、验证结果在本文继续维护，阶段状态更新至总路线。
