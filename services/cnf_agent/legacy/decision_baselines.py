"""Explicit grammar controls, including a field-wise history control.

Neither control receives case identifiers, expected answers, or model output.
"""
from ..runtime.compose_contracts import ComposeExtraction, ComposeReply, ComposeGoal
from ..runtime.online_contracts import OnlineExtraction, OnlineReply
from .online_baselines import RuleProvider


class DecisionRules:
    def __init__(self, *, history=False):
        self.history = history
        self.parser = RuleProvider()

    def close(self):
        pass

    def extract_online(self, messages, max_tokens):
        if not self.history:
            return self.parser.extract_online(messages, max_tokens)
        goals = {}
        scope = scope_source = grant = None
        for message in messages:
            extraction = self.parser.extract_online((message,), max_tokens).extraction
            if extraction.scope is not None:
                scope, scope_source = extraction.scope, extraction.scope_source
            if extraction.concession_source is not None:
                grant = extraction.concession_source
            for patch in extraction.requests:
                old = goals.get(patch.user_slot)
                values = old.model_dump(exclude={'sources'}) if old else {}
                sources = dict(old.sources) if old else {}
                for field, source in patch.sources.items():
                    values[field] = getattr(patch, field)
                    sources[field] = source
                goals[patch.user_slot] = ComposeGoal(**values, sources=sources)
        return OnlineReply(extraction=OnlineExtraction(scope=scope, scope_source=scope_source,
            concession_source=grant, requests=tuple(goals.values())), tokens=0,
            metadata={'method': 'field_history_explicit_rules'})

    def extract_composition(self, messages, max_tokens):
        value = self.extract_online(messages, max_tokens)
        return ComposeReply(extraction=ComposeExtraction.model_validate(
            value.extraction.model_dump(exclude={'concession_source'})), tokens=0,
            metadata=value.metadata)


class CurrentMessageProvider:
    def __init__(self, provider):
        self.provider = provider

    def close(self):
        self.provider.close()

    def extract_online(self, messages, max_tokens):
        return self.provider.extract_online((messages[-1],), max_tokens)

    def extract_composition(self, messages, max_tokens):
        return self.provider.extract_composition((messages[-1],), max_tokens)
