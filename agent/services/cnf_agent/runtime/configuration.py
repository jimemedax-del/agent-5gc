"""Runtime locations and target-cluster settings for a relocatable Agent app."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any


APP_ROOT = Path(os.environ.get('CNF_AGENT_HOME', Path(__file__).resolve().parents[3])).resolve()


class RuntimeConfiguration:
    def __init__(self, path: Path | None = None):
        local = APP_ROOT / 'config/runtime.local.json'
        default = local if local.is_file() else APP_ROOT / 'config/agent-runtime.json'
        candidate = path or Path(os.environ.get('CNF_AGENT_CONFIG', default))
        self.path = candidate if candidate.is_absolute() else APP_ROOT / candidate
        try:
            self.data = json.loads(self.path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as error:
            raise ValueError(f'Cannot read Agent runtime configuration: {self.path}') from error
        if not isinstance(self.data, dict) or self.data.get('version') != 'cnf-agent-runtime-v1':
            raise ValueError('Unsupported Agent runtime configuration')
        for section in ('dashboard', 'cluster', 'functions', 'live', 'video', 'paths'):
            if not isinstance(self.data.get(section), dict):
                raise ValueError(f'Missing runtime configuration section: {section}')
        for key in ('ssh_host', 'edge_ssh_host'):
            host = self.data['cluster'].get(key, '')
            if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}', host):
                raise ValueError(f'Invalid SSH host setting: {key}')
        port = self.data['dashboard'].get('port')
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise ValueError('Dashboard port must be between 1024 and 65535')

    def section(self, name: str) -> dict[str, Any]:
        return self.data[name]

    def local_path(self, name: str) -> Path:
        raw = self.data['paths'].get(name)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f'Missing local path setting: {name}')
        value = Path(os.path.expandvars(raw)).expanduser()
        return value.resolve() if value.is_absolute() else (APP_ROOT / value).resolve()

    @property
    def dashboard_url(self) -> str:
        return f"http://127.0.0.1:{self.data['dashboard']['port']}"


def runtime_configuration() -> RuntimeConfiguration:
    return RuntimeConfiguration()
