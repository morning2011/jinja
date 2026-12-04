"""Tests for dynamic inheritance chains.

A template compiled once may extend a different parent on every render.  The
result of a render must only use the inheritance chain chosen for that
render, while the compiled template is safely reused by later renders.  The
same contract is exercised for synchronous and asynchronous rendering.
"""

import asyncio
import contextlib

import pytest
import trio

from jinja2 import DictLoader
from jinja2 import Environment
from jinja2 import TemplateRuntimeError

LAYOUT_TEMPLATE = """\
MARKER|{% block header %}MARKER-header{% endblock %}\
|{% block body %}MARKER-body{% endblock %}\
|{% for item in items %}<{% block row scoped %}\
MARKER-{{ item }}{% endblock %}>{% endfor %}\
|END-MARKER"""

MIDDLE_TEMPLATE = """\
{% extends layout %}\
{% block header %}middle-header({{ super() }}){% endblock %}\
{% block body %}middle-body[{{ super() }}]{% endblock %}\
{% block row %}{% set origin = 'middle' %}\
middle-{{ item }}({{ origin }}|{{ super() }}){% endblock %}"""

PAGE_TEMPLATE = """\
{% extends 'middle' %}\
{% block header %}page-header({{ super() }}){% endblock %}\
{% block body %}page-body[{{ super() }}]{% endblock %}\
{% block row %}({{ origin | default('none') }})\
page-{{ item }}({{ super() }}){% endblock %}"""

REFS_LAYOUT_TEMPLATE = """\
MARKER|{% block badge %}MARKER-badge{% endblock %}\
|{% block body %}MARKER-body{% endblock %}"""

REFS_MIDDLE_TEMPLATE = """\
{% extends layout %}{% block body %}\
middle({{ self.badge() }}|{{ super() }}){% endblock %}"""

REFS_PAGE_TEMPLATE = """\
{% extends 'refs_middle' %}\
{% block body %}page[{{ self.badge() }}|\
{{ self.badge() }}|{{ super() }}]{% endblock %}"""

STRICT_LAYOUT_TEMPLATE = """\
strict|{% block content required %}{% endblock %}\
|{% block extra required %}{% endblock %}|END-strict"""

LOOSE_LAYOUT_TEMPLATE = """\
loose|{% block content %}{% endblock %}|{% block extra %}{% endblock %}|END-loose"""

PLAIN_LAYOUT_TEMPLATE = """\
plain|{% block content %}plain-content{% endblock %}\
|{% block extra %}plain-extra{% endblock %}|END-plain"""

REQUIRED_MIDDLE_TEMPLATE = """\
{% extends layout %}{% block content %}middle({{ super() }}){% endblock %}"""

REQUIRED_PAGE_FULL_TEMPLATE = """\
{% extends 'required_middle' %}\
{% block content %}page({{ super() }}){% endblock %}\
{% block extra %}page-extra{% endblock %}"""

REQUIRED_PAGE_PARTIAL_TEMPLATE = """\
{% extends 'required_middle' %}{% block content %}page({{ super() }}){% endblock %}"""

ROW_STRICT_TEMPLATE = """\
{% for item in items %}<{% block row scoped required %}{% endblock %}>{% endfor %}"""

ROW_LOOSE_TEMPLATE = """\
{% for item in items %}<{% block row scoped %}{% endblock %}>{% endfor %}"""

ROW_MIDDLE_TEMPLATE = """\
{% extends layout %}{% block row %}middle-{{ item }}({{ super() }}){% endblock %}"""

ROW_PAGE_TEMPLATE = """\
{% extends 'row_middle' %}{% block row %}page-{{ item }}({{ super() }}){% endblock %}"""

ROW_PAGE_MISSING_TEMPLATE = """{% extends layout %}"""


def _layout(marker: str) -> str:
    return LAYOUT_TEMPLATE.replace("MARKER", marker)


def _refs_layout(marker: str) -> str:
    return REFS_LAYOUT_TEMPLATE.replace("MARKER", marker)


TEMPLATES = {
    "layout_alpha": _layout("alpha"),
    "layout_beta": _layout("beta"),
    "middle": MIDDLE_TEMPLATE,
    "page": PAGE_TEMPLATE,
    "refs_layout_alpha": _refs_layout("alpha"),
    "refs_layout_beta": _refs_layout("beta"),
    "refs_middle": REFS_MIDDLE_TEMPLATE,
    "refs_page": REFS_PAGE_TEMPLATE,
    "strict_layout": STRICT_LAYOUT_TEMPLATE,
    "loose_layout": LOOSE_LAYOUT_TEMPLATE,
    "plain_layout": PLAIN_LAYOUT_TEMPLATE,
    "required_middle": REQUIRED_MIDDLE_TEMPLATE,
    "required_page_full": REQUIRED_PAGE_FULL_TEMPLATE,
    "required_page_partial": REQUIRED_PAGE_PARTIAL_TEMPLATE,
    "row_strict": ROW_STRICT_TEMPLATE,
    "row_loose": ROW_LOOSE_TEMPLATE,
    "row_middle": ROW_MIDDLE_TEMPLATE,
    "row_page": ROW_PAGE_TEMPLATE,
    "row_page_missing": ROW_PAGE_MISSING_TEMPLATE,
}


