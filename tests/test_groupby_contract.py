"""Contract tests for the public ``groupby`` template filter.

These tests protect the behavior documented for ``groupby`` in the Jinja
filters documentation:

* the attribute supports dot notation for nested access;
* a missing attribute is replaced by the configured ``default``;
* grouping and sorting are case-insensitive unless ``case_sensitive=True``;
* the displayed group key keeps the original case of the first member while
  the grouping itself is case-insensitive;
* values are sorted first, so records with the same key keep their input
  relative order inside the group;
* the same records give identical groups whether they arrive through a
  (reusable) synchronous collection or a single-consumption async data
  source;
* an async source that fails is never delivered as a partial result, and a
  later invocation still works with its own configuration.
"""

from collections import namedtuple

import pytest

from jinja2 import Environment
from jinja2.filters import do_groupby


# --------------------------------------------------------------------------
# Test data and single-consumption async data source
# --------------------------------------------------------------------------


def make_records():
    """Directory records grouped by the nested ``address.city`` attribute.

    The cities deliberately mix case and include records missing the nested
    attribute at different depths so that nested resolution, the default and
    the case option all interact.
    """
    return [
        {"id": 1, "address": {"city": "Paris"}},
        {"id": 2, "address": {"city": "paris"}},
        {"id": 3, "address": {"city": "Lyon"}},
        {"id": 4, "address": {"city": "LYON"}},
        {"id": 5, "address": {"city": "PARIS"}},
        # Missing terminal attribute.
        {"id": 6, "address": {}},
        # Missing intermediate attribute, nested resolution must not raise.
        {"id": 7},
    ]


def make_flat_records():
    """Records grouped by a top-level attribute with mixed case keys."""
    return [
        {"id": 1, "k": "B"},
        {"id": 2, "k": "a"},
        {"id": 3, "k": "A"},
        {"id": 4, "k": "b"},
        {"id": 5, "k": "A"},
    ]


async def aiter_once(iterable):
    """Yield each item once; the resulting async iterator cannot be reused."""
    for item in iterable:
        yield item


async def failing_source():
    """An async data source that fails before it is fully consumed."""
    yield {"id": 1, "address": {"city": "Paris"}}
    raise RuntimeError("async source failed")
    yield {"id": 2, "address": {"city": "Lyon"}}  # pragma: no cover


def group_dicts(groups):
    """Normalize filter output to ``{display key: [member ids]}``."""
    return {grouper: [item["id"] for item in values] for grouper, values in groups}


# --------------------------------------------------------------------------
# Nested attribute resolution, default value and case-insensitive grouping
# --------------------------------------------------------------------------


def test_nested_attribute_with_default_is_case_insensitive(env):
    # Missing nested attributes are replaced by the default ("Lyon"), which
    # then participates in the case-insensitive grouping and merges with the
    # existing Lyon / LYON records.
    groups = do_groupby(env, make_records(), "address.city", default="Lyon")

    assert group_dicts(groups) == {
        "Lyon": [3, 4, 6, 7],
        "Paris": [1, 2, 5],
    }
    # Group order follows the case-insensitive key order.
    assert [grouper for grouper, _ in groups] == ["Lyon", "Paris"]


def test_nested_attribute_with_default_case_sensitive(env):
    # With case_sensitive=True the default only equals an actual "Lyon"
    # value; differently cased cities form their own groups.
    groups = do_groupby(
        env,
        make_records(),
        "address.city",
        default="Lyon",
        case_sensitive=True,
    )

    assert group_dicts(groups) == {
        "Lyon": [3, 6, 7],
        "LYON": [4],
        "PARIS": [5],
        "Paris": [1],
        "paris": [2],
    }


def test_default_keeps_its_own_group_when_no_value_matches(env):
    records = [
        {"id": 1, "address": {"city": "Paris"}},
        {"id": 2},
        {"id": 3, "address": {}},
    ]
    groups = do_groupby(env, records, "address.city", default="Lyon")

    assert group_dicts(groups) == {"Lyon": [2, 3], "Paris": [1]}


