"""Unit tests for the i18n ``trans`` plural block contract.

A plural ``{% trans %}`` block hands three kinds of data to the i18n
layer through different entry points:

* the plural count expression is passed as the ``n`` argument of
  ``ngettext`` / ``npgettext`` and must be evaluated exactly once per
  render, with the same value used for plural selection and for named
  interpolation;
* named ``{{ variable }}`` tags become ``%(name)s`` placeholders in the
  message and are supplied as formatting variables;
* interpolated values are HTML-escaped when autoescaping is active,
  while the translatable text itself is treated as trusted markup.

The contract is exercised in both gettext modes (the classic
``gettext``/``ngettext`` calls with generated ``%`` formatting and the
``newstyle_gettext`` wrappers that own formatting and escaping) and for
both rendering entries -- synchronous ``Template.render`` and
asynchronous ``Template.render_async`` (run under both asyncio and
trio).  The parity tests install one shared :class:`RecordingTranslations`
double on one environment/template so that both entries are driven by
the exact same translation results and call log.
"""

from __future__ import annotations

import pytest
from markupsafe import Markup

from jinja2 import Environment

# ---------------------------------------------------------------------------
# Templates and the exact message strings extracted from them.
# ---------------------------------------------------------------------------

PLURAL_TEMPLATE = (
    "{% trans count=counter() %}"
    "{{ count }} {{ name }} item"
    "{% pluralize %}"
    "{{ count }} {{ name }} items"
    "{% endtrans %}"
)
PLURAL_SINGULAR_MSG = "%(count)s %(name)s item"
PLURAL_PLURAL_MSG = "%(count)s %(name)s items"

# The count is bound under the special name ``num``; newstyle gettext
# injects ``num`` into the formatting mapping from the ``n`` argument.
NUM_PLURAL_TEMPLATE = (
    "{% trans num=counter() %}{{ num }} apple"
    "{% pluralize %}{{ num }} apples{% endtrans %}"
)
NUM_SINGULAR_MSG = "%(num)s apple"
NUM_PLURAL_MSG = "%(num)s apples"

CONTEXT_PLURAL_TEMPLATE = (
    "{% trans 'fruit' count=counter() %}"
    "{{ count }} {{ name }} apple"
    "{% pluralize %}{{ count }} {{ name }} apples{% endtrans %}"
)
CONTEXT_PLURAL_ARGS = (
    "fruit",
    "%(count)s %(name)s apple",
    "%(count)s %(name)s apples",
)

CONTEXT_SINGULAR_TEMPLATE = "{% trans 'fruit' %}{{ name }} apple{% endtrans %}"
CONTEXT_SINGULAR_MSG = "%(name)s apple"

CONTEXT_SINGULAR_HTML_TEMPLATE = (
    "{% trans 'fruit' %}<i>{{ name }}</i> apple{% endtrans %}"
)
CONTEXT_SINGULAR_HTML_MSG = "<i>%(name)s</i> apple"
SCOPED_CONTEXT_SINGULAR_HTML_TEMPLATE = (
    "{% autoescape true %}" + CONTEXT_SINGULAR_HTML_TEMPLATE + "{% endautoescape %}"
)

SINGULAR_TEMPLATE = "{% trans %}{{ name }} greeting{% endtrans %}"
SINGULAR_MSG = "%(name)s greeting"

NAMED_VARS_TEMPLATE = (
    "{% trans greeting=greeting, who=name %}{{ greeting }}, {{ who }}!{% endtrans %}"
)
NAMED_VARS_MSG = "%(greeting)s, %(who)s!"

STATIC_HTML_TEMPLATE = "{% trans %}<strong>{{ name }}</strong> hi{% endtrans %}"
STATIC_HTML_MSG = "<strong>%(name)s</strong> hi"

SCOPED_ESCAPE_TEMPLATE = (
    "{% autoescape true %}{% trans %}{{ name }} greeting"
    "{% endtrans %}{% endautoescape %}"
)
SCOPED_NO_ESCAPE_TEMPLATE = (
    "{% autoescape false %}{% trans %}{{ name }} greeting"
    "{% endtrans %}{% endautoescape %}"
)

