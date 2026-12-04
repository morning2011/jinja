"""Tests for optional template loading diagnostics.

The diagnostics feature is opt-in: when no recorder is passed the loaders
must behave exactly as before, and failures must keep raising the same
:class:`TemplateNotFound` with the same name, message and exception chain.
"""

import threading

import pytest

from jinja2 import diagnose_load
from jinja2 import Environment
from jinja2 import LoadAttempt
from jinja2 import LoadDiagnostics
from jinja2.exceptions import TemplateNotFound
from jinja2.loaders import _diagnostics_var
from jinja2.loaders import ChoiceLoader
from jinja2.loaders import DictLoader
from jinja2.loaders import FileSystemLoader
from jinja2.loaders import PrefixLoader


def make_choice():
    first = DictLoader({"other.html": "FIRST"})
    second = DictLoader({"index.html": "SECOND"})
    return ChoiceLoader([first, second]), first, second


class TestChoiceLoaderDiagnostics:
    def test_hit_records_ordered_attempts_and_source(self):
        loader, first, second = make_choice()
        diagnostics = LoadDiagnostics()

        source, filename, uptodate = loader.get_source(
            None, "index.html", diagnostics=diagnostics
        )

        assert source == "SECOND"
        assert uptodate is not None

        assert diagnostics.template == "index.html"
        assert diagnostics.found is True
        assert diagnostics.loader is second
        assert diagnostics.name == "index.html"
        assert diagnostics.source == "SECOND"
        assert diagnostics.attempts == diagnostics.records

        assert len(diagnostics.attempts) == 2
        first_attempt, second_attempt = diagnostics.attempts

        assert isinstance(first_attempt, LoadAttempt)
        assert first_attempt.index == 0
        assert first_attempt.loader is first
        assert first_attempt.loader_name == "DictLoader"
        assert first_attempt.name == "index.html"
        assert first_attempt.template == "index.html"
        assert first_attempt.found is False
        assert first_attempt.status == "not_found"
        assert first_attempt.success is False
        assert first_attempt.error is not None
        assert isinstance(first_attempt.error, TemplateNotFound)

        assert second_attempt.index == 1
        assert second_attempt.loader is second
        assert second_attempt.found is True
        assert second_attempt.status == "found"
        assert second_attempt.ok is True
        assert second_attempt.hit is True
        assert second_attempt.source == "SECOND"
        assert second_attempt.filename is None

    def test_miss_records_every_attempt_and_preserves_exception(self):
        loader, first, second = make_choice()
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            loader.get_source(None, "missing.html", diagnostics=diagnostics)

        error = exc_info.value
        assert error.name == "missing.html"
        assert str(error) == "missing.html"
        assert error.templates == ["missing.html"]
        # The terminal exception is the fresh one raised by ChoiceLoader,
        # with no chained cause or context (same as the historical path).
        assert error.__cause__ is None
        assert error.__context__ is None

        assert diagnostics.found is False
        assert diagnostics.loader is None
        assert diagnostics.error is error
        assert len(diagnostics.attempts) == 2
        assert [a.loader for a in diagnostics.attempts] == [first, second]
        assert [a.found for a in diagnostics.attempts] == [False, False]
        assert all(a.name == "missing.html" for a in diagnostics.attempts)
        assert all(a.exception is not None for a in diagnostics.attempts)

    def test_trace_keyword_alias(self):
        loader, _, second = make_choice()
        trace = LoadDiagnostics()
        loader.get_source(None, "index.html", trace=trace)
        assert trace.found is True
        assert trace.loader is second
        assert len(trace.attempts) == 2

    def test_context_manager_style(self):
        loader, _, second = make_choice()

        with diagnose_load("index.html") as diagnostics:
            source, _, _ = loader.get_source(None, "index.html")

        assert source == "SECOND"
        assert diagnostics.template == "index.html"
        assert diagnostics.found is True
        assert diagnostics.loader is second
        assert len(diagnostics.attempts) == 2
        # The context variable is reset after the block.
        assert _diagnostics_var.get() is None

    def test_context_manager_captures_failure(self):
        loader, _, _ = make_choice()

        with diagnose_load("missing.html") as diagnostics:
            with pytest.raises(TemplateNotFound):
                loader.get_source(None, "missing.html")

        assert diagnostics.found is False
        assert len(diagnostics.attempts) == 2
        assert diagnostics.error is not None

    def test_disabled_returns_original_results_and_exception(self):
        loader, _, second = make_choice()

        source, _, _ = loader.get_source(None, "index.html")
        assert source == "SECOND"

        with pytest.raises(TemplateNotFound) as exc_info:
            loader.get_source(None, "missing.html")
        assert str(exc_info.value) == "missing.html"

        # No recorder leaks from the context variable.
        assert _diagnostics_var.get() is None

    def test_summary_is_ordered(self):
        loader, _, _ = make_choice()
        diagnostics = LoadDiagnostics()
        with pytest.raises(TemplateNotFound):
            loader.get_source(None, "missing.html", diagnostics=diagnostics)

        summary = diagnostics.summary()
        lines = summary.splitlines()
        assert lines[0] == (
            "Template load diagnostics for 'missing.html': 2 attempt(s), no source"
        )
        assert lines[1].strip().startswith("#0 DictLoader('missing.html')")
        assert lines[2].strip().startswith("#1 DictLoader('missing.html')")
        assert summary.count("-> not found") == 2

    def test_diagnostics_does_not_swallow_other_errors(self):
        class BadLoader(DictLoader):
            def get_source(self, environment, template):
                raise ValueError("boom")

        loader = ChoiceLoader([BadLoader({}), DictLoader({"x": "ok"})])
        diagnostics = LoadDiagnostics()
        with pytest.raises(ValueError, match="boom"):
            loader.get_source(None, "x", diagnostics=diagnostics)
        # Only TemplateNotFound misses are recorded as attempts outcomes;
        # the unexpected error propagates and the loop stops.
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].found is False


