# 基于 Agent 的 5G 核心网 NF 编排

> 当前路线 R3；文档整理于 2026-11-25。阶段状态统一见[研究路线](docs/03-research-roadmap.md#r3-阶段状态)。

在既有三节点 5GC 上扩展 Python Agent：用户需求 → 模型结构化方案 → 确定性校验 → 受控功能实例与业务路径 → 测量、反馈和恢复。

视频目标链：识别 → 引导到边缘 → 视频处理 → 保障。
大传输目标链：识别 → 引导 → 保障。

识别、引导、视频处理、原生保障四类独立功能实例已完成登记范围的部署、接口核对与真实 UE 验证；视频已在边缘处理并由业务 UE 接收，保障接口已验证原生下行预留／限速、多流共用上限、查询与撤销，见[实施方案](docs/实施方案.md#功能实例实现与验证)。现有 OAI UPF 与 10 Mbps 共享配置保持为开发底座。R3 编排新子包 `agent/services/cnf_agent/orchestrator/` 已完成完整 Agent 四要素骨架、并发护栏、真机执行驱动与纯 `kubeconfig` K8s 运行态驱动（41/41 离线回归通过），并于 2026-11-26 在真实三节点集群完成两项核心实网验证：① `R3.S4`／`R3.S6` 双链全功能实网闭环（DeepSeek 双链规划校验 → 双 UE 原生下行并发实测 UE1 5.570 Mbps ≥ 5.0 / UE2 3.719 Mbps ≤ 4.0，编排核验合计 78.64 s ≤ 2 分钟 → 边缘引导＋VM3 视频处理与 UE1 接收 → 全自动逆序撤场，见[全功能实网证据](results/20261126-r3-agent-full-chain/summary.json)）；② 三类动态业务功能容器化（[infra/containers/](infra/containers/README.md)）及纯 `kubeconfig`（零 SSH 运行态）时延感知选点＋按需启停对照实验（慢节点自动迁移 `r3-video` 耗时 5.75 s / 5.73 s，三阶段混合业务周期较静态常驻平均 CPU 预留节省 51.85%、内存预留节省 50.0%、有效利用率提升 +51.85 个百分点 ≥ 10%，见[容器编排与利用率证据](results/20261126-r3-k8s-ondemand-placement/summary.json)）。正式两关、同 UE 多业务独立保障及无线／严格时延 SLA 仍记为未验收。

三类动态业务功能（`identify`、`steer`、`video`）已完成独立可复现 K8s 容器化并部署于 `r3-functions` 命名空间；原生保障适配器 `r3-assure-03` 按控制面常驻定位保持在 VM1 `host_worker` 运行。当前 Agent 使用 `agent/.venv` 与 `agent/requirements.txt`；根目录 `.venv` 已按用户要求移除，仓库工具按所需依赖使用 `agent/.venv`，不再维护第二套本机环境。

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

观测台：Windows 下双击正式入口 [agent/启动客户端.cmd](agent/启动客户端.cmd)，自动启动后台服务并在默认浏览器进入 <http://127.0.0.1:8765/#agent>；已运行时复用现有服务。也可运行 `python scripts/start-cluster-dashboard.py`，手动打开 <http://127.0.0.1:8765>。`/#agent` 已移除旧 `kubectl-ai` 并接入 R3 编排智能体工作台（2026-11-27），详见[环境与观测台](docs/环境与观测台.md)。

## 仓库职责

| 路径 | 内容 |
|---|---|
| agent/ | 完整 Agent 项目的唯一开发与运行根目录 |
| agent/services/cnf_agent/ | `orchestrator/`、`runtime/` 和仅供当前 R3 使用的 `prompts/` |
| agent/services/cluster_dashboard/ | 观测台后端、页面和后台启动实现 |
| agent/config/、agent/assets/ | 运行配置模板与默认视频资源；本机覆盖配置不提交、不导出 |
| agent/requirements.txt、agent/setup-agent.cmd、agent/启动客户端.cmd | 依赖、环境安装与启动入口 |
| services/cnf_functions/ | 四类独立功能源码及公共执行模块，构建和部署资产留在 `infra/` |
| services/cnf_agent_legacy/ | 历史 Agent 工作流、合同、模型适配、存储及九份历史提示词 |
| services/__init__.py | 开发仓库的 Python 命名空间入口，将导入定位到 `agent/services/`；不包含业务实现 |
| scripts/、infra/、tests/ | 仓库工具、部署配置与回归；兼容启动脚本只转发到正式实现 |
| docs/、docs/history/ | 当前模块说明和历史实验正文 |
| results/、.work/ | 证据与本机运行状态，按明确链接读取 |

按 [AGENTS.md](AGENTS.md) 在 main 保留差异供用户审核，不自动暂存、提交或推送。开发与验证共用一套集群，过流量操作按共享窗口安排。历史配置、故障和成绩按其原时间／范围理解。

## 开发、运行与迁移

日常开发进入 `agent/`。双击其中的 `setup-agent.cmd`，检查 Python、创建本机 `.venv`、安装固定依赖并执行 `pip check`；缺少 `config/model.local.json` 时从模板生成，不覆盖已有配置。完成认证配置后运行 `启动客户端.cmd` 打开工作台；命令行使用该目录 `.venv/Scripts/python.exe` 运行对应模块。

默认运行配置为 `agent/config/agent-runtime.json`；本机可用被忽略的 `agent/config/runtime.local.json` 覆盖整份配置，也可通过 `CNF_AGENT_CONFIG` 显式指定。当前模型配置与 kubeconfig 已集中到 `agent/config/`；已有记录与日志继续保留在原 `.work/`，新电脑默认使用 `agent/var/`。原配置与运行状态保留，不将本机覆盖配置直接用于新电脑。

迁移时使用 `agent/` 的正式源码与配置模板，重新建立环境并配置目标连接；已有 `.venv/`、`config/runtime.local.json`、`config/model.local.json`、`config/kubeconfig.yaml` 和 `var/` 是本机环境／状态，不应作为通用交付配置。当前阶段仅维护和运行 `agent/`，不保留 `dist/` 交付副本或打包入口。

在本机 `agent/config/model.local.json` 填写 `api_key`。公开模板 `agent/config/model.example.json` 的 `api_key` 必须保持为空字符串。每次新克隆后，在仓库根目录运行 `python scripts/guard-api-keys.py --install` 安装本地 Git 检查，拦截误提交的本机配置、非空模板密钥和常见 API 密钥格式。检查覆盖暂存内容和待推送的中间提交，已有其他同名钩子时会停止安装。

集群认证放入 `agent/config/kubeconfig.yaml`，SSH 主机模板保存在 `.ssh/config`，仅该模板允许纳入版本管理，私钥及本机环境继续忽略。新电脑安装项、凭证位置和启动步骤见[新电脑安装与配置](docs/环境与观测台.md#新电脑安装与配置)。目标集群的功能 release／state 路径须与实际部署对应，实现边界见[实施方案](docs/实施方案.md#正式源码入口归位2026-12-01)。