# Plural blocks that contain trusted static HTML alongside an escaped
# interpolation variable.  Used to pin escaping on the plural entry
# points both when autoescape is configured on the environment and when
# it is enabled only by a scoped ``{% autoescape %}`` block (where the
# generated output has no outer escape call).
PLURAL_HTML_TEMPLATE = (
    "{% trans count=1 %}"
    "<i>{{ name }}</i> {{ count }} item"
    "{% pluralize %}<i>{{ name }}</i> {{ count }} items{% endtrans %}"
)
PLURAL_HTML_S_MSG = "<i>%(name)s</i> %(count)s item"
PLURAL_HTML_P_MSG = "<i>%(name)s</i> %(count)s items"
SCOPED_PLURAL_HTML_TEMPLATE = (
    "{% autoescape true %}" + PLURAL_HTML_TEMPLATE + "{% endautoescape %}"
)

CONTEXT_PLURAL_HTML_TEMPLATE = (
    "{% trans 'fruit' count=1 %}"
    "<i>{{ name }}</i> {{ count }} apple"
    "{% pluralize %}<i>{{ name }}</i> {{ count }} apples{% endtrans %}"
)
CONTEXT_PLURAL_HTML_ARGS = (
    "fruit",
    "<i>%(name)s</i> %(count)s apple",
    "<i>%(name)s</i> %(count)s apples",
)
SCOPED_CONTEXT_PLURAL_HTML_TEMPLATE = (
    "{% autoescape true %}" + CONTEXT_PLURAL_HTML_TEMPLATE + "{% endautoescape %}"
)

# A literal percent in the template source is doubled while the message
# is built; the formatting step turns it back into a single percent.
PERCENT_WITH_VAR_TEMPLATE = "{% trans %}{{ name }}: 100% done{% endtrans %}"
PERCENT_WITH_VAR_MSG = "%(name)s: 100%% done"
PERCENT_NO_VAR_TEMPLATE = "{% trans %}100% done{% endtrans %}"


# ---------------------------------------------------------------------------
# Test doubles and environment factory.
# ---------------------------------------------------------------------------


def make_counter(value=2):
    """Return a callable count expression with an evaluation counter."""
    state = {"calls": 0}

    def counter():
        state["calls"] += 1
        return value

    counter.state = state  # type: ignore[attr-defined]
    return counter


def make_increasing_counter(start=1):
    """Return a counter whose successive evaluations return new values."""
    state = {"calls": 0, "value": start}

    def counter():
        state["calls"] += 1
        result = state["value"]
        state["value"] += 1
        return result

    counter.state = state  # type: ignore[attr-defined]
    return counter


class RecordingTranslations:
    """Recording gettext double shared by every rendering entry.

    Every entry-point call is appended to :attr:`calls` as
    ``(entry_name, positional_args)``.  The default behavior echoes the
    selected message unchanged so Jinja performs the ``%(name)s``
    interpolation; a ``catalog`` maps exact message strings to translated
    templates for parity tests.
    """

    def __init__(self, catalog=None, plural=None):
        self.calls: list[tuple[str, tuple]] = []
        self.catalog = dict(catalog or {})
        # Match the standard gettext convention: only n == 1 is singular.
        self._is_plural = plural if plural is not None else (lambda n: n != 1)

    def _render_message(self, message):
        return self.catalog.get(message, message)

    def gettext(self, message):
        self.calls.append(("gettext", (message,)))
        return self._render_message(message)

    def ngettext(self, singular, plural, n):
        self.calls.append(("ngettext", (singular, plural, n)))
        message = plural if self._is_plural(n) else singular
        return self._render_message(message)

    def pgettext(self, context, message):
        self.calls.append(("pgettext", (context, message)))
        return self._render_message(message)

    def npgettext(self, context, singular, plural, n):
        self.calls.append(("npgettext", (context, singular, plural, n)))
        message = plural if self._is_plural(n) else singular
        return self._render_message(message)

    def snapshot(self):
        return list(self.calls)

    def clear(self):
        self.calls.clear()


class ModernFakeTranslations:
    """Minimal translations object providing the modern gettext API."""

    def __init__(self):
        self.log: list[tuple[str, tuple]] = []

    def gettext(self, message):
        self.log.append(("gettext", (message,)))
        return message

    def ngettext(self, singular, plural, n):
        self.log.append(("ngettext", (singular, plural, n)))
        return singular if n == 1 else plural

    def pgettext(self, context, message):
        self.log.append(("pgettext", (context, message)))
        return message

    def npgettext(self, context, singular, plural, n):
        self.log.append(("npgettext", (context, singular, plural, n)))
        return singular if n == 1 else plural


