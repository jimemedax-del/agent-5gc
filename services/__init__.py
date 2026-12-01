"""Development namespace for independent services and the canonical Agent app."""
from pathlib import Path

_agent_services = Path(__file__).resolve().parent.parent / 'agent' / 'services'
if _agent_services.is_dir():
    __path__.append(str(_agent_services))
