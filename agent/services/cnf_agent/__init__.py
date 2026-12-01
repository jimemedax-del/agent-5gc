"""CNF Agent application; importing the package performs no network operations.

Layout (reorganised 2026-12-01; current boundaries in docs/实施方案.md):
  orchestrator/: R3 Agent orchestration subpackage (v1 contracts, catalog, perception, planning, scheduling, feedback).
  runtime/: current Agent contracts, model settings, HTTP helpers, shared window and app configuration.
            This package does not import historical Agent implementations.
  prompts/: the current R3 model prompt only.

This application is maintained only under agent/. Historical Agent code is kept separately
in repository services/cnf_agent_legacy/ and is not imported by current R3.
Function implementations and shared execution modules remain in repository services/cnf_functions/.
Container build and deployment assets remain in infra/containers/.

Current handoff: docs/实施方案.md. R2 reference: docs/agent-development.md.
"""
