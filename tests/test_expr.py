import pytest

from harness import expr

CTX = {"call": {"verified": True, "source": "live", "registry_result": "eligible"},
       "env": {"BOOKING_MODE": "real"}, "tool": "commit", "result": {"status": "ok"}, "settings": {"max_rounds": 3}}


@pytest.mark.parametrize("text,expected", [
    ("call.verified == true", True),
    ("call.verified", True),
    ("!call.verified", False),
    ("call.registry_result != 'eligible'", False),
    ("env.BOOKING_MODE == 'real' && call.source == 'live'", True),
    ("env.BOOKING_MODE == 'real' && call.source == 'test'", False),
    ("tool == 'commit' && result.status == 'ok'", True),
    ("tool in ['commit', 'handoff'] || false", True),
    ("call.missing == null", True),
    ("call.missing.deeper == 'x'", False),
    ("settings.max_rounds >= 3", True),
    ("call.missing > 3", False),
])
def test_evaluate(text, expected):
    assert expr.truthy(text, CTX) is expected


@pytest.mark.parametrize("text", ["__import__('os')", "call.verified()", "1 + 1", "[x for x in y]", "lambda: 1", "a if b else c", "call["])
def test_only_the_safe_subset_parses(text):
    with pytest.raises(expr.ExprError):
        expr.compile_expr(text)


def test_names():
    assert expr.names("env.BOOKING_MODE == 'real' && call.source == 'live'") == {"env", "call"}