class TestChoiceLoaderLoadPath:
    def test_env_get_template_with_diagnostics(self):
        loader, first, second = make_choice()
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.get_template("index.html", diagnostics=diagnostics)

        assert template.render() == "SECOND"
        assert diagnostics.found is True
        assert diagnostics.loader is second
        assert diagnostics.loaded_template is template
        assert len(diagnostics.attempts) == 2
        assert diagnostics.attempts[1].found is True
        assert diagnostics.attempts[1].filename == template.filename

    def test_env_get_template_first_hit_has_one_attempt(self):
        loader, first, _ = make_choice()
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.get_template("other.html", diagnostics=diagnostics)

        assert template.render() == "FIRST"
        assert diagnostics.loader is first
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].loader is first

    def test_env_miss_preserves_exception(self):
        loader, _, _ = make_choice()
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            env.get_template("missing.html", diagnostics=diagnostics)

        assert exc_info.value.name == "missing.html"
        assert diagnostics.found is False
        assert len(diagnostics.attempts) == 2
        assert diagnostics.error is exc_info.value

    def test_env_trace_keyword(self):
        loader, _, _ = make_choice()
        env = Environment(loader=loader)
        trace = LoadDiagnostics()
        env.get_template("index.html", trace=trace)
        assert trace.found is True
        assert len(trace.attempts) == 2

    def test_context_manager_around_env(self):
        loader, _, second = make_choice()
        env = Environment(loader=loader)

        with diagnose_load("index.html") as diagnostics:
            template = env.get_template("index.html")

        assert template.render() == "SECOND"
        assert diagnostics.loader is second
        assert len(diagnostics.attempts) == 2

    def test_cache_hit_marks_cached(self):
        loader, _, _ = make_choice()
        env = Environment(loader=loader)
        env.get_template("index.html")  # populate cache

        diagnostics = LoadDiagnostics()
        template = env.get_template("index.html", diagnostics=diagnostics)

        assert template.render() == "SECOND"
        assert diagnostics.cached is True
        assert diagnostics.found is True
        assert diagnostics.attempts == []
        assert diagnostics.loaded_template is template

    def test_context_manager_cache_hit(self):
        loader, _, _ = make_choice()
        env = Environment(loader=loader)
        env.get_template("index.html")  # populate cache

        with diagnose_load("index.html") as diagnostics:
            template = env.get_template("index.html")

        assert template.render() == "SECOND"
        assert diagnostics.cached is True
        assert diagnostics.found is True
        assert diagnostics.attempts == []

    def test_get_template_with_diagnostics_convenience(self):
        loader, _, second = make_choice()
        env = Environment(loader=loader)
        diagnostics = env.get_template_with_diagnostics("index.html")
        assert diagnostics.found is True
        assert diagnostics.loader is second
        assert diagnostics.loaded_template.render() == "SECOND"


