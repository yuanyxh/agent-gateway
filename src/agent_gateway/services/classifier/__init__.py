"""Local rule engine for safety-classifier requests.

The package holds only generic mechanics: parsing a classifier request into an
action, extracting typed facts, matching declarative shapes and evaluating
declarative policy rules. Adapters, command knowledge, policy and providers
live in configuration or YAML under ``defaults/`` and the user's classifier
directory.
"""

from agent_gateway.services.classifier.engine import ClassifierEngine, get_engine
from agent_gateway.services.classifier.models import (
    ActionInput,
    Decision,
    Facts,
    InvocationFacts,
    LocalEvaluation,
    ParseStatus,
)

__all__ = [
    "ActionInput",
    "ClassifierEngine",
    "Decision",
    "Facts",
    "InvocationFacts",
    "LocalEvaluation",
    "ParseStatus",
    "get_engine",
]
