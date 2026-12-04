# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Helpers for converting tool schemas between JSON Schema and GenAI Schema."""

from __future__ import annotations

import copy
import json
import math
from typing import Any
from typing import Optional

from google.genai.types import Schema
from google.genai.types import Type

from trpc_agent_sdk.log import logger

# GenAI Schema stores enum values as strings only. Numeric and boolean values
# are encoded with their JSON literal representation so they can be restored
# when the schema is converted back to standard JSON Schema.
_ENCODABLE_ENUM_TYPES = ("integer", "number", "boolean")


def _genai_type_name(schema_type: Any) -> Optional[str]:
    """Return the lowercase JSON Schema type name for a GenAI schema type.

    Args:
        schema_type: A ``google.genai.types.Type`` value or its string form.

    Returns:
        The lowercase type name, or None when the type is unset.
    """
    if schema_type is None:
        return None
    if isinstance(schema_type, Type):
        return schema_type.value.lower()
    value = getattr(schema_type, "value", schema_type)
    if value is None:
        return None
    return str(value).lower()


def encode_enum_values(values: list[Any], type_name: Optional[str]) -> Optional[list[str]]:
    """Encode JSON Schema enum values into GenAI's string-based enum form.

    GenAI Schema only accepts ``list[str]`` for ``enum``. Numeric and boolean
    values are encoded as their JSON literal strings (``0`` -> ``"0"``,
    ``True`` -> ``"true"``) so they can be decoded back later.

    Args:
        values: Original JSON Schema enum values.
        type_name: Lowercase JSON Schema type name for the value.

    Returns:
        Encoded string values, or None if the values cannot be represented
        safely.
    """
    if not isinstance(values, list) or not values:
        return None

    if all(isinstance(value, str) for value in values):
        return list(values)

    if type_name not in _ENCODABLE_ENUM_TYPES:
        return None

    encoded: list[str] = []
    for value in values:
        if type_name == "integer":
            if isinstance(value, bool):
                return None
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            if not isinstance(value, int):
                return None
        elif type_name == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            if isinstance(value, float) and not math.isfinite(value):
                return None
        elif not isinstance(value, bool):
            return None
        encoded.append(json.dumps(value))
    return encoded


def _decode_enum_values(values: list[str], type_name: Optional[str]) -> Optional[list[Any]]:
    """Decode GenAI string enum values back into JSON Schema values.

    Args:
        values: Encoded enum values from GenAI Schema.
        type_name: Lowercase JSON Schema type name for the value.

    Returns:
        Decoded enum values, or None if any value cannot be decoded safely.
    """
    if not isinstance(values, list) or not values:
        return None

    if type_name in (None, "string"):
        if all(isinstance(value, str) for value in values):
            return list(values)
        return None

    if type_name not in _ENCODABLE_ENUM_TYPES:
        return None

    decoded: list[Any] = []
    for raw in values:
        if not isinstance(raw, str):
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if type_name == "integer":
            if isinstance(value, bool):
                return None
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            if not isinstance(value, int):
                return None
        elif type_name == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            if isinstance(value, float) and not math.isfinite(value):
                return None
        elif not isinstance(value, bool):
            return None
        decoded.append(value)
    return decoded


def genai_schema_to_json_schema(schema: Optional[Schema]) -> dict[str, Any]:
    """Convert a GenAI Schema object to a standard JSON Schema dictionary.

    This restores the standard JSON Schema field names and decodes enum values
    that were stored as strings by :func:`encode_enum_values`.

    Args:
        schema: GenAI Schema object to convert.

    Returns:
        A JSON Schema dictionary suitable for OpenAI or Anthropic tool
        declarations.
    """
    if not schema:
        return {"type": "object", "properties": {}}

    result: dict[str, Any] = {}

    type_name = _genai_type_name(schema.type)
    if type_name is None:
        if schema.properties or schema.required:
            type_name = "object"
        elif schema.items:
            type_name = "array"
        elif not schema.any_of and not schema.ref:
            type_name = "object"
    if type_name:
        result["type"] = type_name

    if schema.title:
        result["title"] = schema.title
    if schema.description:
        result["description"] = schema.description
    if schema.default is not None:
        result["default"] = copy.deepcopy(schema.default)
    if schema.required:
        result["required"] = list(schema.required)

    if schema.properties:
        result["properties"] = {name: genai_schema_to_json_schema(prop) for name, prop in schema.properties.items()}
    elif type_name == "object":
        result["properties"] = {}

    if schema.items:
        result["items"] = genai_schema_to_json_schema(schema.items)

    if schema.additional_properties is not None:
        if isinstance(schema.additional_properties, Schema):
            result["additionalProperties"] = genai_schema_to_json_schema(schema.additional_properties)
        else:
            result["additionalProperties"] = copy.deepcopy(schema.additional_properties)

    for source, target in (
        ("minimum", "minimum"),
        ("maximum", "maximum"),
        ("min_items", "minItems"),
        ("max_items", "maxItems"),
        ("min_length", "minLength"),
        ("max_length", "maxLength"),
        ("min_properties", "minProperties"),
        ("max_properties", "maxProperties"),
        ("pattern", "pattern"),
    ):
        value = getattr(schema, source, None)
        if value is not None:
            result[target] = value

    if schema.enum:
        if type_name in ("integer", "number", "boolean"):
            decoded = _decode_enum_values(schema.enum, type_name)
            if decoded is not None:
                result["enum"] = decoded
            else:
                logger.warning("Dropping enum values that cannot be decoded for type %s: %r", type_name, schema.enum)
        else:
            # GenAI stores every enum as a string. For string/object/array
            # schemas the values are already in their final form, so keep
            # them instead of dropping the constraint.
            result["enum"] = list(schema.enum)

    if schema.format and schema.format != "enum":
        result["format"] = schema.format

    if schema.defs:
        result["$defs"] = {name: genai_schema_to_json_schema(def_schema) for name, def_schema in schema.defs.items()}
    if schema.ref:
        result["$ref"] = schema.ref.replace("#/defs/", "#/$defs/")
    if schema.any_of:
        result["anyOf"] = [genai_schema_to_json_schema(sub_schema) for sub_schema in schema.any_of]

    if schema.nullable:
        if "anyOf" in result:
            result["anyOf"].append({"type": "null"})
        elif result.get("type") is not None and not schema.defs and not schema.ref:
            non_null = dict(result)
            result.clear()
            result["anyOf"] = [non_null, {"type": "null"}]
        elif isinstance(result.get("type"), str):
            result["type"] = [result["type"], "null"]
        else:
            logger.debug("Dropping nullable flag for schema without a concrete type")

    return result