def test_nested_resolution_works_on_objects_through_getattr(env):
    City = namedtuple("City", "name")
    Place = namedtuple("Place", "city")
    Person = namedtuple("Person", "id,address")
    people = [
        Person(1, Place(City("Lyon"))),
        # A None intermediate object must resolve to Undefined, then default.
        Person(2, None),
        Person(3, Place(City("lyon"))),
    ]

    groups = do_groupby(env, people, "address.city.name", default="Lyon")

    assert {
        grouper: [person.id for person in values] for grouper, values in groups
    } == {"Lyon": [1, 2, 3]}


# --------------------------------------------------------------------------
# Displayed group key represents the actual members
# --------------------------------------------------------------------------


def test_display_key_uses_original_case_of_first_member(env):
    # The documentation states the key keeps the case of the first item in
    # the group. After stable sorting, "a" (id 2) precedes "A" (ids 3, 5)
    # and "B" (id 1) precedes "b" (id 4).
    groups = do_groupby(env, make_flat_records(), "k")

    result = {grouper: [item["id"] for item in values] for grouper, values in groups}
    assert result == {"a": [2, 3, 5], "B": [1, 4]}
    assert [grouper for grouper, _ in groups] == ["a", "B"]


def test_display_key_changes_with_member_order(env):
    # Leading with the uppercase variant makes the display key uppercase
    # while the group membership stays the same: the displayed name always
    # comes from a real member, never from a lowercased key.
    records = [
        {"id": 1, "k": "A"},
        {"id": 2, "k": "a"},
        {"id": 3, "k": "B"},
    ]
    groups = do_groupby(env, records, "k")

    normalized = [
        (grouper, [item["id"] for item in values]) for grouper, values in groups
    ]
    assert normalized == [
        ("A", [1, 2]),
        ("B", [3]),
    ]


def test_case_sensitive_groups_keep_each_casing(env):
    groups = do_groupby(env, make_flat_records(), "k", case_sensitive=True)

    assert {
        grouper: [item["id"] for item in values] for grouper, values in groups
    } == {"A": [3, 5], "B": [1], "a": [2], "b": [4]}


# --------------------------------------------------------------------------
# Stable in-group ordering
# --------------------------------------------------------------------------


def test_same_key_records_keep_input_order(env):
    records = [
        {"id": 1, "k": "x", "seq": "first"},
        {"id": 2, "k": "X", "seq": "second"},
        {"id": 3, "k": "x", "seq": "third"},
        {"id": 4, "k": "y", "seq": "fourth"},
        {"id": 5, "k": "Y", "seq": "fifth"},
    ]
    groups = do_groupby(env, records, "k")

    assert [
        (grouper, [item["seq"] for item in values]) for grouper, values in groups
    ] == [
        ("x", ["first", "second", "third"]),
        ("y", ["fourth", "fifth"]),
    ]


def test_default_group_also_preserves_input_order(env):
    records = [
        {"id": 1},
        {"id": 2, "k": "a"},
        {"id": 3},
        {"id": 4, "k": "A"},
        {"id": 5},
    ]
    groups = do_groupby(env, records, "k", default="missing")

    assert group_dicts(groups) == {"a": [2, 4], "missing": [1, 3, 5]}


# --------------------------------------------------------------------------
# Sync collection vs single-consumption async source must be equivalent
# --------------------------------------------------------------------------


GROUPBY_TEMPLATE = (
    "{%- for grouper, items in "
    "records|groupby(attr, default=default, case_sensitive=case_sensitive) -%}"
    "{{ grouper }}:{{ items|map(attribute='id')|join(',') }}\n"
    "{% endfor -%}"
)


@pytest.fixture
def env_async():
    return Environment(enable_async=True)


