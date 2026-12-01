"""Validated DeepSeek configuration shared by current and historical adapters."""
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator

from .contracts import Contract


class DeepSeekSettings(Contract):
    base_url: str = 'https://api.deepseek.com'
    model: str = Field(default='deepseek-flash', min_length=1)
    api_key: SecretStr = Field(repr=False)
    reasoning_effort: Literal['high'] = 'high'
    thinking: Literal['enabled'] = 'enabled'
    timeout_seconds: float = Field(default=45, gt=0, le=120)
    max_output_tokens: int = Field(default=4096, ge=256, le=8192)

    @field_validator('base_url')
    @classmethod
    def official_endpoint(cls, value):
        if value.rstrip('/') not in ('https://api.deepseek.com', 'https://api.deepseek.com/v1'):
            raise ValueError('This adapter only sends credentials to the official DeepSeek endpoint')
        return value.rstrip('/')

    @field_validator('api_key')
    @classmethod
    def nonempty_key(cls, value):
        if not value.get_secret_value().strip():
            raise ValueError('Missing DeepSeek credential')
        return value

    @classmethod
    def load(cls, path: Path | None = None):
        try:
            data = json.loads(path.read_text(encoding='utf-8')) if path else {}
            if os.environ.get('DEEPSEEK_API_KEY'):
                data['api_key'] = os.environ['DEEPSEEK_API_KEY']
            return cls.model_validate(data)
        except (OSError, ValueError, ValidationError):
            raise ValueError('DeepSeek configuration is missing or invalid; credential details are hidden') from None
