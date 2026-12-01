# 脚本入口索引

本文件只说明职责和入口；配置、验收数字、故障及恢复细节统一引用模块文档。脚本支持参数以各自 `--help` 为准，历史实验命令不作为当前默认操作。

## 代码与工具分工

| 位置／命名 | 职责 | 整理边界 |
|---|---|---|
| `agent/` | 完整 Agent 项目的唯一源码根目录，含编排、基础依赖、当前提示词和观测台 | 旧服务目录不保留重复实现；当前阶段不维护交付打包入口 |
| `services/cnf_agent_legacy/` | 历史工作流、数据合同、模型适配与九份旧提示词 | 保留给既有离线评估和历史回归，当前 R3 不依赖 |
| `services/cnf_functions/` | 四类独立功能实现与公共执行模块 | 按 `identify/`、`steer/`、`video/`、`assure/`、`common/` 维护；容器构建和部署配置仍在 `infra/` |
| `*_tools`／`*_transport`／`*_worker` | 工具接口、SSH 传输及远端事务／历史回执 | 被现有调用与内容寻址发布使用，不按年代删除 |
| `services/cluster_dashboard/` | 采集、显示模型、页面服务与受控发流；`web/` 为静态页面 | 与 Agent 应用分别维护 |
| `cnf-*`／`free5gc-*` | 执行适配、受控夹具、当前检查与历史实验 | 多处动态加载和固定源码校验，不能直接搬移或整批删除 |
| `evaluate-*`／`audit-*`／`summarize-*` | 开发评估、独立证据审计与结果汇总 | 历史依据及回归依赖仍保留，不作为在线保障实现 |
| `prepare-*`／`promote-*`／`measure-*` | 构建准备、原生底座维护与专项测量 | 操作集群时按实施方案安排窗口 |
| `tests/` | 离线回归与固定样本 | 与生产实现分目录；离线通过不代表实网验收 |