class TestPrefixLoaderDiagnostics:
    def test_rewritten_name_is_recorded(self):
        child = DictLoader({"test.html": "PREFIXED"})
        loader = PrefixLoader({"app": child})
        diagnostics = LoadDiagnostics()

        source, filename, _ = loader.get_source(
            None, "app/test.html", diagnostics=diagnostics
        )

        assert source == "PREFIXED"
        assert diagnostics.template == "app/test.html"
        assert diagnostics.found is True
        assert diagnostics.loader is child
        # The final source name uses the rewritten local name.
        assert diagnostics.name == "test.html"
        assert diagnostics.source == "PREFIXED"

        assert len(diagnostics.attempts) == 1
        attempt = diagnostics.attempts[0]
        assert attempt.loader is child
        assert attempt.name == "test.html"
        assert attempt.requested_name == "app/test.html"
        assert attempt.original_name == "app/test.html"
        assert attempt.depth == 0
        assert attempt.found is True

    def test_child_miss_keeps_prefixed_exception_semantics(self):
        child = DictLoader({"test.html": "PREFIXED"})
        loader = PrefixLoader({"app": child})
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            loader.get_source(None, "app/missing.html", diagnostics=diagnostics)

        error = exc_info.value
        # The raised exception keeps the full logical (prefixed) name...
        assert error.name == "app/missing.html"
        assert str(error) == "app/missing.html"
        # ...and chains the child's original TemplateNotFound with the
        # rewritten local name, exactly like the non-diagnostic path.
        cause = error.__cause__
        assert isinstance(cause, TemplateNotFound)
        assert cause.name == "missing.html"

        assert diagnostics.found is False
        assert diagnostics.error is error
        assert len(diagnostics.attempts) == 1
        attempt = diagnostics.attempts[0]
        assert attempt.name == "missing.html"
        assert attempt.requested_name == "app/missing.html"
        assert attempt.found is False
        assert attempt.error is cause

    def test_unknown_prefix_records_routing_failure(self):
        loader = PrefixLoader({"app": DictLoader({"test.html": "X"})})
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            loader.get_source(None, "other/test.html", diagnostics=diagnostics)

        assert exc_info.value.name == "other/test.html"
        assert diagnostics.found is False
        assert len(diagnostics.attempts) == 1
        attempt = diagnostics.attempts[0]
        assert attempt.loader is loader
        assert attempt.name == "other/test.html"
        assert attempt.found is False

    def test_prefix_load_path(self):
        child = DictLoader({"test.html": "PREFIXED"})
        loader = PrefixLoader({"app": child})
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.get_template("app/test.html", diagnostics=diagnostics)

        assert template.render() == "PREFIXED"
        assert diagnostics.loader is child
        assert diagnostics.name == "test.html"
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].name == "test.html"

    def test_prefix_load_miss_exception(self):
        child = DictLoader({})
        loader = PrefixLoader({"app": child})
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            env.get_template("app/nope.html", diagnostics=diagnostics)

        assert exc_info.value.name == "app/nope.html"
        assert isinstance(exc_info.value.__cause__, TemplateNotFound)
        assert exc_info.value.__cause__.name == "nope.html"
        assert diagnostics.error is exc_info.value

    def test_delimiter_can_be_changed(self):
        child = DictLoader({"test.html": "DASH"})
        loader = PrefixLoader({"app": child}, delimiter="-")
        diagnostics = LoadDiagnostics()

        source, _, _ = loader.get_source(None, "app-test.html", diagnostics=diagnostics)
        assert source == "DASH"
        assert diagnostics.attempts[0].name == "test.html"
        assert diagnostics.attempts[0].requested_name == "app-test.html"


