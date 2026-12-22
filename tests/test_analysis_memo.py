"""The compile-scoped analysis memo returns equal, independent answers; outside a scope nothing is cached."""
from backend import compiler


def test_repeated_analyses_inside_a_scope_are_equal_but_independent():
    calls = []

    @compiler._memoized_analysis
    def analyse(cells):
        calls.append(1)
        return [{"name": cell} for cell in cells]

    with compiler.shared_analysis():
        first = analyse(["a", "b"])
        first[0]["name"] = "mutated"
        second = analyse(["a", "b"])
        analyse(["c"])
    assert second == [{"name": "a"}, {"name": "b"}] and len(calls) == 2
    analyse(["c"])  # the next compile starts afresh: files and settings may have changed
    assert len(calls) == 3


def test_without_a_scope_every_call_runs():
    calls = []

    @compiler._memoized_analysis
    def analyse(value):
        calls.append(value)
        return value

    analyse(1)
    analyse(1)
    assert calls == [1, 1]


def test_multiline_string_lines_are_cached_but_each_caller_gets_its_own_set():
    source = 'def f():\n    """\n    # notebook-to-api: requires x\n    """\n    return 1\n'
    first = compiler._lines_inside_multiline_strings(source)
    first.add(99)
    assert compiler._lines_inside_multiline_strings(source) == {3, 4}