当前 Agent 源码的逐项保留／历史收纳候选及依赖检查见[代码保留与收纳清单](../docs/实施方案.md#代码保留与收纳清单)；候选不等于可直接搬迁或删除。

## 当前 R3 开发入口

| 脚本／模块 | 职责与状态 |
|---|---|
| `cnf-identify-instance.py` | 独立识别实例：初始化、导入实际抓包、生成标准请求、调用及管理接口 |
| `deploy-identify-instance.py` | VM1 识别 host_worker 的不可变发布、状态查询及按 PID 世代停止 |
| `verify-identify-instance.py` | VM1 专项工具：双 UE 实际下载、N6 抓包、多流业务关联、接口调用与收尾；使用共享实验锁 |
| `cnf-steer-instance.py` | 独立业务引导实例：初始化、登记 profile、管理接口与 HTTP 内容门控数据入口 |
| `deploy-steer-instance.py`、`serve-http-endpoint.py` | 按共享窗口部署网关和临时核心／边缘验证接收点；停止时核对依赖及确切进程世代，不替换现有 Envoy／UPF |
| `verify-steer-instance.py` | VM1 双 UE 实际 POST、配置更新／撤销、目标接收证据及跨 NAT 的 N6 响应关联；支持只读重析已有证据 |
| `run-function-verification.py` | 将独立功能验证作为唯一远端作业启动、查询、只读分析及归档；断线后核对原作业，不重复发流 |
| `cnf-video-instance.py`、`deploy-video-instance.py` | VM3 有界视频功能实例：标准任务、业务入口核对、保音处理、完整解码及受业务凭证约束的产物端点 |
| `prepare-video-runtime.py`、`deploy-video-runtime.py` | 下载并核对固定哈希静态 FFmpeg，仅写项目专用目录，不安装 VM 系统软件 |
| `verify-video-instance.py` | 桌面经既有 SSH 分别控制两节点，验证实际 UE 上传、边缘处理、接收与 N6 关联；取得 video_output／media_delivery 测量并撤销测试绑定 |
| `lifecycle-video-instance.py` | 查询、重启或停止确切视频 worker；变更前核对入口依赖、任务／访问绑定及实际进程，支持原回执重启核对 |
| `cnf-assure-instance.py`、`deploy-assure-instance.py` | 原生保障独立 worker；沿现有 PCF→SMF→PFCP→UPF 下发，公共模式为 assess／apply，管理面支持精确归属的查询、撤销与绑定释放 |
| `qualify-native-adapter.py`、`verify-assure-instance.py` | 分别验证底层原生适配器与正式功能接口；速率、采集时长和实验窗口显式传入，保留接收端、PFCP、实际队列与回收证据；断线后按原 run-id 查询 |
| `lifecycle-assure-instance.py` | 仅重启无活动策略／绑定／未决任务的确切保障 worker，并核对原功能回执；不重启核心网或 UPF |
| `cnf-agent.py`、`services/cnf_agent_legacy/functional.py` | 历史 Agent CLI 与旧 draft 功能规划／离线检查；当前 R3 使用 `agent/services/cnf_agent/orchestrator/` |
| `evaluate-http-traffic-candidate.py` | 受控明文 HTTP 内容识别候选，不按端口／文件名分类 |
| `cnf-video-process.py` | 旧本地视频候选，原配置会丢弃音轨；当前保音功能使用上述新视频实例，不将候选结果计为在线业务交付 |
| `start-cluster-dashboard.py`、`cluster-dashboard.py` | 观测台入口与状态查询；发流按页面及对应模块的限定范围操作 |
| `promote-native-upf.py`、`cnf-oai-upf-experiment.py` | 原生底座采用／显式回退及受控专项窗口工具，依当前维护记录使用 |
| `measure-oai-native-qos.py`、`audit-oai-native-qos.py` | 原生下行试验与对应证据审计 |
| `measure-oai-qos-latency.py`、`audit-oai-qos-latency.py` | 限定时延观测与独立审计，不等于严格时延 SLA |

当前合同见[接口约定](../docs/接口约定.md)，实施与原生配置见[实施方案](../docs/实施方案.md)。旧代理 QoS 写入口已退役；保留其历史记录查询、离线评估及当前仍被复用的基础工具。不要根据历史脚本名推定它能直接操作当前原生底座。

## 原三节点固定 Profile 与当前校验入口

`free5gc-profile.py` 是原 free5GC 三节点配置的固定重部署／校验入口；当前原生底座维护及回退以[实施方案](../docs/实施方案.md)为准。固定输入、镜像和恢复边界见[三节点模板](../docs/环境与观测台.md)。

## CNF M0/M1 固定实验入口

`cnf-m1.py`：原 5GC 检查、单代理／后端部署与探测。[CNF 实验](../docs/history/CNF实验与验收.md)。

## CNF M2 分类与引导入口

`cnf-m2.py`：历史固定端口双后端实验；不作为 R3 自主内容识别实现。[CNF 模块](../docs/history/CNF实验与验收.md)。

## CNF M3 下行整形入口

`cnf-m3.py`、`audit-cnf-m3.py`：历史下行外部整形及证据复核，不计入原生 QoS。[CNF 模块](../docs/history/CNF实验与验收.md)。

## CNF M4 后端放置入口

`cnf-m4.py`、`audit-cnf-m4.py`：历史同／跨节点后端放置及路径核验。[CNF 模块](../docs/history/CNF实验与验收.md)。

## CNF NetworkPolicy 正反例入口

`cnf-networkpolicy.py`、`audit-cnf-networkpolicy.py`：隔离正反例及离线审计。[隔离验证](../docs/history/CNF实验与验收.md#networkpolicy-隔离正反例与阶段收尾)。

## R2.S3 统一 CNF Profile 入口

`cnf-profile.py`、`audit-cnf-profile.py`：历史固定状态渲染、部署／恢复与测量。固定输入存在依赖，不能仅因阶段结束就删掉。[Profile 模块](../docs/history/CNF实验与验收.md#r2s3-固定-profile-与可重复部署测量)。

## 初始化节点

`bootstrap-k3s-node.sh`：空白节点初始化；现有节点维护不重新套用初始化流程。[三节点文档](../docs/环境与观测台.md)。

## 部署与验收Single UPF

`deploy-single-upf.sh`、`create-test-subscriber.sh`、`verify-single-upf.sh`：原单 UPF 部署／订阅／验收。[单节点基线](../docs/history/单节点Helm基线.md)。

## 三节点功能基线测量

`measure-multinode-baseline.sh`：历史三节点注册、会话及 RTT 基线。[多节点验收](../docs/history/三节点功能基线.md)。

## 受控数据面测试端点安装

`configure-iperf3-server.sh`：限定数据面服务端安装。[端点配置](../docs/history/数据面端点安装.md)。

## 受控数据面基线采集

`measure-controlled-data-plane.py`：受控吞吐、节点与工作负载观测。[数据面基线](../docs/history/UPF负载与修复记录.md)。

## 双 UE 低负载基线入口

`cnf-multi-ue.py`、`audit-cnf-multi-ue.py`：历史独立 UE 与并发会话验证。[CNF 模块](../docs/history/CNF实验与验收.md)。

## 5G Session-AMBR 能力探针入口

`cnf-qos-probe.py`、`audit-cnf-qos-probe.py`：原 free5GC 能力探针及归档数据审计；不与当前原生底座结论混用。[CNF 模块](../docs/history/CNF实验与验收.md)。

## 容器化共享瓶颈竞争入口

`cnf-contention.py`、`cnf-contention-uplink.py` 及对应 `audit-*`：历史容器队列对照。[CNF 模块](../docs/history/CNF实验与验收.md)。

## D1 离线业务需求解析与开发评估

`cnf-requirements.py`、`evaluate-cnf-requirements.py`：历史需求提取合同与开发评估。[业务需求识别](../docs/history/CNF实验与验收.md#业务需求识别的输入与验收)。

## D2 人工标注与冻结评估

`review-cnf-requirements.py`：标注、冻结输入与评估复核。候选标签和验证结果按[需求识别模块](../docs/history/CNF实验与验收.md#业务需求识别的输入与验收)区分，使用前先查看该脚本 `--help`。

## E1 离线规划器与工具接口

`cnf-planner.py`、`evaluate-cnf-planner.py`：原固定模式离线规划。[CNF 模块](../docs/history/CNF实验与验收.md)。

## E2 受控现场执行适配器

`cnf-planner-live.py`、`exercise-cnf-planner-live.py`、`audit-cnf-planner-live*.py`：原模式受控执行与异常审计；部分工具仍被后续模块导入。[CNF 模块](../docs/history/CNF实验与验收.md)。

## E3 完整请求与白名单策略选择

`cnf-planner-policy.py`、`evaluate-cnf-planner-policy.py`、`audit-cnf-planner-policy.py`：历史完整请求到固定策略的验证。输入、执行和恢复限制见 [E3 模块](../docs/history/CNF实验与验收.md#e3-完整请求与受控策略选择)；不能替代当前 R3 功能合同。

## 固定配置联合功能检查

`cnf-joint-check.py`、`audit-cnf-joint-check.py`：历史固定配置的联合验证。[联合检查](../docs/history/CNF实验与验收.md#固定配置联合功能检查)。

## UPF 判空修复构建与部署前检查

`build-patched-upf.sh`、`check-upf-only-manifest-change.py`：原 UPF 补丁构建及变更范围核对。[数据面模块](../docs/history/UPF负载与修复记录.md)。

## 自动检查与结果

常用离线检查为 `python -m unittest discover -s tests -p '<对应测试名>.py' -v`，使用项目已有 Python 环境。实际集群、工具或 Chart 条件另按对应测试说明启用；离线通过不登记为实网通过。

`audit-*`、`summarize-*`、`archive-cnf-compose.py` 等仍服务于已归档试验及依赖模块。只有确认没有调用／数据依赖的代码才清理；原始结果按具体文件读取，完整目录清单不进入日常上下文。
