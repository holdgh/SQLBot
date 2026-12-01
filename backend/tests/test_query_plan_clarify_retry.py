"""阶段一 CLARIFY-RETRY 兜底单测（零 LLM）：问题25 重试抹掉澄清信号时回填首轮 ambiguity。"""
from apps.chat.schemas.query_plan import QueryPlan, preserve_clarify


def _mk(ambiguity: dict) -> QueryPlan:
    return QueryPlan.model_validate({
        "query_type": "aggregate",
        "metrics": [{"metric_name": "m"}],
        "ambiguity": ambiguity,
    })


def test_restore_when_retry_drops_clarify():
    orig = _mk({"need_clarification": True, "reason": "x", "options": ["a", "b"]})
    retry = _mk({"need_clarification": False})
    out = preserve_clarify(retry, orig.ambiguity)
    assert out.ambiguity.need_clarification is True
    assert out.ambiguity.reason == "x"
    assert out.ambiguity.options == ["a", "b"]


def test_noop_when_orig_not_clarify():
    orig = _mk({"need_clarification": False})
    retry = _mk({"need_clarification": False})
    assert preserve_clarify(retry, orig.ambiguity).ambiguity.need_clarification is False


def test_keep_retry_ambiguity_when_still_clarify():
    orig = _mk({"need_clarification": True, "reason": "orig", "options": ["o"]})
    retry = _mk({"need_clarification": True, "reason": "retry", "options": ["r"]})
    assert preserve_clarify(retry, orig.ambiguity).ambiguity.reason == "retry"


def test_inputs_not_mutated():
    orig = _mk({"need_clarification": True, "reason": "x", "options": ["a"]})
    retry = _mk({"need_clarification": False})
    preserve_clarify(retry, orig.ambiguity)
    assert orig.ambiguity.need_clarification is True
    assert retry.ambiguity.need_clarification is False
