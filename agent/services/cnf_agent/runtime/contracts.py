"""Strict base contract and stable JSON fingerprints used by the current Agent."""
import hashlib
import json

from pydantic import BaseModel, ConfigDict


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, allow_inf_nan=False,
                              revalidate_instances='always')


def fingerprint(value: BaseModel) -> str:
    payload = json.dumps(value.model_dump(mode='json'), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()
