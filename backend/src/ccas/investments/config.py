"""Load opt-in broker sources without exposing YAML values in diagnostics."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from ccas.config import _APP_ROOT, Settings, _resolve_path_value
from ccas.shared.validation import NormalizedBankCode, normalize_bank_code

logger = logging.getLogger(__name__)


def _is_sensitive(value: str) -> bool:
    return bool(
        re.search(r"[A-Z]\d{9}", value)
        or re.search(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)", value)
        or re.search(
            r"(?i)\b(?:password|passwd|token|session_secret|secret|bearer)\s*[:=]\s*\S+",
            value,
        )
    )


# Keep quoted phrases and grouped operands together. Only positive, top-level
# restrictions count, so text inside another term cannot supply a missing field.
_FILTER_TERM = re.compile(r'(?:[^\s"(){}]|"[^"]*"|\([^()]*\)|\{[^{}]*\})++(?:\s+|$)')


_FILTER_ERROR = (
    "expected from: and subject: without placeholders. "
    "Use from:(a OR b) for multiple senders"
)
_GROUP_MEMBER = re.compile(r'(?:"[^"]*"|[^\s"(){}]+)(?:\s+|$)')


def _positive_operand(operand: str) -> bool:
    if not operand.startswith(("(", "{")):
        value = operand.strip('"').strip()
        return bool(value) and not value.startswith("-")

    group = operand[1:-1].strip()
    pos = 0
    needs_member = True
    while pos < len(group):
        match = _GROUP_MEMBER.match(group, pos)
        if not match:
            return False
        member = match.group().rstrip()
        if member == "OR":
            if needs_member:
                return False
            needs_member = True
        else:
            value = member.strip('"').strip()
            if not value or value.startswith("-"):
                return False
            needs_member = False
        pos = match.end()
    return not needs_member


def _restricts_sender_and_subject(query: str) -> bool:
    if "<" in query or ">" in query:
        return False
    required = {"from", "subject"}
    query = query.strip()
    pos = 0
    while pos < len(query):
        match = _FILTER_TERM.match(query, pos)
        if not match:
            return False
        term = match.group().rstrip()
        if term == "OR" or term.startswith("{"):
            return False
        field, _, operand = term.partition(":")
        field = field.lower()
        if field in {"from", "subject"}:
            if not _positive_operand(operand):
                return False
            required.discard(field)
        pos = match.end()
    return not required


class BrokersConfigError(ValueError):
    """Invalid broker source configuration."""


class _BrokersLoader(yaml.SafeLoader):
    """Reject duplicate keys instead of silently overriding opt-in switches."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.constructor.ConstructorError(
                None, None, "duplicate key", node.start_mark
            )
        return mapping


class BrokerSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    source_code: NormalizedBankCode
    enabled: bool = False
    broker_code: NormalizedBankCode
    broker_name: str = Field(min_length=1)
    document_type: Literal[
        "monthly_statement",
        "sub_brokerage_monthly",
        "sub_brokerage_daily",
        "daily_statement",
        "notice",
    ]
    content: Literal["pdf"]
    gmail_filter: str
    password_ref: NormalizedBankCode
    password_rule_hint: str = Field(repr=False)
    parser: Literal["text_export"]
    lookback_days: int | None = Field(default=None, ge=0)

    @field_validator("gmail_filter")
    @classmethod
    def validate_filter(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("enabled") and not _restricts_sender_and_subject(value):
            raise ValueError(_FILTER_ERROR)
        return value

    @field_validator("password_rule_hint")
    @classmethod
    def validate_hint(cls, value: str) -> str:
        if _is_sensitive(value):
            raise ValueError("sensitive password hint")
        return value


class BrokersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    enabled: bool = False
    lookback_days: int = Field(default=120, ge=0)
    sources: list[BrokerSource] = Field(default_factory=list)


def resolve_brokers_config_path(settings: Settings) -> Path:
    if settings.brokers_config_path is not None:
        return _resolve_path_value(settings.brokers_config_path)
    directory = os.environ.get("BANK_CONFIG_DIR")
    return (
        _resolve_path_value(directory) if directory else _APP_ROOT.parent / "config"
    ) / "brokers.yaml"


def _validation_message(data: object, error: ValidationError) -> str:
    # Pydantic messages and contexts can contain the entire source mapping.
    issues = error.errors(include_input=False, include_context=False, include_url=False)
    issue = issues[0]
    loc = issue["loc"]
    prefix = "brokers.yaml"
    if (
        len(loc) >= 2
        and loc[0] == "sources"
        and isinstance(loc[1], int)
        and isinstance(data, dict)
    ):
        index = loc[1]
        prefix += f" sources[{index}]"
        source = data["sources"][index]
        if isinstance(source, dict) and isinstance(source.get("source_code"), str):
            try:
                code = normalize_bank_code(source["source_code"])
            except ValueError:
                pass
            else:
                if not _is_sensitive(code):
                    prefix += f" ({code})"
        loc = loc[2:]
        fields = BrokerSource.model_fields
    else:
        fields = BrokersConfig.model_fields
    field = "configuration"
    if loc:
        field = str(loc[0]) if loc[0] in fields else "unknown field"
    reason = issue["type"]
    if reason == "value_error":
        reason = {
            "gmail_filter": _FILTER_ERROR,
            "password_rule_hint": "sensitive password hint",
        }.get(field, "invalid code")
    return f"{prefix} {field}: {reason}"


def load_brokers_config(settings: Settings) -> BrokersConfig:
    """Only an absent file implies an opt-out. Never propagate raw parser errors."""
    path = resolve_brokers_config_path(settings)
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_BrokersLoader)
    except FileNotFoundError:
        if settings.brokers_config_path is not None:
            logger.warning(
                "BROKERS_CONFIG_PATH file missing, broker collection disabled"
            )
        return BrokersConfig()
    except (
        yaml.YAMLError,
        ValueError,
        OverflowError,
        RecursionError,
        LookupError,
        AttributeError,
        TypeError,
    ) as exc:
        # Explicit scalar tags can fail in PyYAML constructors with non-YAML errors.
        message = "brokers.yaml: invalid YAML"
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            message += f" at line {mark.line + 1}, column {mark.column + 1}"
    except OSError:
        message = "brokers.yaml: cannot read file"
    else:
        try:
            config = BrokersConfig.model_validate(data)
        except ValidationError as exc:
            message = _validation_message(data, exc)
        else:
            seen: set[str] = set()
            for index, source in enumerate(config.sources):
                if source.source_code in seen:
                    raise BrokersConfigError(
                        f"brokers.yaml sources[{index}] duplicate source_code"
                    )
                seen.add(source.source_code)
            return config

    # Raise outside the handler so even __context__ contains no input values.
    raise BrokersConfigError(message)
