# 基础设施配置索引

本目录保存受控部署配置、固定输入、构建资产和补丁。当前运行采用原生 OAI UPF 开发基线；旧 free5GC／CNF 实验资产保留作复建、显式回退和测试依赖，不按文件存在推定已部署。

| 范围 | 职责与适用边界 |
|---|---|
| [upf/native-qos-development.json](upf/native-qos-development.json) | 当前原生开发配置 `r3-oai-qos-development-v1`，10 Mbps 共享容量 |
| [upf/](upf/) | 原生 OAI UPF 的固定构建、运行配置、入口与 ARP 适配；原 go-upf Dockerfile 保留作历史构建来源 |
| [patches/](patches/README.md) | 当前 OAI 适配补丁及历史 free5GC Chart／go-upf 补丁 |
| [cnfs/function-catalog.json](cnfs/function-catalog.json) | R3 四类功能旧 draft 目录；需对齐接口定稿，不代表实际能力已可调用 |
| cnfs/ 其余清单与实验 JSON | R2 功能、组合和规划的固定输入；部分仍被工具及测试复用 |
| profiles/free5gc-3node-no-multus-v1.json | 原 free5GC 三节点固定 Profile；校验与历史重部署边界查环境文档，不能覆盖已登记的原生基线 |
| free5gc-*-values.yaml、ueransim-*-values.yaml | 历史单节点／三节点放置、UE 客户端及原 UPF 修复覆盖；组合顺序须按对应模板 |
| [nodes/](nodes/) | 节点网卡缓冲维护资产，适用既定网卡／驱动；不是 Agent 业务下发权限 |
| [iperf3/](iperf3/README.md) | 历史测速服务安装与 UE 镜像构建；VM1 常驻测速服务已停用，测试按窗口启用 |
| free5gc-test-subscriber-ue1.json、k3s-registries.yaml | 隔离实验测试订阅与镜像源配置；禁止替换为真实用户密钥或令牌 |

采用配置、镜像、原生控制路径及维护入口以[实施方案](../docs/实施方案.md#原生-qos-常驻开发底座2026-11-20)为准。现有 `free5gc-profile.py verify` 支持基线检查；原 Helm 整网 apply 不作为当前部署入口。原 Chart 模板与中断／回退边界见[环境文档历史模板](../docs/环境与观测台.md#受控可重复部署模板)。

原安装和 CNF 实验结果分别由[路线历史入口](../docs/03-research-roadmap.md#r1-历史里程碑与成果入口)和[CNF 历史模块](../docs/history/CNF实验与验收.md)提供；本索引不重复验收数字。SSH 密钥、K3s／Tailscale 令牌、访问凭据和真实用户资料不得进入本目录。
