"""User-configurable per-model cost calculation for proxy usage rows.

Pricing rules are declarative expressions over a single ``api_usage`` row. The
expression evaluator is a small whitelist over Python's AST: arithmetic,
comparisons, boolean logic, conditional expressions and a fixed function set.
No attribute access, indexing, assignment, loops, comprehensions, imports or IO
are accepted.

All money arithmetic uses ``Decimal``; amounts are rounded to two decimal
places with half-up rounding only at the presentation/aggregation boundary.
Models without a valid rule (or whose formula fails) are reported as unpriced
rather than zero.
"""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_gateway.core import config
from agent_gateway.core.config_defaults import PROXY_PRICING_DEFAULTS
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext

logger = setup_logging("token_proxy", json_format=True)

MAX_FORMULA_CHARS = 4096
MAX_FORMULA_NODES = 512
TWO_PLACES = Decimal("0.01")

VARIABLE_NAMES = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    }
)
FUNCTION_NAMES = frozenset(
    {"min", "max", "abs", "round", "floor", "ceil", "hour_in", "weekday_in"}
)

_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Name,
    ast.Constant,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.USub,
    ast.UAdd,
    ast.Not,
    ast.And,
    ast.Or,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Load,
)


class FormulaError(ValueError):
    """Invalid or failing pricing formula."""


@dataclass(frozen=True)
class CompiledFormula:
    source: str
    tree: ast.Expression


@dataclass(frozen=True)
class PricingRule:
    provider: str
    model: str
    formula: str
    compiled: CompiledFormula


@dataclass(frozen=True)
class PricingConfig:
    """Validated pricing configuration.

    ``valid`` is False when the section itself is invalid (for example a
    currency symbol that is not one character); in that case no rows are
    priced and callers must surface the configuration problem instead of 0.
    """

    currency_symbol: str
    rules: Mapping[tuple[str, str], PricingRule]
    valid: bool
    warnings: tuple[str, ...] = ()
    fingerprint: str = ""


_EMPTY_CONFIG = PricingConfig(
    currency_symbol="",
    rules=MappingProxyType({}),
    valid=False,
    warnings=(),
    fingerprint="",
)


def _validate_tree(tree: ast.AST) -> None:
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_FORMULA_NODES:
        raise FormulaError("formula is too complex")
    call_funcs = {
        id(node.func)
        for node in nodes
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    for node in nodes:
        if not isinstance(node, _ALLOWED_NODES):
            raise FormulaError(f"unsupported expression: {type(node).__name__}")
        if isinstance(node, ast.Name):
            if id(node) in call_funcs:
                continue
            if node.id not in VARIABLE_NAMES:
                raise FormulaError(f"unknown variable: {node.id}")
        elif isinstance(node, ast.Call):
            if (
                not isinstance(node.func, ast.Name)
                or node.func.id not in FUNCTION_NAMES
            ):
                raise FormulaError("only whitelisted functions may be called")
            if node.keywords:
                raise FormulaError("keyword arguments are not supported")
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    raise FormulaError("star arguments are not supported")
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, str)):
                raise FormulaError("unsupported constant")


@lru_cache(maxsize=512)
def compile_formula(source: str) -> CompiledFormula:
    text = source.strip()
    if not text:
        raise FormulaError("formula is empty")
    if len(text) > MAX_FORMULA_CHARS:
        raise FormulaError("formula is too long")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"syntax error: {exc.msg}") from exc
    _validate_tree(tree)
    return CompiledFormula(source=text, tree=tree)


@lru_cache(maxsize=128)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise FormulaError(f"unknown timezone: {name}") from exc


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise FormulaError("row timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise FormulaError("row timestamp is invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise FormulaError(f"{label} must be numeric")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise FormulaError(f"{label} is not numeric") from exc
    raise FormulaError(f"{label} must be numeric")


def _quantity(row: Mapping[str, Any], name: str) -> Decimal:
    raw = row.get(name, 0)
    if raw is None:
        return Decimal(0)
    if isinstance(raw, bool):
        return Decimal(int(raw))
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw))
    try:
        return Decimal(str(raw))
    except InvalidOperation as exc:
        raise FormulaError(f"{name} is not numeric") from exc


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return value != 0
    raise FormulaError("condition must be boolean")