@pytest.fixture(params=["sync", "asyncio", "trio"])
def inheritance_env(request):
    """Return an environment and a render function covering sync and async.

    The async variants run through asyncio and trio, the same backends the
    rest of the async tests use, so the inheritance contract is checked
    against the real asynchronous rendering path.
    """
    if request.param == "sync":
        env = Environment(loader=DictLoader(TEMPLATES))

        def render(name, **context):
            return env.get_template(name).render(**context)
    else:
        env = Environment(loader=DictLoader(TEMPLATES), enable_async=True)

        def render(name, **context):
            async def render_one():
                return await env.get_template(name).render_async(**context)

            if request.param == "asyncio":
                return asyncio.run(render_one())

            return trio.run(render_one)

    return env, render


def _expected_page(marker):
    return (
        f"{marker}|page-header(middle-header({marker}-header))"
        f"|page-body[middle-body[{marker}-body]]"
        f"|<(none)page-1(middle-1(middle|{marker}-1))>"
        f"<(none)page-2(middle-2(middle|{marker}-2))>"
        f"|END-{marker}"
    )


def _expected_middle(marker):
    return (
        f"{marker}|middle-header({marker}-header)"
        f"|middle-body[{marker}-body]"
        f"|<middle-1(middle|{marker}-1)>"
        f"<middle-2(middle|{marker}-2)>"
        f"|END-{marker}"
    )


class TestDynamicInheritance:
    def test_parent_selected_for_each_render(self, inheritance_env):
        env, render = inheritance_env

        for marker in ("alpha", "beta", "alpha"):
            assert render("page", layout=f"layout_{marker}", items=[1, 2]) == (
                _expected_page(marker)
            )

    def test_intermediate_template_uses_selected_parent(self, inheritance_env):
        env, render = inheritance_env

        assert render("middle", layout="layout_alpha", items=[1, 2]) == (
            _expected_middle("alpha")
        )
        assert render("middle", layout="layout_beta", items=[1, 2]) == (
            _expected_middle("beta")
        )

    def test_ancestor_blocks_composed_through_current_chain(self, inheritance_env):
        env, render = inheritance_env

        # Each block is composed as page -> middle -> selected layout.  When
        # the selected layout changes, every level resolves against the new
        # ancestor, including the super() calls in the middle layer.
        alpha = render("page", layout="layout_alpha", items=[1])
        beta = render("page", layout="layout_beta", items=[1])
        assert "alpha-header" in alpha and "beta-header" not in alpha
        assert "beta-header" in beta and "alpha-header" not in beta
        assert alpha == (
            "alpha|page-header(middle-header(alpha-header))"
            "|page-body[middle-body[alpha-body]]"
            "|<(none)page-1(middle-1(middle|alpha-1))>|END-alpha"
        )
        assert beta == (
            "beta|page-header(middle-header(beta-header))"
            "|page-body[middle-body[beta-body]]"
            "|<(none)page-1(middle-1(middle|beta-1))>|END-beta"
        )

    def test_scoped_block_keeps_loop_variables_per_iteration(self, inheritance_env):
        env, render = inheritance_env

        # The row block is declared scoped by the selected layout, so each
        # iteration renders in its own local scope.  Overriding it in the
        # middle and page layers must not merge the local variables of one
        # iteration (or one layer) into another.
        assert render("page", layout="layout_alpha", items=[10, 20]) == (
            "alpha|page-header(middle-header(alpha-header))"
            "|page-body[middle-body[alpha-body]]"
            "|<(none)page-10(middle-10(middle|alpha-10))>"
            "<(none)page-20(middle-20(middle|alpha-20))>|END-alpha"
        )

    def test_scoped_block_local_variables_belong_to_their_layer(self, inheritance_env):
        env, render = inheritance_env

        # The middle block assigns origin = 'middle' in its local scope.  The
        # page block does not see that assignment; it falls back to 'none'.
        # The layout block sees neither, also falling back to 'none'.
        assert render("page", layout="layout_alpha", items=[1]) == (
            "alpha|page-header(middle-header(alpha-header))"
            "|page-body[middle-body[alpha-body]]"
            "|<(none)page-1(middle-1(middle|alpha-1))>|END-alpha"
        )

    def test_repeated_block_references_use_current_chain(self, inheritance_env):
        env, render = inheritance_env

        for marker in ("alpha", "beta", "alpha"):
            assert render("refs_page", layout=f"refs_layout_{marker}") == (
                f"{marker}|{marker}-badge"
                f"|page[{marker}-badge|{marker}-badge"
                f"|middle({marker}-badge|{marker}-body)]"
            )

    def test_compiled_template_reused_between_renders(self, inheritance_env):
        env, render = inheritance_env
        template = env.get_template("page")

        first = render("page", layout="layout_alpha", items=[1, 2])
        second = render("page", layout="layout_beta", items=[1, 2])
        third = render("page", layout="layout_alpha", items=[1, 2])

        assert env.get_template("page") is template
        assert first == third
        assert first != second