@pytest.mark.parametrize(
    ("default", "case_sensitive"),
    [
        ("Lyon", False),
        ("Lyon", True),
        # No default on a dataset where every record has the attribute.
        (None, False),
    ],
)
def test_sync_and_async_produce_identical_groups(
    env, env_async, run_async_fn, default, case_sensitive
):
    if default is None:
        records = [r for r in make_records() if "address" in r and r["address"]]
    else:
        records = make_records()

    sync_groups = do_groupby(
        env,
        records,
        "address.city",
        default=default,
        case_sensitive=case_sensitive,
    )

    async def render_async():
        # A fresh async generator: it may be consumed exactly once, so the
        # filter must not attempt to iterate it more than once.
        tmpl = env_async.from_string(GROUPBY_TEMPLATE)
        return await tmpl.render_async(
            records=aiter_once(records),
            attr="address.city",
            default=default,
            case_sensitive=case_sensitive,
        )

    sync_rendered = env.from_string(GROUPBY_TEMPLATE).render(
        records=records,
        attr="address.city",
        default=default,
        case_sensitive=case_sensitive,
    )
    async_rendered = run_async_fn(render_async)

    # Rendered output (group display names and members) is identical.
    assert async_rendered == sync_rendered

    # And the structured grouping matches the synchronous result as well.
    async_groups = run_async_fn(
        lambda: do_groupby(
            env_async,
            aiter_once(records),
            "address.city",
            default=default,
            case_sensitive=case_sensitive,
        )
    )
    assert [
        (grouper, [item["id"] for item in values]) for grouper, values in async_groups
    ] == [
        (grouper, [item["id"] for item in values]) for grouper, values in sync_groups
    ]


def test_async_source_is_consumed_only_once(env_async, run_async_fn):
    records = make_flat_records()
    consumed = []

    async def counting_source():
        for item in records:
            consumed.append(item["id"])
            yield item

    async def run():
        return await do_groupby(env_async, counting_source(), "k")

    groups = run_async_fn(run)

    # Every record was pulled exactly once despite sorting and grouping.
    assert consumed == [item["id"] for item in records]
    assert group_dicts(groups) == {"a": [2, 3, 5], "B": [1, 4]}


# --------------------------------------------------------------------------
# Async failure: no partial result, later requests keep their own config
# --------------------------------------------------------------------------


def test_async_failure_propagates_without_partial_result(env_async, run_async_fn):
    async def run():
        return await do_groupby(
            env_async, failing_source(), "address.city", default="Lyon"
        )

    # The failure must surface; a partially built group list must not be
    # returned as if grouping had completed.
    with pytest.raises(RuntimeError, match="async source failed"):
        run_async_fn(run)


def test_async_failure_does_not_corrupt_later_requests(env_async, run_async_fn):
    async def failing_render():
        tmpl = env_async.from_string(GROUPBY_TEMPLATE)
        return await tmpl.render_async(
            records=failing_source(),
            attr="address.city",
            default="Lyon",
            case_sensitive=False,
        )

    with pytest.raises(RuntimeError):
        run_async_fn(failing_render)

    # A subsequent request with its own case_sensitive configuration works
    # and is not affected by the failed request.
    async def later_request():
        return await do_groupby(
            env_async,
            aiter_once(make_flat_records()),
            "k",
            case_sensitive=True,
        )

    groups = run_async_fn(later_request)
    assert {
        grouper: [item["id"] for item in values] for grouper, values in groups
    } == {"A": [3, 5], "B": [1], "a": [2], "b": [4]}

    # Another later request with a default keeps its own configuration too.
    async def default_request():
        return await do_groupby(
            env_async,
            aiter_once(make_records()),
            "address.city",
            default="Lyon",
        )

    default_groups = run_async_fn(default_request)
    assert group_dicts(default_groups) == {
        "Lyon": [3, 4, 6, 7],
        "Paris": [1, 2, 5],
    }


def test_async_failure_through_template_raises(env_async, run_async_fn):
    async def run():
        tmpl = env_async.from_string(
            "{% for city, items in records|groupby('address.city', default='Lyon') %}"
            "{{ city }}:{{ items|map(attribute='id')|join(',') }};"
            "{% endfor %}"
        )
        await tmpl.render_async(records=failing_source())

    with pytest.raises(RuntimeError, match="async source failed"):
        run_async_fn(run)
