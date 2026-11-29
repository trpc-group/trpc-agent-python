# Tencent is pleased to support the open source community by making tRPC-Agent-Python available.
#
# Copyright (C) 2026 Tencent. All rights reserved.
#
# tRPC-Agent-Python is licensed under Apache-2.0.
"""Unit tests for RougeEvaluator."""

import pytest

import trpc_agent_sdk.runners  # noqa: F401

from trpc_agent_sdk.evaluation import EvalMetric
from trpc_agent_sdk.evaluation import EvalStatus
from trpc_agent_sdk.evaluation import Invocation
from trpc_agent_sdk.evaluation import PrebuiltMetrics
from trpc_agent_sdk.evaluation import RougeEvaluator
from trpc_agent_sdk.types import Content, Part


class TestRougeEvaluator:
    """Test suite for RougeEvaluator."""

    @pytest.fixture
    def skip_if_no_rouge(self):
        """Skip test if rouge_score not installed."""
        try:
            import rouge_score  # noqa: F401
        except ImportError:
            pytest.skip("rouge-score not installed")

    def test_init_with_eval_metric(self, skip_if_no_rouge):
        """Test constructor with EvalMetric."""
        m = EvalMetric(
            metric_name=PrebuiltMetrics.RESPONSE_MATCH_SCORE.value,
            threshold=0.8,
        )
        ev = RougeEvaluator(eval_metric=m)
        assert ev._threshold == 0.8

    def test_init_both_raises(self, skip_if_no_rouge):
        """Test that both threshold and eval_metric raises ValueError."""
        m = EvalMetric(
            metric_name=PrebuiltMetrics.RESPONSE_MATCH_SCORE.value,
            threshold=0.5,
        )
        with pytest.raises(ValueError):
            RougeEvaluator(threshold=0.8, eval_metric=m)

    def test_get_metric_info(self, skip_if_no_rouge):
        """Test get_metric_info returns correct metric name."""
        info = RougeEvaluator.get_metric_info()
        assert info.metric_name == PrebuiltMetrics.RESPONSE_MATCH_SCORE.value
        assert info.metric_value_info.interval is not None
        assert info.metric_value_info.interval.min_value == 0.0
        assert info.metric_value_info.interval.max_value == 1.0

    def test_empty_invocations_are_not_evaluated(self, skip_if_no_rouge):
        metric = EvalMetric(metric_name=PrebuiltMetrics.RESPONSE_MATCH_SCORE.value, threshold=0.8)
        result = RougeEvaluator(eval_metric=metric).evaluate_invocations([], [])

        assert result.overall_eval_status == EvalStatus.NOT_EVALUATED
        assert result.overall_score is None
        assert result.per_invocation_results == []

    @pytest.mark.parametrize("actual_count, expected_count", [(0, 1), (1, 0)])
    def test_missing_invocations_on_one_side_are_reported(self, skip_if_no_rouge, actual_count, expected_count):
        metric = EvalMetric(metric_name=PrebuiltMetrics.RESPONSE_MATCH_SCORE.value, threshold=0.8)
        evaluator = RougeEvaluator(eval_metric=metric)

        turn = Invocation(user_content=Content(parts=[Part(text="Name a color.")]))
        with pytest.raises(ValueError, match="ROUGE requires invocations on both sides"):
            evaluator.evaluate_invocations([turn] * actual_count, [turn] * expected_count)
