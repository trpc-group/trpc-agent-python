# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Unit tests for trpc_agent_sdk.utils._tool_schema."""

import pytest
from google.genai.types import Schema
from google.genai.types import Type

from trpc_agent_sdk.utils import encode_enum_values
from trpc_agent_sdk.utils import genai_schema_to_json_schema
from trpc_agent_sdk.utils._tool_schema import _decode_enum_values
from trpc_agent_sdk.utils._tool_schema import _genai_type_name


class TestGenaiTypeName:
    """Tests for _genai_type_name."""

    def test_type_enum(self):
        assert _genai_type_name(Type.INTEGER) == "integer"
        assert _genai_type_name(Type.NULL) == "null"

    def test_string_value(self):
        assert _genai_type_name("STRING") == "string"

    def test_none(self):
        assert _genai_type_name(None) is None


class TestEncodeEnumValues:
    """Tests for encode_enum_values."""

    def test_string_values_unchanged(self):
        assert encode_enum_values(["a", "b"], "string") == ["a", "b"]

    def test_integer_values(self):
        assert encode_enum_values([0, 1], "integer") == ["0", "1"]

    def test_number_values(self):
        assert encode_enum_values([1.5, 2.5], "number") == ["1.5", "2.5"]

    def test_integer_accepts_whole_float(self):
        assert encode_enum_values([1.0, 2.0], "integer") == ["1", "2"]

    def test_boolean_values(self):
        assert encode_enum_values([True, False], "boolean") == ["true", "false"]

    def test_mixed_values_rejected(self):
        assert encode_enum_values([0, "1"], "integer") is None

    def test_wrong_type_rejected(self):
        assert encode_enum_values([1, 2], "string") is None

    def test_boolean_is_not_integer(self):
        assert encode_enum_values([True], "integer") is None

    def test_non_finite_number_rejected(self):
        assert encode_enum_values([float("nan")], "number") is None
        assert encode_enum_values([float("inf")], "number") is None

    def test_empty_values_rejected(self):
        assert encode_enum_values([], "integer") is None


class TestDecodeEnumValues:
    """Tests for _decode_enum_values."""

    def test_string_values_unchanged(self):
        assert _decode_enum_values(["a", "b"], "string") == ["a", "b"]

    def test_integer_values(self):
        assert _decode_enum_values(["0", "1"], "integer") == [0, 1]

    def test_number_values(self):
        assert _decode_enum_values(["1.5", "2.5"], "number") == [1.5, 2.5]

    def test_boolean_values(self):
        assert _decode_enum_values(["true", "false"], "boolean") == [True, False]

    def test_unparseable_value_rejected(self):
        assert _decode_enum_values(["a"], "integer") is None

    def test_wrong_json_type_rejected(self):
        assert _decode_enum_values(["1"], "boolean") is None

    def test_non_string_value_rejected(self):
        assert _decode_enum_values([1], "integer") is None

    @pytest.mark.parametrize("values,type_name", [
        ([0, 1], "integer"),
        ([1.5, 2.5], "number"),
        ([True, False], "boolean"),
        (["a", "b"], "string"),
    ])
    def test_round_trip(self, values, type_name):
        encoded = encode_enum_values(values, type_name)
        assert _decode_enum_values(encoded, type_name) == values


class TestGenaiSchemaToJsonSchema:
    """Tests for genai_schema_to_json_schema."""

    def test_none_returns_empty_object_schema(self):
        assert genai_schema_to_json_schema(None) == {"type": "object", "properties": {}}

    def test_numeric_enum_decoded(self):
        schema = Schema(type=Type.NUMBER, enum=["0", "1"], format="enum")
        assert genai_schema_to_json_schema(schema) == {"type": "number", "enum": [0, 1]}

    def test_string_enum_preserved(self):
        schema = Schema(type=Type.STRING, enum=["a", "b"])
        assert genai_schema_to_json_schema(schema) == {"type": "string", "enum": ["a", "b"]}

    def test_boolean_enum_decoded(self):
        schema = Schema(type=Type.BOOLEAN, enum=["true", "false"], format="enum")
        assert genai_schema_to_json_schema(schema) == {"type": "boolean", "enum": [True, False]}

    def test_invalid_enum_dropped(self):
        schema = Schema(type=Type.INTEGER, enum=["a"], format="enum")
        assert genai_schema_to_json_schema(schema) == {"type": "integer"}

    def test_nested_object(self):
        schema = Schema(type=Type.OBJECT,
                        properties={
                            "mode": Schema(type=Type.STRING, enum=["fast", "slow"]),
                            "limit": Schema(type=Type.INTEGER, description="Max results"),
                        },
                        required=["mode"])
        assert genai_schema_to_json_schema(schema) == {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["fast", "slow"]
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results"
                },
            },
            "required": ["mode"],
        }

    def test_defs_and_ref_restored(self):
        schema = Schema(defs={"Foo": Schema(type=Type.STRING)}, ref="#/defs/Foo")
        assert genai_schema_to_json_schema(schema) == {
            "$defs": {
                "Foo": {
                    "type": "string"
                }
            },
            "$ref": "#/$defs/Foo",
        }

    def test_any_of_restored(self):
        schema = Schema(any_of=[Schema(type=Type.STRING), Schema(type=Type.NULL)])
        assert genai_schema_to_json_schema(schema) == {"anyOf": [{"type": "string"}, {"type": "null"}]}

    def test_nullable_becomes_any_of(self):
        schema = Schema(type=Type.STRING, nullable=True)
        assert genai_schema_to_json_schema(schema) == {"anyOf": [{"type": "string"}, {"type": "null"}]}

    def test_nullable_object_becomes_any_of(self):
        schema = Schema(type=Type.OBJECT, properties={"name": Schema(type=Type.STRING)}, nullable=True)
        assert genai_schema_to_json_schema(schema) == {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string"
                        }
                    }
                },
                {
                    "type": "null"
                },
            ]
        }

    def test_typeless_string_enum_preserved(self):
        schema = Schema(enum=["a", "b"])
        result = genai_schema_to_json_schema(schema)
        assert result["enum"] == ["a", "b"]

    def test_object_enum_preserved(self):
        schema = Schema(type=Type.OBJECT, enum=["a", "b"])
        result = genai_schema_to_json_schema(schema)
        assert result["enum"] == ["a", "b"]

    def test_array_enum_preserved(self):
        schema = Schema(type=Type.ARRAY, enum=["a", "b"])
        result = genai_schema_to_json_schema(schema)
        assert result["enum"] == ["a", "b"]

    def test_enum_format_marker_dropped(self):
        schema = Schema(type=Type.INTEGER, enum=["1", "2"], format="enum")
        result = genai_schema_to_json_schema(schema)
        assert "format" not in result

    def test_other_format_preserved(self):
        schema = Schema(type=Type.STRING, format="date-time")
        assert genai_schema_to_json_schema(schema) == {"type": "string", "format": "date-time"}
