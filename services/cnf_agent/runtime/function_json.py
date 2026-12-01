"""Strict JSON and closed-schema helpers for standalone function interfaces."""
import json
from pathlib import Path


def parse_json(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Duplicate JSON key')
            value[key] = item
        return value
    def invalid(_):
        raise ValueError('Non-finite JSON number')
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


def read_json(path):
    return parse_json(Path(path).read_text(encoding='utf-8'))


def object_schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}