def _eval_node(node: ast.AST, row: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, row)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return node.value
        if isinstance(node.value, int):
            return Decimal(node.value)
        if isinstance(node.value, float):
            return Decimal(str(node.value))
        if isinstance(node.value, str):
            return node.value
        raise FormulaError("unsupported constant")
    if isinstance(node, ast.Name):
        return _quantity(row, node.id)
    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, row)
        if isinstance(node.op, ast.Not):
            return not _truthy(operand)
        value = _as_decimal(operand, "operand")
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        left = _as_decimal(_eval_node(node.left, row), "operand")
        right = _as_decimal(_eval_node(node.right, row), "operand")
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise FormulaError("division by zero")
                return left / right
            if isinstance(node.op, ast.Mod):
                if right == 0:
                    raise FormulaError("division by zero")
                return left % right
        except InvalidOperation as exc:
            raise FormulaError("arithmetic error") from exc
        raise FormulaError("unsupported operator")
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            for operand_node in node.values:
                if not _truthy(_eval_node(operand_node, row)):
                    return False
            return True
        for operand_node in node.values:
            if _truthy(_eval_node(operand_node, row)):
                return True
        return False
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, row)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval_node(comparator, row)
            a = _as_decimal(left, "comparison")
            b = _as_decimal(right, "comparison")
            if isinstance(op, ast.Eq):
                ok = a == b
            elif isinstance(op, ast.NotEq):
                ok = a != b
            elif isinstance(op, ast.Lt):
                ok = a < b
            elif isinstance(op, ast.LtE):
                ok = a <= b
            elif isinstance(op, ast.Gt):
                ok = a > b
            elif isinstance(op, ast.GtE):
                ok = a >= b
            else:
                raise FormulaError("unsupported comparison")
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return (
            _eval_node(node.body, row)
            if _truthy(_eval_node(node.test, row))
            else _eval_node(node.orelse, row)
        )
    if isinstance(node, ast.Call):
        assert isinstance(node.func, ast.Name)
        name = node.func.id
        args = [_eval_node(arg, row) for arg in node.args]
        return _call(name, args, row)
    raise FormulaError(f"unsupported expression: {type(node).__name__}")


def _call(name: str, args: list[Any], row: Mapping[str, Any]) -> Any:
    if name in ("hour_in", "weekday_in"):
        if len(args) != 1 or not isinstance(args[0], str):
            raise FormulaError(f"{name} expects one timezone string")
        local = _parse_timestamp(row.get("timestamp")).astimezone(_zone(args[0]))
        return Decimal(local.hour if name == "hour_in" else local.weekday())
    if not args:
        raise FormulaError(f"{name} expects arguments")
    values = [_as_decimal(arg, f"{name} argument") for arg in args]
    if name == "min":
        return min(values)
    if name == "max":
        return max(values)
    if name == "abs":
        if len(values) != 1:
            raise FormulaError("abs expects one argument")
        return abs(values[0])
    if name == "floor":
        if len(values) != 1:
            raise FormulaError("floor expects one argument")
        return values[0].to_integral_value(rounding=ROUND_FLOOR)
    if name == "ceil":
        if len(values) != 1:
            raise FormulaError("ceil expects one argument")
        return values[0].to_integral_value(rounding=ROUND_CEILING)
    if name == "round":
        if len(values) not in (1, 2):
            raise FormulaError("round expects one or two arguments")
        digits = 0
        if len(values) == 2:
            if values[1] != values[1].to_integral_value():
                raise FormulaError("round digits must be an integer")
            digits = int(values[1])
        try:
            quantum = Decimal(1) if digits == 0 else Decimal(1).scaleb(-digits)
            return values[0].quantize(quantum, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise FormulaError("round failed") from exc
    raise FormulaError(f"unknown function: {name}")


def evaluate_formula(compiled: CompiledFormula, row: Mapping[str, Any]) -> Decimal:
    result = _eval_node(compiled.tree, row)
    value = _as_decimal(result, "formula result")
    if value < 0:
        raise FormulaError("formula result is negative")
    return value


def format_amount(value: Decimal) -> str:
    """Round to two decimals (half-up) and render a fixed two-decimal string."""
    return str(value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))


