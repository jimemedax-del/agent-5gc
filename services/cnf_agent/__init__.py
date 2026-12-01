"""CNF Agent application; importing the package performs no network operations.

Layout (reorganised 2026-12-01, see results/20261201-cnf-agent-folder-organization/manifest.md):
  orchestrator/: R3 Agent orchestration subpackage (v1 contracts, catalog, perception, planning, scheduling, feedback).
  runtime/: modules imported or packaged by the orchestrator, the native assure instance and the
            identify / steer / video containers (assure_* / identify_* / steer_* / video_* / function_*,
            native_qos_backend / native_pfcp, schemas / *_contracts, provider / deepseek / readonly, memory, ...).
  legacy/: R2-only modules kept for historical scripts, offline evaluation and regression tests
           (cli, compose / live / online / feedback workflows, *_baselines, decision_eval, trace, native_qos, ...).
  prompts/: prompt templates shared by runtime and legacy.

Current handoff: docs/实施方案.md. R2 reference: docs/agent-development.md.
"""
