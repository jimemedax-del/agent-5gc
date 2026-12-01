"""当前 Agent 基础依赖：合同、模型配置、HTTP 工具、实验锁和应用运行配置。

旧合同、旧模型适配和工作流单独存放在仓库 services/cnf_agent_legacy/，本包不依赖历史 Agent 实现。
独立功能实现位于 services/cnf_functions/。
导入本包不产生网络或 SSH 操作，当前职责与验证见 docs/实施方案.md。
"""