def round_amount(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def pricing_from_payload(payload: Mapping[str, Any]) -> PricingConfig:
    """Build a validated PricingConfig from the config accessor payload."""
    default_symbol = str(PROXY_PRICING_DEFAULTS["currencySymbol"])
    raw_symbol = payload.get("currency_symbol", default_symbol)
    warnings: list[str] = []
    if (
        not isinstance(raw_symbol, str)
        or len(raw_symbol) != 1
        or not raw_symbol.strip()
    ):
        warnings.append("pricing.currencySymbol must be exactly one character")
        return PricingConfig(
            currency_symbol="",
            rules=MappingProxyType({}),
            valid=False,
            warnings=tuple(warnings),
            fingerprint="invalid",
        )
    rules: dict[tuple[str, str], PricingRule] = {}
    raw_models = payload.get("models", [])
    items = raw_models if isinstance(raw_models, list) else []
    for item in items:
        if not isinstance(item, Mapping):
            warnings.append("pricing.models entry must be an object")
            continue
        provider_raw = item.get("provider", "")
        model_raw = item.get("model", "")
        formula_raw = item.get("formula", "")
        provider = provider_raw.strip() if isinstance(provider_raw, str) else ""
        model = model_raw.strip() if isinstance(model_raw, str) else ""
        formula = formula_raw.strip() if isinstance(formula_raw, str) else ""
        if not provider:
            warnings.append("pricing rule is missing provider")
            continue
        if not model:
            warnings.append(f"pricing rule for {provider} is missing model")
            continue
        label = f"{provider}/{model}"
        if not formula:
            warnings.append(f"pricing rule for {label} has an empty formula")
            continue
        if (provider, model) in rules:
            warnings.append(f"duplicate pricing rule for {label}; using the first")
            continue
        try:
            compiled = compile_formula(formula)
        except FormulaError as exc:
            warnings.append(f"pricing rule for {label} is invalid: {exc}")
            continue
        rules[(provider, model)] = PricingRule(
            provider=provider, model=model, formula=formula, compiled=compiled
        )
    fingerprint_raw = json.dumps(
        {
            "currency_symbol": raw_symbol,
            "rules": [(r.provider, r.model, r.formula) for r in rules.values()],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(fingerprint_raw.encode("utf-8")).hexdigest()[:16]
    return PricingConfig(
        currency_symbol=raw_symbol,
        rules=MappingProxyType(rules),
        valid=True,
        warnings=tuple(warnings),
        fingerprint=fingerprint,
    )


def load_pricing_config(context: TenantContext | None = None) -> PricingConfig:
    payload = config.proxy_pricing(context)
    result = pricing_from_payload(payload)
    for warning in result.warnings:
        logger.warning(
            json.dumps({"msg": "proxy_pricing_config_warning", "detail": warning})
        )
    return result


def cost_for_model(
    pricing: PricingConfig, provider: str, model: str, row: Mapping[str, Any]
) -> Decimal | None:
    """Return the exact Decimal cost for one row, or None when no valid rule exists."""
    if not pricing.valid:
        return None
    rule = pricing.rules.get((provider, model))
    if rule is None:
        return None
    return evaluate_formula(rule.compiled, row)


def pricing_fingerprint(pricing: PricingConfig) -> str:
    return pricing.fingerprint


_EMPTY_PRICING = _EMPTY_CONFIG
