"""Local rule engine for Claude Code safety-classifier requests.

The package holds only generic mechanics: parsing the classifier request into an
action, extracting typed facts, matching declarative shapes and evaluating
declarative policy rules. Command knowledge, policy and providers live in YAML
under ``defaults/`` and the user's classifier directory.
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
