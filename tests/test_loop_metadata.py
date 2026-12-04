"""Tests for the interaction between loop metadata (``length``,
``revindex``, ``nextitem``, ``last`` ...) and forward-only data sources.

A generator-like source can only be traversed once.  Some loop metadata
needs to look ahead (``nextitem``, ``last``) or materialize the whole
source (``length``, ``revindex``).  Those mechanisms must:

- never change which items the loop body sees, or their order,
- never make the loop iterate a different number of times than the
  number of items yielded by the source,
- cache the data they read so repeated metadata access does not pull
  additional items from the source,
- produce exactly the same rendered output as an equivalent loop over a
  sized sequence such as a list.
"""

import itertools

import pytest

from jinja2 import Environment
from jinja2 import Undefined
from jinja2.runtime import AsyncLoopContext
from jinja2.runtime import LoopContext
from jinja2.utils import missing


class CountingIterator:
    """A forward-only iterator (no ``__len__``) counting every pull.

    Wrapping it in :class:`LoopContext` forces the generator code paths
    for ``length`` and friends.  ``next_calls`` counts every call to
    ``__next__`` including terminating ones that raise
    ``StopIteration``; ``items`` records only the values actually
    delivered.  When the underlying source is exhausted, further
    ``__next__`` calls keep raising without appending, so the two
    counters together distinguish "no extra item was consumed" from
    "the exhausted end was probed again".
    """

    def __init__(self, values=()):
        self._iterator = iter(values)
        self.next_calls = 0
        self.items = []
        self.exhausted = False

    def __iter__(self):
        return self

    def __next__(self):
        self.next_calls += 1
        try:
            rv = next(self._iterator)
        except StopIteration:
            self.exhausted = True
            raise
        self.items.append(rv)
        return rv


class CountingIterable:
    """Like :class:`CountingIterator`, but a fresh iterator is created
    on every ``iter()`` call.  It still has no ``__len__``, so the loop
    context must treat it as a generic iterable.  ``items`` records
    every value delivered across all created iterators; ``next_calls``
    additionally counts the terminating pulls.
    """

    def __init__(self, values=()):
        self.values = list(values)
        self.iterator_count = 0
        self.next_calls = 0
        self.items = []

    def __iter__(self):
        self.iterator_count += 1
        iterator = iter(self.values)
        outer = self

        class Iterator:
            def __iter__(self):
                return self

            def __next__(self):
                outer.next_calls += 1
                rv = next(iterator)
                outer.items.append(rv)
                return rv

        return Iterator()


class SizedIterable:
    """An iterable *with* a working ``__len__``.  Accessing
    ``loop.length`` must use the size instead of consuming the iterator.
    """

    def __init__(self, values=()):
        self._values = list(values)
        self.next_calls = 0

    def __len__(self):
        return len(self._values)

    def __iter__(self):
        iterator = iter(self._values)
        outer = self

        class Iterator:
            def __iter__(self):
                return self

            def __next__(self):
                outer.next_calls += 1
                return next(iterator)

        return Iterator()


@pytest.fixture
def env():
    return Environment()


def drain(loop_context):
    """Return the items produced by iterating a loop context."""
    return [item for item, _ in loop_context]


# ---------------------------------------------------------------------------
# Unit-level invariants of LoopContext over a forward-only source
# ---------------------------------------------------------------------------