class LegacyFakeTranslations(ModernFakeTranslations):
    """Translations object exposing the old ``ugettext``/``ungettext`` names."""

    def ugettext(self, message):
        self.log.append(("ugettext", (message,)))
        return message

    def ungettext(self, singular, plural, n):
        self.log.append(("ungettext", (singular, plural, n)))
        return singular if n == 1 else plural


def build_env(mode="classic", autoescape=False, enable_async=False, translations=None):
    """Build an i18n environment wired to a :class:`RecordingTranslations`.

    ``mode`` is ``"classic"`` (raw gettext callables plus generated
    ``%`` formatting) or ``"newstyle"`` (the extension's formatting and
    escaping wrappers).
    """
    recorder = translations or RecordingTranslations()
    env = Environment(
        extensions=["jinja2.ext.i18n"],
        autoescape=autoescape,
        enable_async=enable_async,
    )
    if mode == "newstyle":
        env.install_gettext_callables(
            recorder.gettext,
            recorder.ngettext,
            newstyle=True,
            pgettext=recorder.pgettext,
            npgettext=recorder.npgettext,
        )
    else:
        env.globals.update(
            gettext=recorder.gettext,
            ngettext=recorder.ngettext,
            pgettext=recorder.pgettext,
            npgettext=recorder.npgettext,
        )
    return env, recorder


# ---------------------------------------------------------------------------
# Singular / plural selection and exact call parameters.
# ---------------------------------------------------------------------------