class TestNestedCompositeDiagnostics:
    def test_choice_around_prefix_records_full_chain(self):
        leaf = DictLoader({"x.html": "LEAF"})
        prefix = PrefixLoader({"p": leaf})
        fallback = DictLoader({"x.html": "FALLBACK"})
        choice = ChoiceLoader([prefix, fallback])
        diagnostics = LoadDiagnostics()

        source, _, _ = choice.get_source(None, "p/x.html", diagnostics=diagnostics)

        assert source == "LEAF"
        assert [
            (a.index, type(a.loader).__name__, a.name, a.depth)
            for a in diagnostics.attempts
        ] == [
            (0, "PrefixLoader", "p/x.html", 0),
            (1, "DictLoader", "x.html", 1),
        ]
        # The concrete leaf is the reported final source.
        assert diagnostics.loader is leaf
        assert diagnostics.name == "x.html"
        assert diagnostics.source == "LEAF"

    def test_choice_around_prefix_then_fallback_on_miss(self):
        prefix = PrefixLoader({"p": DictLoader({})})
        # Choice passes the full (unrewritten) name to its other children.
        fallback = DictLoader({"p/x.html": "FALLBACK"})
        choice = ChoiceLoader([prefix, fallback])
        diagnostics = LoadDiagnostics()

        source, _, _ = choice.get_source(None, "p/x.html", diagnostics=diagnostics)
        assert source == "FALLBACK"

        # Prefix's child misses (recorded inside the prefix attempt),
        # then the outer Choice tries the fallback which hits under the
        # original full name.
        assert [a.loader for a in diagnostics.attempts] == [
            prefix,
            prefix.mapping["p"],
            fallback,
        ]
        assert [a.found for a in diagnostics.attempts] == [False, False, True]
        assert diagnostics.attempts[-1].name == "p/x.html"


class TestLeafLoaderDiagnostics:
    def test_direct_loader_wrapper_method(self):
        loader = DictLoader({"x.html": "DIRECT"})
        diagnostics = loader.get_source_with_diagnostics(None, "x.html")
        assert isinstance(diagnostics, LoadDiagnostics)
        assert diagnostics.found is True
        assert diagnostics.source == "DIRECT"
        assert diagnostics.loader is loader
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].loader is loader

    def test_direct_loader_wrapper_failure_raises(self):
        loader = DictLoader({})
        with pytest.raises(TemplateNotFound):
            loader.get_source_with_diagnostics(None, "missing.html")

    def test_env_with_plain_leaf_records_root_attempt(self):
        loader = DictLoader({"x.html": "LEAF"})
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.get_template("x.html", diagnostics=diagnostics)
        assert template.render() == "LEAF"
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].loader is loader
        assert diagnostics.attempts[0].source == "LEAF"

    def test_filesystem_error_message_still_includes_search_paths(self, tmp_path):
        templates = tmp_path / "templates"
        templates.mkdir()
        (templates / "ok.html").write_text("OK", encoding="utf-8")
        loader = FileSystemLoader([str(templates), str(tmp_path / "other")])
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        with pytest.raises(TemplateNotFound) as exc_info:
            env.get_template("missing.html", diagnostics=diagnostics)

        message = str(exc_info.value)
        assert "'missing.html' not found in search paths:" in message
        assert str(templates) in message
        assert str(tmp_path / "other") in message
        assert diagnostics.found is False
        assert len(diagnostics.attempts) == 1
        assert diagnostics.attempts[0].loader is loader