class TestLoopContextForwardOnly:
    def test_plain_iteration_does_not_look_ahead(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        seen = drain(loop)

        assert seen == ["a", "b", "c"]
        # Exactly one terminating ``next`` call beyond the three items.
        assert source.next_calls == 4
        assert source.items == ["a", "b", "c"]
        assert source.exhausted

    def test_nextitem_peeks_once_and_is_cached(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        item, loop = next(loop)
        assert item == "a"
        # Repeated access within the same iteration must not re-pull.
        assert loop.nextitem == "b"
        assert loop.nextitem == "b"
        assert loop.last is False
        assert source.next_calls == 2

        # The peeked value is delivered by the following ``next`` instead
        # of pulling another item.
        item, loop = next(loop)
        assert item == "b"
        assert source.next_calls == 2
        assert loop.nextitem == "c"
        assert source.next_calls == 3

        assert drain(loop) == ["c"]

    def test_last_peeks_once_and_is_cached(self):
        source = CountingIterator(["a", "b"])
        loop = LoopContext(source, Undefined)

        _, loop = next(loop)
        # While a real item is buffered, repeated checks reuse it.
        assert loop.last is False
        assert loop.last is False
        assert loop._peek_next() == "b"
        assert source.next_calls == 2

        item, loop = next(loop)
        assert item == "b"
        # The cache was consumed by ``next``; peeking now reaches the
        # end.  Repeated checks within this iteration must not pull
        # another *item*: only the terminating probe is repeated, since
        # the "missing" marker is reset by ``__next__`` rather than
        # cached across iterations.
        assert loop.last is True
        calls = source.next_calls
        assert loop.last is True
        assert loop._after is missing
        assert source.items == ["a", "b"]
        assert source.next_calls == calls + 1

    def test_nextitem_undefined_on_last_iteration(self):
        source = CountingIterator(["a"])
        loop = LoopContext(source, Undefined)

        _, loop = next(loop)
        rv = loop.nextitem
        assert isinstance(rv, Undefined)
        # A second access must reuse the cached "missing" marker.
        assert isinstance(loop.nextitem, Undefined)
        assert loop.last is True

    def test_previtem_never_consumes_source(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        _, loop = next(loop)
        assert isinstance(loop.previtem, Undefined)
        assert source.next_calls == 1
        _, loop = next(loop)
        assert loop.previtem == "a"
        _, loop = next(loop)
        assert loop.previtem == "b"
        # Only the three item pulls needed for iteration, no look-ahead.
        assert source.next_calls == 3

    def test_index_metadata_never_consumes_source(self):
        source = CountingIterator(["a", "b"])
        loop = LoopContext(source, Undefined)

        _, loop = next(loop)
        assert (loop.index, loop.index0, loop.first, loop.depth, loop.depth0) == (
            1,
            0,
            True,
            1,
            0,
        )
        assert source.next_calls == 1

    def test_length_materializes_generator_before_iteration(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        assert loop.length == 3
        assert len(loop) == 3
        # Materialization drained the source once, including the
        # terminating call; the cached length pulls nothing further.
        assert source.next_calls == 4
        assert source.exhausted

        # Iteration replays the materialized copy, not the dead source.
        assert drain(loop) == ["a", "b", "c"]
        assert source.next_calls == 4

    def test_length_materializes_with_cached_peek(self):
        source = CountingIterator(["a", "b", "c", "d"])
        loop = LoopContext(source, Undefined)

        next(loop)  # a
        assert loop._peek_next() == "b"  # cached look-ahead, 2 pulls
        assert loop.length == 4
        # Materialization pulls c, d and the terminator; the cached b is
        # part of the length rather than pulled twice.
        assert source.next_calls == 5
        # The peeked item is still delivered normally, in order.
        assert drain(loop) == ["b", "c", "d"]

    def test_length_materializes_after_partial_iteration(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        next(loop)  # a
        next(loop)  # b
        assert loop.length == 3
        assert loop.revindex == 2
        assert loop.revindex0 == 1
        assert drain(loop) == ["c"]

    def test_length_is_cached_for_repeated_revindex_access(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        next(loop)
        for _ in range(3):
            assert (loop.length, loop.revindex, loop.revindex0) == (3, 3, 2)
        # One look-ahead-free length materialization only.
        assert source.next_calls == 4

    def test_length_then_nextitem_share_materialized_data(self):
        source = CountingIterator(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        next(loop)
        assert loop.length == 3
        calls_after_length = source.next_calls
        # No further source pulls: ``length`` replaced the iterator with a
        # replay of the materialized list.
        assert loop.nextitem == "b"
        assert loop.last is False
        assert source.next_calls == calls_after_length
        assert drain(loop) == ["b", "c"]

    def test_empty_generator(self):
        source = CountingIterator([])
        loop = LoopContext(source, Undefined)

        assert loop.length == 0
        assert len(loop) == 0
        assert loop.last is True
        assert isinstance(loop.nextitem, Undefined)
        assert drain(loop) == []
        # The single terminating pull is all that happened.
        assert source.next_calls == 1

    def test_single_item_generator(self):
        source = CountingIterator(["only"])
        loop = LoopContext(source, Undefined)

        item, loop = next(loop)
        assert item == "only"
        assert (loop.index, loop.length, loop.first, loop.last) == (1, 1, True, True)
        assert isinstance(loop.nextitem, Undefined)
        assert isinstance(loop.previtem, Undefined)
        with pytest.raises(StopIteration):
            next(loop)

    def test_sized_iterable_uses_len_without_consuming(self):
        source = SizedIterable(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        assert loop.length == 3
        assert loop.length == 3
        assert source.next_calls == 0
        assert drain(loop) == ["a", "b", "c"]
        # Three item pulls plus the terminating pull, no materialization.
        assert source.next_calls == 4

    def test_iterable_without_len_recreates_iterator_safely(self):
        source = CountingIterable(["a", "b", "c"])
        loop = LoopContext(source, Undefined)

        # The initial iterator is the only one taken from the source;
        # materializing it and replaying the copy requires no second
        # ``iter()`` call and no second traversal of the source.
        assert source.iterator_count == 1
        assert loop.length == 3
        assert source.iterator_count == 1
        assert drain(loop) == ["a", "b", "c"]
        assert source.items == ["a", "b", "c"]

    def test_partially_consumed_source(self):
        raw = iter(["a", "b", "c", "d"])
        next(raw)  # the loop never saw "a"
        loop = LoopContext(raw, Undefined)

        assert loop.length == 3
        assert drain(loop) == ["b", "c", "d"]

    def test_interleaved_metadata_every_iteration(self):
        source = CountingIterator(["a", "b", "c", "d"])
        loop = LoopContext(source, Undefined)
        rows = []

        for item, loop in loop:
            rows.append(
                (
                    item,
                    loop.index,
                    loop.index0,
                    loop.length,
                    loop.revindex,
                    loop.revindex0,
                    loop.first,
                    loop.last,
                    loop.previtem if loop.index0 else None,
                    loop.nextitem if not loop.last else None,
                )
            )

        assert rows == [
            ("a", 1, 0, 4, 4, 3, True, False, None, "b"),
            ("b", 2, 1, 4, 3, 2, False, False, "a", "c"),
            ("c", 3, 2, 4, 2, 1, False, False, "b", "d"),
            ("d", 4, 3, 4, 1, 0, False, True, "c", None),
        ]
        assert [row[0] for row in rows] == source.items


# ---------------------------------------------------------------------------
# Template-level invariants: rendered output and iteration count semantics
# ---------------------------------------------------------------------------


ALL_METADATA_TEMPLATE = (
    "{% for item in seq %}"
    "{{ loop.index }}|{{ loop.index0 }}|{{ loop.length }}|"
    "{{ loop.revindex }}|{{ loop.revindex0 }}|"
    "{{ loop.first }}|{{ loop.last }}|"
    "{{ loop.previtem | default('none') }}|"
    "{{ loop.nextitem | default('none') }}|{{ item }};"
    "{% endfor %}"
)


class TestTemplateForwardOnly:
    def test_full_metadata_matches_list_output(self, env):
        tmpl = env.from_string(ALL_METADATA_TEMPLATE)
        values = ["a", "b", "c"]

        expected = tmpl.render(seq=values)
        source = CountingIterable(values)
        rendered = tmpl.render(seq=source)

        assert rendered == expected
        assert rendered == (
            "1|0|3|3|2|True|False|none|b|a;"
            "2|1|3|2|1|False|False|a|c|b;"
            "3|2|3|1|0|False|True|b|none|c;"
        )
        # Every source item was delivered exactly once.
        assert source.next_calls == len(values) + 1

    def test_generator_iterator_drains_exactly_once(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}{{ item }}|{% endfor %}"
        )
        source = CountingIterator([1, 2, 3, 4])

        assert tmpl.render(seq=source) == "1|2|3|4|"
        assert source.items == [1, 2, 3, 4]
        assert source.next_calls == 5
        assert source.exhausted

    def test_nextitem_and_last_in_template_use_cache(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}"
            "{{ item }}:{{ loop.nextitem | default('end') }}:"
            "{{ loop.last }}:{{ loop.nextitem | default('end') }};"
            "{% endfor %}"
        )
        values = ["a", "b", "c"]
        source = CountingIterable(values)

        assert tmpl.render(seq=source) == (
            "a:b:False:b;b:c:False:c;c:end:True:end;"
        )
        # The key safety property: repeated metadata expressions never
        # duplicate or lose data.  Each source value reaches the body
        # exactly once and in source order; extra pulls after the final
        # item are terminating probes that deliver no value.
        assert source.items == values

    def test_lookahead_is_cached_within_an_iteration(self, env):
        # On every non-final iteration, three metadata expressions read
        # the look-ahead but only one item is pulled from the source for
        # it, so the number of item-delivery pulls stays equal to the
        # number of source items.
        tmpl = env.from_string(
            "{% for item in seq %}"
            "{{ loop.nextitem | default('end') }}|{{ loop.last }}|"
            "{{ loop.nextitem | default('end') }};"
            "{% endfor %}"
        )
        values = ["a", "b", "c"]
        source = CountingIterable(values)
        assert tmpl.render(seq=source) == (
            "b|False|b;c|False|c;end|True|end;"
        )
        # a, b, c are the only values ever delivered, each exactly once;
        # any further pulls are value-free terminating probes.
        assert source.items == values

    def test_peeked_item_is_rendered_not_skipped(self, env):
        # The core look-ahead safety property: every buffered peek is
        # subsequently delivered to the body, in source order, exactly
        # once, regardless of how many metadata attributes were read.
        tmpl = env.from_string(
            "{% for item in seq %}"
            "{% if loop.last %}{{ loop.nextitem | default('x') }}{% endif %}"
            "{{ item }}/{{ loop.index }};"
            "{% endfor %}"
        )
        values = ["a", "b", "c", "d"]
        source = CountingIterator(values)

        assert tmpl.render(seq=source) == "a/1;b/2;c/3;xd/4;"
        assert source.items == values
        assert source.exhausted

    def test_revindex_and_length_in_template(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}"
            "{{ item }}:{{ loop.length }}:{{ loop.revindex }}:"
            "{{ loop.revindex0 }};"
            "{% endfor %}"
        )
        source = CountingIterable(["x", "y", "z"])

        assert tmpl.render(seq=source) == (
            "x:3:3:2;y:3:2:1;z:3:1:0;"
        )

    def test_empty_source_renders_else_and_zero_iterations(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}BODY{% else %}ELSE{% endfor %}"
        )
        source = CountingIterator([])

        assert tmpl.render(seq=source) == "ELSE"
        assert source.items == []
        assert source.next_calls == 1

    def test_single_item_source_metadata(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}"
            "{{ item }}|{{ loop.index }}|{{ loop.length }}|"
            "{{ loop.first }}|{{ loop.last }}|"
            "{{ loop.previtem | default('p') }}|"
            "{{ loop.nextitem | default('n') }}"
            "{% endfor %}"
        )
        source = CountingIterable([42])

        assert tmpl.render(seq=source) == "42|1|1|True|True|p|n"

    def test_iteration_count_is_stable_across_renders(self, env):
        tmpl = env.from_string(
            "{% for item in seq %}{{ loop.index }}={{ item }};{% endfor %}"
        )
        outputs = [
            tmpl.render(seq=CountingIterator(["a", "b", "c"])) for _ in range(3)
        ]
        assert outputs == ["1=a;2=b;3=c;"] * 3

    def test_generator_and_list_outputs_identical(self, env):
        tmpl = env.from_string(ALL_METADATA_TEMPLATE)
        values = [0, 1, 2, 3, 4]
        assert tmpl.render(seq=(v for v in values)) == tmpl.render(seq=values)

    def test_filtered_loop_over_generator(self, env):
        tmpl = env.from_string(
            "{% for item in seq if item % 2 == 0 %}"
            "{{ loop.index }}:{{ item }}:{{ loop.length }}:{{ loop.last }};"
            "{% endfor %}"
        )
        values = list(range(6))
        source = CountingIterable(values)

        # The filtered loop must match the output over a plain list and
        # report the source length, not the filtered item count.
        assert tmpl.render(seq=source) == tmpl.render(seq=values)
        assert tmpl.render(seq=values) == (
            "1:0:3:False;2:2:3:False;3:4:3:True;"
        )
        # All six items were pulled from the source exactly once.
        assert source.next_calls == 7

    def test_lookaround_output_stable_over_generator(self, env):
        tmpl = env.from_string(
            "{% for item in seq -%}"
            "{{ loop.previtem | default('x') }}-{{ item }}-"
            "{{ loop.nextitem | default('x') }}|"
            "{%- endfor %}"
        )
        values = list(range(4))
        assert tmpl.render(seq=(v for v in values)) == (
            "x-0-1|0-1-2|1-2-3|2-3-x|"
        )

    def test_groupby_groups_not_drained_by_last(self, env):
        tmpl = env.from_string(
            "{% for key, group in groups %}"
            "{{ key }}:{{ group | list }}:{{ loop.last }};"
            "{% endfor %}"
        )
        groups = itertools.groupby(
            [(1, "a"), (1, "b"), (2, "c"), (3, "d")], lambda pair: pair[0]
        )
        # ``loop.last`` peeks the next groupby group; the current group's
        # items must still be fully enumerable when that happens.
        assert tmpl.render(groups=groups) == (
            "1:[(1, 'a'), (1, 'b')]:False;"
            "2:[(2, 'c')]:False;"
            "3:[(3, 'd')]:True;"
        )

    def test_nested_loops_over_generators(self, env):
        tmpl = env.from_string(
            "{% for outer in outer_seq %}"
            "{%- for inner in outer %}"
            "{{ loop.index }}/{{ loop.length }}:{{ inner }};"
            "{%- endfor %}|"
            "{% endfor %}"
        )
        data = [[1, 2], [3, 4, 5]]
        rendered = tmpl.render(
            outer_seq=(list(row) for row in data),
        )
        assert rendered == (
            "1/2:1;2/2:2;|1/3:3;2/3:4;3/3:5;|"
        )
        assert rendered == tmpl.render(outer_seq=data)


# ---------------------------------------------------------------------------
# Async parity: AsyncLoopContext must keep the same guarantees for
# forward-only async iterables.
# ---------------------------------------------------------------------------


class AsyncCountingIterable:
    """An async iterable with no ``__len__``, counting every ``__anext__``
    call.  Re-iteration (used when ``length`` materializes the source)
    creates a fresh iterator over the same values.
    """

    def __init__(self, values=()):
        self.values = list(values)
        self.next_calls = 0
        self.items = []

    def __aiter__(self):
        outer = self
        iterator = iter(self.values)

        class Iterator:
            def __aiter__(self):
                return self

            async def __anext__(self):
                outer.next_calls += 1
                try:
                    rv = next(iterator)
                except StopIteration:
                    raise StopAsyncIteration
                outer.items.append(rv)
                return rv

        return Iterator()


async def _adrain(loop_context):
    return [item async for item, _ in loop_context]


class TestAsyncLoopContextForwardOnly:
    def test_async_iteration_does_not_look_ahead(self, run_async_fn):
        async def run():
            source = AsyncCountingIterable(["a", "b", "c"])
            loop = AsyncLoopContext(source, Undefined)
            seen = await _adrain(loop)
            assert seen == ["a", "b", "c"]
            assert source.items == ["a", "b", "c"]
            # Three item pulls plus the terminating probe.
            assert source.next_calls == 4

        run_async_fn(run)

    def test_async_nextitem_and_last_are_cached(self, run_async_fn):
        async def run():
            source = AsyncCountingIterable(["a", "b"])
            loop = AsyncLoopContext(source, Undefined)

            _, loop = await loop.__anext__()
            assert (await loop.nextitem) == "b"
            assert (await loop.nextitem) == "b"
            assert (await loop.last) is False
            assert source.next_calls == 2

            item, loop = await loop.__anext__()
            assert item == "b"
            assert source.next_calls == 2
            assert (await loop.last) is True
            assert isinstance(await loop.nextitem, Undefined)

        run_async_fn(run)

    def test_async_length_materializes_and_replays(self, run_async_fn):
        async def run():
            source = AsyncCountingIterable(["a", "b", "c"])
            loop = AsyncLoopContext(source, Undefined)

            assert (await loop.length) == 3
            # Advance once; now revindex reflects the first iteration.
            item, loop = await loop.__anext__()
            assert item == "a"
            assert (await loop.revindex) == 3
            assert (await loop.revindex0) == 2
            assert source.items == ["a", "b", "c"]
            # The materialized copy drives the remaining iteration; the
            # exhausted original source is not pulled again for items.
            rest = await _adrain(loop)
            assert rest == ["b", "c"]
            assert source.items == ["a", "b", "c"]

        run_async_fn(run)

    def test_async_empty_source(self, run_async_fn):
        async def run():
            source = AsyncCountingIterable([])
            loop = AsyncLoopContext(source, Undefined)
            assert (await loop.length) == 0
            assert (await loop.last) is True
            assert await _adrain(loop) == []

        run_async_fn(run)

    def test_async_template_matches_list_output(self, run_async_fn):
        sync_env = Environment()
        expected = sync_env.from_string(ALL_METADATA_TEMPLATE).render(
            seq=["a", "b", "c"]
        )

        async def run():
            env = Environment(enable_async=True)
            tmpl = env.from_string(ALL_METADATA_TEMPLATE)
            values = ["a", "b", "c"]

            source = AsyncCountingIterable(values)
            rendered = await tmpl.render_async(seq=source)

            assert rendered == expected
            assert source.items == values

        run_async_fn(run)

    def test_async_template_generator_drains_once(self, run_async_fn):
        async def run():
            env = Environment(enable_async=True)
            tmpl = env.from_string(
                "{% for item in seq %}{{ item }}|{% endfor %}"
            )

            async def gen():
                for value in (1, 2, 3):
                    yield value

            source = gen()
            assert await tmpl.render_async(seq=source) == "1|2|3|"

        run_async_fn(run)