class TestPluralSelectionAndCalls:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    @pytest.mark.parametrize(
        "n,use_plural",
        [(0, True), (1, False), (2, True), (5, True)],
        ids=["n=0", "n=1", "n=2", "n=5"],
    )
    def test_ngettext_arguments_and_selection(self, mode, n, use_plural):
        env, rec = build_env(mode)
        counter = make_counter(n)
        template = env.from_string(PLURAL_TEMPLATE)

        output = template.render(counter=counter, name="Ada")

        # The count expression is evaluated once and the translation
        # entry is invoked exactly once per render.
        assert counter.state["calls"] == 1
        assert len(rec.calls) == 1
        entry, args = rec.calls[0]
        assert entry == "ngettext"
        assert args == (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, n)

        branch = "items" if use_plural else "item"
        assert output == f"{n} Ada {branch}"

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_count_is_evaluated_once_and_drives_both_roles(self, mode):
        # A counter that returns a different value on every evaluation
        # exposes any path that evaluates the count expression twice:
        # plural selection would use the first value while interpolation
        # would render the second.
        env, rec = build_env(mode)
        counter = make_increasing_counter(start=1)
        template = env.from_string(
            "{% trans count=counter() %}{{ count }} item"
            "{% pluralize %}{{ count }} items{% endtrans %}"
        )

        output = template.render(counter=counter)

        assert counter.state["calls"] == 1
        assert rec.calls == [("ngettext", ("%(count)s item", "%(count)s items", 1))]
        assert output == "1 item"

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_num_named_count_uses_n_argument_for_interpolation(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(NUM_PLURAL_TEMPLATE)

        counter_five = make_counter(5)
        assert template.render(counter=counter_five) == "5 apples"
        assert counter_five.state["calls"] == 1
        assert rec.calls == [("ngettext", (NUM_SINGULAR_MSG, NUM_PLURAL_MSG, 5))]

        assert template.render(counter=make_counter(1)) == "1 apple"
        # The second render adds one more entry call to the shared log.
        assert len(rec.calls) == 2

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_repeated_renders_are_independent(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(PLURAL_TEMPLATE)

        assert template.render(counter=make_counter(1), name="A") == "1 A item"
        assert template.render(counter=make_counter(2), name="B") == "2 B items"
        assert rec.calls == [
            ("ngettext", (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, 1)),
            ("ngettext", (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, 2)),
        ]


# ---------------------------------------------------------------------------
# Named interpolation.
# ---------------------------------------------------------------------------


class TestNamedInterpolation:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_multiple_named_variables(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(NAMED_VARS_TEMPLATE)

        output = template.render(greeting="Hello", name="Ada")

        assert output == "Hello, Ada!"
        assert rec.calls == [("gettext", (NAMED_VARS_MSG,))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_body_variable_becomes_placeholder(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(SINGULAR_TEMPLATE)

        assert template.render(name="World") == "World greeting"
        assert rec.calls == [("gettext", (SINGULAR_MSG,))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_header_binding_aliases_context_name(self, mode):
        # ``{% trans count=total %}`` binds the placeholder name
        # ``count`` to the context variable ``total``.
        env, rec = build_env(mode)
        template = env.from_string(
            "{% trans count=total %}{{ count }} thing{% endtrans %}"
        )

        assert template.render(total=42) == "42 thing"
        assert rec.calls == [("gettext", ("%(count)s thing",))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_percent_literal_round_trip(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(PERCENT_WITH_VAR_TEMPLATE)

        output = template.render(name="sale")

        # The parser escapes the literal percent for the %-formatting
        # step; the recorded message therefore carries ``%%`` and the
        # rendered HTML contains a single percent.
        assert output == "sale: 100% done"
        assert rec.calls == [("gettext", (PERCENT_WITH_VAR_MSG,))]

    def test_percent_literal_without_variables_differs_by_mode(self):
        classic_env, classic_rec = build_env("classic")
        new_env, new_rec = build_env("newstyle")
        classic_template = classic_env.from_string(PERCENT_NO_VAR_TEMPLATE)
        new_template = new_env.from_string(PERCENT_NO_VAR_TEMPLATE)

        assert classic_template.render() == "100% done"
        assert new_template.render() == "100% done"

        # Classic mode un-doubles the message when there are no variables
        # and no formatting is applied in generated code; newstyle always
        # formats (even with an empty mapping), so it keeps the doubled
        # form for the raw gettext call.
        assert classic_rec.calls == [("gettext", ("100% done",))]
        assert new_rec.calls == [("gettext", ("100%% done",))]


# ---------------------------------------------------------------------------
# Context-aware entries (pgettext / npgettext) and direct function calls.
# ---------------------------------------------------------------------------


class TestContextGettextEntries:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    @pytest.mark.parametrize("n,word", [(1, "apple"), (2, "apples")])
    def test_trans_context_plural_uses_npgettext(self, mode, n, word):
        env, rec = build_env(mode)
        template = env.from_string(CONTEXT_PLURAL_TEMPLATE)

        output = template.render(counter=make_counter(n), name="red")

        assert output == f"{n} red {word}"
        assert rec.calls == [("npgettext", (*CONTEXT_PLURAL_ARGS, n))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_trans_context_singular_uses_pgettext(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(CONTEXT_SINGULAR_TEMPLATE)

        assert template.render(name="green") == "green apple"
        assert rec.calls == [("pgettext", ("fruit", CONTEXT_SINGULAR_MSG))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_direct_gettext_family_calls_record_exact_arguments(self, mode):
        env, rec = build_env(mode)
        template = env.from_string(
            "{{ _('alias msg') }}|"
            "{{ gettext('get msg') }}|"
            "{{ ngettext('one', 'many', 1) }}|"
            "{{ ngettext('one', 'many', 2) }}|"
            "{{ pgettext('ctx', 'p msg') }}|"
            "{{ npgettext('ctx', 'one', 'many', 3) }}"
        )

        assert template.render() == ("alias msg|get msg|one|many|p msg|many")
        assert rec.calls == [
            ("gettext", ("alias msg",)),
            ("gettext", ("get msg",)),
            ("ngettext", ("one", "many", 1)),
            ("ngettext", ("one", "many", 2)),
            ("pgettext", ("ctx", "p msg")),
            ("npgettext", ("ctx", "one", "many", 3)),
        ]


# ---------------------------------------------------------------------------
# Escaping results.
# ---------------------------------------------------------------------------


class TestEscaping:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_interpolated_value_escaped_with_autoescape(self, mode):
        env, rec = build_env(mode, autoescape=True)
        template = env.from_string(SINGULAR_TEMPLATE)
        dangerous = "<script>alert(1)</script>"

        output = template.render(name=dangerous)

        assert output == "&lt;script&gt;alert(1)&lt;/script&gt; greeting"
        # Escaping happens after the translation entry returns; the raw
        # entry still receives the unescaped placeholder message.
        assert rec.calls == [("gettext", (SINGULAR_MSG,))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_interpolated_value_raw_without_autoescape(self, mode):
        env, rec = build_env(mode, autoescape=False)
        template = env.from_string(SINGULAR_TEMPLATE)

        output = template.render(name="<script>alert(1)</script>")

        assert output == "<script>alert(1)</script> greeting"
        assert rec.calls == [("gettext", (SINGULAR_MSG,))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_static_markup_in_message_is_trusted(self, mode):
        env, _ = build_env(mode, autoescape=True)
        template = env.from_string(STATIC_HTML_TEMPLATE)

        assert template.render(name="<x>") == ("<strong>&lt;x&gt;</strong> hi")

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_markup_values_are_not_escaped_twice(self, mode):
        env, _ = build_env(mode, autoescape=True)
        template = env.from_string("{% trans %}{{ name }} {{ html }}{% endtrans %}")

        output = template.render(name="<u>", html=Markup("<b>ok</b>"))

        assert output == "&lt;u&gt; <b>ok</b>"

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_scoped_autoescape_enabled(self, mode):
        # Environment defaults to no escaping; the autoescape block flips
        # it on for the translation block only.
        env, _ = build_env(mode, autoescape=False)
        template = env.from_string(SCOPED_ESCAPE_TEMPLATE)

        assert template.render(name="<b>") == "&lt;b&gt; greeting"

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_scoped_autoescape_disabled(self, mode):
        env, _ = build_env(mode, autoescape=True)
        template = env.from_string(SCOPED_NO_ESCAPE_TEMPLATE)

        assert template.render(name="<b>") == "<b> greeting"

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_plural_static_markup_trusted_with_env_autoescape(self, mode):
        env, rec = build_env(mode, autoescape=True)
        template = env.from_string(PLURAL_HTML_TEMPLATE)

        assert template.render(name="<b>") == "<i>&lt;b&gt;</i> 1 item"
        assert rec.calls == [("ngettext", (PLURAL_HTML_S_MSG, PLURAL_HTML_P_MSG, 1))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_scoped_autoescape_plural_escapes_variables_not_markup(self, mode):
        # The environment defaults to no escaping, so the compiled output
        # has no outer escape wrapper; the trans layer must escape itself
        # based on the active eval context.
        env, rec = build_env(mode, autoescape=False)
        template = env.from_string(SCOPED_PLURAL_HTML_TEMPLATE)

        assert template.render(name="<b>") == "<i>&lt;b&gt;</i> 1 item"
        assert rec.calls == [("ngettext", (PLURAL_HTML_S_MSG, PLURAL_HTML_P_MSG, 1))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_scoped_autoescape_context_plural_escapes(self, mode):
        env, rec = build_env(mode, autoescape=False)
        template = env.from_string(SCOPED_CONTEXT_PLURAL_HTML_TEMPLATE)

        assert template.render(name="<b>") == "<i>&lt;b&gt;</i> 1 apple"
        assert rec.calls == [("npgettext", (*CONTEXT_PLURAL_HTML_ARGS, 1))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_scoped_autoescape_context_singular_escapes(self, mode):
        env, rec = build_env(mode, autoescape=False)
        template = env.from_string(SCOPED_CONTEXT_SINGULAR_HTML_TEMPLATE)

        assert template.render(name="<b>") == "<i>&lt;b&gt;</i> apple"
        assert rec.calls == [("pgettext", ("fruit", CONTEXT_SINGULAR_HTML_MSG))]


# ---------------------------------------------------------------------------
# The two rendering entries (sync / async) share one translation result.
# ---------------------------------------------------------------------------


class TestRenderingEntryParity:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    @pytest.mark.parametrize("autoescape", [False, True])
    def test_sync_render_and_async_render_share_results(
        self, mode, autoescape, run_async_fn
    ):
        catalog = {
            PLURAL_SINGULAR_MSG: "DE: %(count)s %(name)s Einzel",
            PLURAL_PLURAL_MSG: "DE: %(count)s %(name)s Teile",
        }
        recorder = RecordingTranslations(catalog=catalog)
        env, _ = build_env(
            mode, autoescape=autoescape, enable_async=True, translations=recorder
        )
        template = env.from_string(PLURAL_TEMPLATE)

        # Synchronous entry on an async-capable environment.
        sync_counter = make_counter(2)
        sync_output = template.render(counter=sync_counter, name="<ana>")
        sync_log = recorder.snapshot()
        assert sync_counter.state["calls"] == 1
        recorder.clear()

        # Asynchronous entry, run by the conftest fixture under both
        # asyncio and trio.  The same recorder/catalog is reused.
        async_counter = make_counter(2)

        async def render_async():
            return await template.render_async(counter=async_counter, name="<ana>")

        async_output = run_async_fn(render_async)
        async_log = recorder.snapshot()
        assert async_counter.state["calls"] == 1

        expected_name = "&lt;ana&gt;" if autoescape else "<ana>"
        expected = f"DE: 2 {expected_name} Teile"

        assert sync_output == expected
        assert async_output == expected
        # Both entries hand the exact same arguments to the shared
        # translation entries and produce the same call sequence.
        assert (
            async_log
            == sync_log
            == [("ngettext", (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, 2))]
        )

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_render_and_generate_share_results(self, mode):
        env_render, rec_render = build_env(mode)
        render_template = env_render.from_string(PLURAL_TEMPLATE)
        render_output = render_template.render(counter=make_counter(2), name="Ada")

        env_generate, rec_generate = build_env(mode)
        generate_template = env_generate.from_string(PLURAL_TEMPLATE)
        generate_output = "".join(
            generate_template.generate(counter=make_counter(2), name="Ada")
        )

        assert generate_output == render_output == "2 Ada items"
        assert (
            rec_generate.calls
            == rec_render.calls
            == [("ngettext", (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, 2))]
        )

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_async_generate_matches_async_render(self, mode, run_async_fn):
        env, rec = build_env(mode, enable_async=True)
        template = env.from_string(PLURAL_TEMPLATE)

        async def render_both():
            rendered = await template.render_async(counter=make_counter(2), name="Ada")
            chunks = [
                chunk
                async for chunk in template.generate_async(
                    counter=make_counter(2), name="Ada"
                )
            ]
            return rendered, "".join(chunks)

        rendered, generated = run_async_fn(render_both)

        assert rendered == generated == "2 Ada items"
        # One translation call per render; both used the same entry shape.
        assert [entry for entry, _ in rec.calls] == ["ngettext", "ngettext"]


# ---------------------------------------------------------------------------
# Installation routes and the standard-library translations object.
# ---------------------------------------------------------------------------


class TestTranslationInstallation:
    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_install_gettext_translations(self, mode):
        fake = ModernFakeTranslations()
        env = Environment(extensions=["jinja2.ext.i18n"])
        env.install_gettext_translations(fake, newstyle=(mode == "newstyle"))
        template = env.from_string(CONTEXT_PLURAL_TEMPLATE)

        output = template.render(counter=make_counter(2), name="red")

        assert output == "2 red apples"
        assert fake.log == [("npgettext", (*CONTEXT_PLURAL_ARGS, 2))]

    def test_install_prefers_ugettext_and_ungettext(self):
        fake = LegacyFakeTranslations()
        env = Environment(extensions=["jinja2.ext.i18n"])
        env.install_gettext_translations(fake)
        template = env.from_string(PLURAL_TEMPLATE)

        output = template.render(counter=make_counter(1), name="Ada")

        assert output == "1 Ada item"
        # The legacy compatibility names are selected when available.
        assert fake.log == [("ungettext", (PLURAL_SINGULAR_MSG, PLURAL_PLURAL_MSG, 1))]

    @pytest.mark.parametrize("mode", ["classic", "newstyle"])
    def test_install_null_translations_uses_stdlib_plural_rules(self, mode):
        env = Environment(extensions=["jinja2.ext.i18n"])
        env.install_null_translations(newstyle=(mode == "newstyle"))
        template = env.from_string(
            "{% trans num=n %}{{ num }} apple"
            "{% pluralize %}{{ num }} apples{% endtrans %}"
        )

        assert template.render(n=1) == "1 apple"
        assert template.render(n=2) == "2 apples"
        assert template.render(n=0) == "0 apples"