class TestDiagnosticsIsolation:
    def test_context_var_does_not_leak_between_threads(self):
        loader = ChoiceLoader([DictLoader({"a.html": "A"})])
        results = {}

        def worker(use_context):
            if use_context:
                with diagnose_load("a.html") as diag:
                    loader.get_source(None, "a.html")
                results["context"] = len(diag.attempts)
            else:
                loader.get_source(None, "a.html")
                results["plain"] = _diagnostics_var.get()

        t1 = threading.Thread(target=worker, args=(True,))
        t2 = threading.Thread(target=worker, args=(False,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert results["context"] == 1
        assert results["plain"] is None

    def test_recorder_can_be_reused_not_accumulated(self):
        loader = ChoiceLoader([DictLoader({"a.html": "A", "b.html": "B"})])
        diagnostics = LoadDiagnostics()
        loader.get_source(None, "a.html", diagnostics=diagnostics)
        assert len(diagnostics.attempts) == 1
        # A new operation should use a fresh recorder; reusing the same
        # recorder appends, which is the caller's choice.
        loader.get_source(None, "b.html", diagnostics=diagnostics)
        assert [a.name for a in diagnostics.attempts] == ["a.html", "b.html"]

    def test_public_aliases_exist(self):
        from jinja2 import LoaderDiagnostics
        from jinja2 import LoadTrace
        from jinja2.loaders import AttemptRecord
        from jinja2.loaders import Diagnostics as LoaderDiagnosticsModule
        from jinja2.loaders import load_diagnostics
        from jinja2.loaders import LoadAttemptRecord
        from jinja2.loaders import LoaderAttempt
        from jinja2.loaders import LoaderTrace

        assert LoaderDiagnostics is LoadDiagnostics
        assert LoaderDiagnosticsModule is LoadDiagnostics
        assert LoadTrace is LoadDiagnostics
        assert LoaderTrace is LoadDiagnostics
        assert LoadAttemptRecord is LoadAttempt
        assert AttemptRecord is LoadAttempt
        assert LoaderAttempt is LoadAttempt
        assert callable(load_diagnostics)


class TestSelectTemplateDiagnostics:
    def test_select_records_across_names(self):
        loader = ChoiceLoader([DictLoader({"b.html": "B"})])
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.select_template(["a.html", "b.html"], diagnostics=diagnostics)
        assert template.render() == "B"
        # a.html: Choice tries its only DictLoader (miss); b.html hits.
        names = [(a.name, a.found) for a in diagnostics.attempts]
        assert ("a.html", False) in names
        assert ("b.html", True) in names

    def test_select_all_missing_raises_templates_not_found(self):
        from jinja2.exceptions import TemplatesNotFound

        env = Environment(loader=DictLoader({}))
        diagnostics = LoadDiagnostics()
        with pytest.raises(TemplatesNotFound):
            env.select_template(["a.html", "b.html"], diagnostics=diagnostics)
        assert diagnostics.found is False
        assert isinstance(diagnostics.error, TemplatesNotFound)


class TestDiagnosticWrapperMethods:
    def test_load_with_diagnostics_leaf(self):
        loader = DictLoader({"x.html": "LEAF"})
        env = Environment(loader=loader)

        diagnostics = loader.load_with_diagnostics(env, "x.html", {})

        assert diagnostics.found is True
        assert diagnostics.loader is loader
        assert len(diagnostics.attempts) == 1
        assert diagnostics.loaded_template.render() == "LEAF"
        # The alias refers to the same implementation.
        assert type(loader).get_load_diagnostics is type(loader).load_with_diagnostics

    def test_load_with_diagnostics_choice(self):
        second = DictLoader({"x.html": "SECOND"})
        loader = ChoiceLoader([DictLoader({"other": "FIRST"}), second])
        env = Environment(loader=loader)

        diagnostics = loader.load_with_diagnostics(env, "x.html", {})

        assert diagnostics.found is True
        assert diagnostics.loader is second
        assert len(diagnostics.attempts) == 2
        assert diagnostics.loaded_template.render() == "SECOND"

    def test_load_with_diagnostics_failure_propagates(self):
        loader = DictLoader({})
        env = Environment(loader=loader)
        with pytest.raises(TemplateNotFound):
            loader.load_with_diagnostics(env, "missing.html", {})

    def test_get_source_with_diagnostics_choice(self):
        first = DictLoader({"other.html": "FIRST"})
        second = DictLoader({"index.html": "SECOND"})
        loader = ChoiceLoader([first, second])

        diagnostics = loader.get_source_with_diagnostics(None, "index.html")

        assert diagnostics.found is True
        assert diagnostics.source == "SECOND"
        assert diagnostics.loader is second
        assert [a.loader for a in diagnostics.attempts] == [first, second]
        assert type(loader).diagnose is type(loader).get_source_with_diagnostics

    def test_get_or_select_template_forwards_diagnostics(self):
        loader = ChoiceLoader([DictLoader({"x.html": "X"})])
        env = Environment(loader=loader)
        diagnostics = LoadDiagnostics()

        template = env.get_or_select_template("x.html", diagnostics=diagnostics)
        assert template.render() == "X"
        assert diagnostics.found is True
        assert len(diagnostics.attempts) == 1

        diagnostics2 = LoadDiagnostics()
        template2 = env.get_or_select_template(
            ["missing.html", "x.html"], diagnostics=diagnostics2
        )
        assert template2.render() == "X"
        assert diagnostics2.found is True
        assert any(a.name == "missing.html" for a in diagnostics2.attempts)
