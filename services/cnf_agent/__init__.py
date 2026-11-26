"""CNF Agent application; importing the package performs no network operations.

Module responsibilities (existing paths are retained):
  cli / workflow / functional: entry points, replay and R3 draft proposals.
  schemas / *_contracts / *_requirements: data contracts and intent validation.
  provider / deepseek / readonly: model access and read-only analysis.
  memory / trace: sessions and evidence.
  *_tools / *_transport / *_worker: controlled execution and historical receipts.
  compose / online / feedback workflows: R2 experiments and offline evaluation.
  *_baselines / decision_eval: experiment comparisons and scoring.
  native_qos* / http_traffic_candidate / video_processing: R3 supporting tools.
  identify_* / steer_* / video_* / assure_* / function_*: verified R3 host_worker function instances.
  orchestrator/: R3 Agent orchestration subpackage (v1 contracts, catalog, perception, planning, scheduling, feedback).

Current handoff: docs/实施方案.md. R2 reference: docs/agent-development.md.
"""
