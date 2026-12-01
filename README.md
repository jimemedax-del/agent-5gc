# 基于 Agent 的 5G 核心网 NF 编排

> 当前路线 R3；文档整理于 2026-11-25。阶段状态统一见[研究路线](docs/03-research-roadmap.md#r3-阶段状态)。

在既有三节点 5GC 上扩展 Python Agent：用户需求 → 模型结构化方案 → 确定性校验 → 受控功能实例与业务路径 → 测量、反馈和恢复。

视频目标链：识别 → 引导到边缘 → 视频处理 → 保障。
大传输目标链：识别 → 引导 → 保障。

识别、引导、视频处理、原生保障四类独立功能实例已完成登记范围的部署、接口核对与真实 UE 验证；视频已在边缘处理并由业务 UE 接收，保障接口已验证原生下行预留／限速、多流共用上限、查询与撤销，见[实施方案](docs/实施方案.md#功能实例实现与验证)。现有 OAI UPF 与 10 Mbps 共享配置保持为开发底座。R3 编排新子包 `services/cnf_agent/orchestrator/` 已完成完整 Agent 四要素骨架、并发护栏、真机执行驱动与纯 `kubeconfig` K8s 运行态驱动（41/41 离线回归通过），并于 2026-11-26 在真实三节点集群完成两项核心实网验证：① `R3.S4`／`R3.S6` 双链全功能实网闭环（DeepSeek 双链规划校验 → 双 UE 原生下行并发实测 UE1 5.570 Mbps ≥ 5.0 / UE2 3.719 Mbps ≤ 4.0，编排核验合计 78.64 s ≤ 2 分钟 → 边缘引导＋VM3 视频处理与 UE1 接收 → 全自动逆序撤场，见[全功能实网证据](results/20261126-r3-agent-full-chain/summary.json)）；② 三类动态业务功能容器化（[infra/containers/](infra/containers/README.md)）及纯 `kubeconfig`（零 SSH 运行态）时延感知选点＋按需启停对照实验（慢节点自动迁移 `r3-video` 耗时 5.75 s / 5.73 s，三阶段混合业务周期较静态常驻平均 CPU 预留节省 51.85%、内存预留节省 50.0%、有效利用率提升 +51.85 个百分点 ≥ 10%，见[容器编排与利用率证据](results/20261126-r3-k8s-ondemand-placement/summary.json)）。正式两关、同 UE 多业务独立保障及无线／严格时延 SLA 仍记为未验收。

三类动态业务功能（`identify`、`steer`、`video`）已完成独立可复现 K8s 容器化并部署于 `r3-functions` 命名空间；原生保障适配器 `r3-assure-03` 按控制面常驻定位保持在 VM1 `host_worker` 运行。本地运行依赖通过根目录 `.venv` 与 `services/cnf_agent/requirements.txt` 复现。

## 开发必读

| 顺序 | 文档 | 用途 |
|---|---|---|
| 1 | [研究路线与阶段状态](docs/03-research-roadmap.md#r3-阶段状态) | 了解走到哪里、还缺什么 |
| 2 | [接口约定](docs/接口约定.md#开发总览) | 已确认职责、JSON 和开发样例，本轮原样保留 |
| 3 | [实施方案](docs/实施方案.md#开发顺序与交接) | 下一步代码交接、功能边界、原生底座与证据 |

## 按需查阅

| 内容 | 入口 |
|---|---|
| 节点与连接、观测台启动及使用 | [环境与观测台](docs/环境与观测台.md) |
| 故障定位与修复 | [问题排查](docs/问题排查.md) |
| 注册、会话与用户面原理 | [5GC 业务流程](docs/5GC业务流程.md) |
| 工具职责 | [脚本索引](scripts/README.md) |
| 文档命名与维护方式 | [文档维护规范](docs/文档维护规范.md) |
| R2 Agent 设计、冻结规格与验收 | [Agent 历史与复用参考](docs/agent-development.md)；固定引用路径保留 |
| R1／R2 安装与功能实验 | [路线历史入口](docs/03-research-roadmap.md#r1-历史里程碑与成果入口) → docs/history/，按需读取 |

观测台：Windows 下双击根目录的 [启动客户端.cmd](启动客户端.cmd)，自动启动后台服务并在默认浏览器进入 <http://127.0.0.1:8765/#agent>；已运行时复用现有服务。也可运行 `python scripts/start-cluster-dashboard.py`，手动打开 <http://127.0.0.1:8765>。`/#agent` 已移除旧 `kubectl-ai` 并接入 R3 编排智能体工作台（2026-11-27），详见[环境与观测台](docs/环境与观测台.md)。

## 仓库职责

| 路径 | 内容 |
|---|---|
| services/cnf_agent/ | Agent 应用入口与公共提示词（下设 `orchestrator/`、`runtime/`、`legacy/`） |
| services/cnf_agent/runtime/ | R3 编排、原生保障实例与三类容器依赖的运行模块 |
| services/cnf_agent/legacy/ | R2 历史模块，保留供历史脚本、离线评估与回归测试使用 |
| services/cluster_dashboard/ | 观测台与受控发流 |
| scripts/、infra/、tests/ | 工具、部署配置与检查；部分回归依赖历史固定样本 |
| docs/、docs/history/ | 当前职责文档与历史实验正文 |
| results/ | 证据、样例及整理前快照，按明确链接读取 |
| .work/、tmp/、tools/ | 本地状态、资料和工具，不作为默认开发依据 |

按 [AGENTS.md](AGENTS.md) 在 main 保留差异供用户审核，不自动暂存、提交或推送。开发与验证共用一套集群，过流量操作按共享窗口安排。历史配置、故障和成绩按其原时间／范围理解。