class TestRequiredBlocks:
    def test_full_override_produces_complete_page(self, inheritance_env):
        env, render = inheritance_env

        # The child chain overrides both required blocks, so the selected
        # layout renders a complete page without touching the required
        # check.
        assert render("required_page_full", layout="strict_layout") == (
            "strict|page(middle())|page-extra|END-strict"
        )

    def test_optional_layout_allows_unfilled_blocks(self, inheritance_env):
        env, render = inheritance_env

        # Without the required modifier an inherited chain may leave the
        # blocks empty and still produce a valid page.
        assert render("required_page_partial", layout="loose_layout") == (
            "loose|page(middle())||END-loose"
        )

    def test_missing_override_raises_template_runtime_error(self, inheritance_env):
        env, render = inheritance_env

        with pytest.raises(
            TemplateRuntimeError, match="Required block 'extra' not found"
        ):
            render("required_page_partial", layout="strict_layout")

    def test_failure_does_not_break_compiled_template(self, inheritance_env):
        env, render = inheritance_env
        template = env.get_template("required_page_partial")

        with pytest.raises(
            TemplateRuntimeError, match="Required block 'extra' not found"
        ):
            render("required_page_partial", layout="strict_layout")

        # The compiled template remains usable for a request whose chosen
        # chain leaves the blocks optional, and for one whose chain provides
        # a different set of ancestors.
        assert env.get_template("required_page_partial") is template
        assert render("required_page_partial", layout="loose_layout") == (
            "loose|page(middle())||END-loose"
        )
        assert render("required_page_partial", layout="plain_layout") == (
            "plain|page(middle(plain-content))|plain-extra|END-plain"
        )

    def test_required_scoped_block_in_loop(self, inheritance_env):
        env, render = inheritance_env

        assert render("row_page", layout="row_strict", items=[1, 2]) == (
            "<page-1(middle-1())><page-2(middle-2())>"
        )

        with pytest.raises(
            TemplateRuntimeError, match="Required block 'row' not found"
        ):
            render("row_page_missing", layout="row_strict", items=[1, 2])

        # The same compiled template renders under a lax layout, and the
        # successful chain still works after the failed request.
        assert render("row_page_missing", layout="row_loose", items=[1, 2]) == "<><>"
        assert render("row_page", layout="row_strict", items=[1, 2]) == (
            "<page-1(middle-1())><page-2(middle-2())>"
        )


class TestConcurrentAsyncRendering:
    def test_concurrent_renders_do_not_share_inheritance_chain(self):
        env = Environment(loader=DictLoader(TEMPLATES), enable_async=True)
        template = env.get_template("page")
        items = [1, 2]

        async def run():
            return await asyncio.gather(
                *(
                    template.render_async(layout=layout, items=items)
                    for layout in (
                        "layout_alpha",
                        "layout_beta",
                        "layout_alpha",
                        "layout_beta",
                    )
                )
            )

        results = asyncio.run(run())
        assert results == [
            _expected_page("alpha"),
            _expected_page("beta"),
            _expected_page("alpha"),
            _expected_page("beta"),
        ]
        assert env.get_template("page") is template

    def test_interleaved_streams_keep_their_own_chain(self):
        # Two generators from the same compiled template are advanced
        # alternately.  Each stream must keep the chain its own render
        # selected, even while the other stream is suspended mid-block.
        env = Environment(loader=DictLoader(TEMPLATES), enable_async=True)
        template = env.get_template("page")
        items = [1, 2]

        async def drain(*streams):
            chunks = [[] for _ in streams]

            async with contextlib.AsyncExitStack() as stack:
                for stream in streams:
                    stack.push_async_exit(contextlib.aclosing(stream))

                remaining = list(enumerate(streams))

                while remaining:
                    still_pending = []

                    for index, stream in remaining:
                        try:
                            chunks[index].append(await stream.__anext__())
                        except StopAsyncIteration:
                            continue

                        still_pending.append((index, stream))

                    remaining = still_pending

            return ["".join(parts) for parts in chunks]

        async def run():
            return await drain(
                template.generate_async(layout="layout_alpha", items=items),
                template.generate_async(layout="layout_beta", items=items),
            )

        alpha, beta = asyncio.run(run())
        assert alpha == _expected_page("alpha")
        assert beta == _expected_page("beta")
        assert env.get_template("page") is template
