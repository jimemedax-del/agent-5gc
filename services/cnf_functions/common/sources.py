"""Fingerprint a function's own sources and its explicitly shared dependencies."""
import hashlib
from pathlib import Path


def source_hashes(module_file: str, names: list[str]) -> dict[str, str]:
    local = Path(module_file).resolve().parent
    shared = Path(__file__).resolve().parent
    roots = {local, shared}
    hashes = {}
    # Include this resolver itself in implementation identity.
    for name in [*names, 'sources.py']:
        if Path(name).name != name:
            raise ValueError('Implementation source must be a filename')
        matches = [root / name for root in roots if (root / name).is_file()]
        if len(matches) != 1:
            raise ValueError(f'Expected one implementation source for {name}, found {len(matches)}')
        hashes[name] = hashlib.sha256(matches[0].read_bytes()).hexdigest()
    return hashes
