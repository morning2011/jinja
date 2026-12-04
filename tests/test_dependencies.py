"""Tests for the batch template dependency report API.

These tests pin down the contract of :mod:`jinja2.dependencies`:

* the structured single-template analysis classifies every reference with
  its kind and certainty;
* the legacy :func:`jinja2.meta.find_referenced_templates` semantics are
  preserved as a view over the structured collector;
* batch reports separate deterministic edges, dynamic references and
  cycles, and surface shared and missing dependencies without disguising
  any of them as certain edges.
"""

from __future__ import annotations

import json
import posixpath

import pytest

import jinja2
from jinja2 import Environment
from jinja2 import meta
from jinja2.dependencies import analyze_template
from jinja2.dependencies import build_dependency_report
from jinja2.dependencies import collect_template_references
from jinja2.dependencies import DependencyReport
from jinja2.dependencies import DETERMINISTIC
from jinja2.dependencies import DYNAMIC
from jinja2.dependencies import enumerate_cycles
from jinja2.dependencies import TemplateReference
from jinja2.exceptions import TemplateNotFound
from jinja2.exceptions import TemplateSyntaxError
from jinja2.loaders import DictLoader
from jinja2.loaders import FileSystemLoader

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class GraphFixture:
    """A small graph covering deterministic, dynamic, shared and cyclic."""

    templates = {
        "base.html": "{% block content %}{% endblock %}",
        "index.html": (
            '{% extends "base.html" %}'
            '{% include "partial.html" %}'
            '{% from "macros.html" import render %}'
            '{% import "helpers.html" as helpers %}'
        ),
        "partial.html": "partial",
        "macros.html": "{% macro render() %}macro{% endmacro %}",
        "helpers.html": "helpers",
        "dynamic.html": "{% include name %}{% extends layout %}",
        "candidates.html": '{% include ["one.html", dynamic_name, "two.html"] %}',
        "shared_a.html": '{% include "common.html" %}',
        "shared_b.html": '{% include "common.html" %}',
        "common.html": "common",
        "cycle_a.html": '{% include "cycle_b.html" %}',
        "cycle_b.html": '{% include "cycle_a.html" %}',
        "cycle_one.html": '{% include "cycle_two.html" %}',
        "cycle_two.html": '{% include "cycle_three.html" %}',
        "cycle_three.html": '{% include "cycle_one.html" %}',
        "self_loop.html": '{% include "self_loop.html" %}',
        "missing_user.html": '{% include "ghost.html" %}',
    }

    @classmethod
    def env(cls, **kwargs):
        return Environment(loader=DictLoader(dict(cls.templates)), **kwargs)


def edge_index(report: DependencyReport) -> dict[tuple[str, str], object]:
    return {(edge.source, edge.resolved_target): edge for edge in report.edges}


# ---------------------------------------------------------------------------
# Legacy single-template interface semantics
# ---------------------------------------------------------------------------


class TestLegacyInterfacePreserved:
    @pytest.mark.parametrize(
        "source,expected",
        [
            ('{% extends "layout.html" %}{% include helper %}', ["layout.html", None]),
            (
                '{% extends "layout.html" %}'
                '{% from "test.html" import a, b as c %}'
                '{% import "meh.html" as meh %}'
                '{% include "muh.html" %}',
                ["layout.html", "test.html", "meh.html", "muh.html"],
            ),
            ('{% include ["foo.html", "bar.html"] %}', ["foo.html", "bar.html"]),
            ('{% include ("foo.html", "bar.html") %}', ["foo.html", "bar.html"]),
            (
                '{% include ["foo.html", "bar.html", foo] %}',
                ["foo.html", "bar.html", None],
            ),
            (
                '{% include ("foo.html", "bar.html", foo) %}',
                ["foo.html", "bar.html", None],
            ),
        ],
    )
    def test_find_referenced_templates_unchanged(self, source, expected):
        env = Environment()
        ast = env.parse(source)
        assert list(meta.find_referenced_templates(ast)) == expected

    @pytest.mark.parametrize(
        "source",
        [
            '{% extends "a.html" %}{% include b %}',
            '{% include ["x.html", y, "z.html"] %}'
            '{% from "m.html" import n %}{% import "i.html" as i %}',
            "{% include name|default('fallback.html') %}",
            '{% extends "p/" ~ page %}',
            "{% include ('a.html' if cond else 'b.html') %}",
            "{% include 42 %}",
        ],
    )
    def test_structured_collector_matches_legacy_yields(self, source):
        env = Environment()
        legacy = list(meta.find_referenced_templates(env.parse(source)))
        structured = [
            ref.target for ref in collect_template_references(env.parse(source))
        ]
        assert structured == legacy

    def test_legacy_iterator_is_still_a_generator(self):
        ast = Environment().parse('{% include "a.html" %}')
        iterator = meta.find_referenced_templates(ast)
        assert iter(iterator) is iterator
        assert next(iterator) == "a.html"


# ---------------------------------------------------------------------------
# Structured single-template analysis
# ---------------------------------------------------------------------------


class TestStructuredReferences:
    def test_kinds_and_locations(self):
        env = GraphFixture.env()
        source = (
            '{% extends "base.html" %}\n'
            '{% include "partial.html" %}\n'
            '{% import "helpers.html" as h %}\n'
            '{% from "macros.html" import render %}\n'
        )
        ast = env.parse(source)
        refs = collect_template_references(ast, source_name="index.html", source=source)

        assert [(ref.kind, ref.target, ref.lineno) for ref in refs] == [
            ("extends", "base.html", 1),
            ("include", "partial.html", 2),
            ("import", "helpers.html", 3),
            ("from_import", "macros.html", 4),
        ]
        assert all(ref.source == "index.html" for ref in refs)
        assert all(ref.dynamic is False for ref in refs)
        assert all(ref.certainty == DETERMINISTIC for ref in refs)
        assert all(ref.is_deterministic for ref in refs)
        assert refs[0].source_line == '{% extends "base.html" %}'
        assert refs[1].source_line == '{% include "partial.html" %}'

    def test_dynamic_name_record(self):
        env = GraphFixture.env()
        ast = env.parse("{% include template_name %}")
        refs = collect_template_references(ast, source="{% include template_name %}")
        assert len(refs) == 1
        ref = refs[0]
        assert isinstance(ref, TemplateReference)
        assert ref.kind == "include"
        assert ref.target is None
        assert ref.name is None
        assert ref.dynamic is True
        assert ref.is_dynamic is True
        assert ref.is_deterministic is False
        assert ref.certainty == DYNAMIC
        assert ref.expression == "template_name"
        assert ref.source_line == "{% include template_name %}"

    def test_dynamic_expressions_are_rendered(self):
        env = Environment()
        cases = {
            "{% include page %}": "page",
            "{% include page|default('x.html') %}": "page|default('x.html')",
            '{% include "p/" ~ name %}': "~",
            "{% include get_name() %}": "get_name()",
            "{% include obj.template %}": "obj.template",
            "{% include ('a.html' if cond else 'b.html') %}": "if",
        }
        for source, expected_fragment in cases.items():
            refs = collect_template_references(env.parse(source))
            assert len(refs) == 1
            assert refs[0].dynamic is True
            assert expected_fragment in (refs[0].expression or "")
        concat_ref = collect_template_references(
            env.parse('{% include "p/" ~ name %}')
        )[0]
        assert concat_ref.expression == "('p/' ~ name)"

    def test_candidate_list_expansion(self):
        env = GraphFixture.env()
        ast = env.parse('{% include ["one.html", dynamic_name, "two.html"] %}')
        refs = collect_template_references(ast)
        assert [(r.target, r.dynamic, r.position, r.candidate_count) for r in refs] == [
            ("one.html", False, 0, 3),
            (None, True, 1, 3),
            ("two.html", False, 2, 3),
        ]
        assert refs[1].expression == "dynamic_name"

    def test_non_string_constant_candidate_item_ignored(self):
        env = Environment()
        # Mirrors the legacy behaviour: non-string const items in a candidate
        # list produce no record at all.
        ast = env.parse('{% include ["a.html", 123, "b.html"] %}')
        refs = collect_template_references(ast)
        assert [r.target for r in refs] == ["a.html", "b.html"]

    def test_analyze_template_by_name(self):
        env = GraphFixture.env()
        analysis = analyze_template(env, "index.html")
        assert analysis.name == "index.html"
        assert analysis.error is None
        targets = analysis.targets
        assert targets == [
            "base.html",
            "partial.html",
            "macros.html",
            "helpers.html",
        ]
        assert [r.kind for r in analysis.deterministic_references] == [
            "extends",
            "include",
            "from_import",
            "import",
        ]
        assert analysis.dynamic_references == []
        first = analysis.references[0]
        assert first.resolved == "base.html"
        assert first.exists is True

    def test_analyze_missing_template_captures_error(self):
        env = GraphFixture.env()
        analysis = analyze_template(env, "does-not-exist.html")
        assert analysis.name == "does-not-exist.html"
        assert analysis.references == []
        assert analysis.error is not None
        assert analysis.error.error_type == "TemplateNotFound"

    def test_analyze_syntax_error_captured(self):
        env = Environment(loader=DictLoader({"broken.html": "{% include "}))
        analysis = analyze_template(env, "broken.html")
        assert analysis.error is not None
        assert analysis.error.error_type == "TemplateSyntaxError"
        assert analysis.error.lineno == 1


# ---------------------------------------------------------------------------
# Batch report: deterministic / dynamic / cycles / shared / missing
# ---------------------------------------------------------------------------


class TestBatchDependencyReport:
    def test_default_batch_covers_all_loader_templates(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        assert isinstance(report, DependencyReport)
        assert report.templates == sorted(GraphFixture.templates)
        assert report.roots == sorted(GraphFixture.templates)
        # Every batch template has an analysis.
        assert set(report.analyses) >= set(GraphFixture.templates)

    def test_deterministic_edges_and_kinds(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        index = edge_index(report)

        expected = {
            ("index.html", "base.html"): "extends",
            ("index.html", "partial.html"): "include",
            ("index.html", "macros.html"): "from_import",
            ("index.html", "helpers.html"): "import",
            ("shared_a.html", "common.html"): "include",
            ("shared_b.html", "common.html"): "include",
            ("missing_user.html", "ghost.html"): "include",
        }
        for pair, kind in expected.items():
            edge = index[pair]
            assert edge.kind == kind
            assert edge.kinds == (kind,)
            assert edge.target == pair[1]
            assert edge.resolved_target == pair[1]
            # Edge behaves like a (source, target) pair.
            assert tuple(edge) == pair
            assert edge[0] == pair[0] and edge[1] == pair[1]
            assert len(edge) == 2

    def test_duplicate_statements_merge_into_one_audit_edge(self):
        env = Environment(
            loader=DictLoader(
                {
                    "a.html": (
                        '{% include "b.html" %}{% include "b.html" %}'
                        '{% import "b.html" as m %}'
                    ),
                    "b.html": "b",
                }
            )
        )
        report = build_dependency_report(env)
        edges = [e for e in report.edges if e.source == "a.html"]
        assert len(edges) == 1
        edge = edges[0]
        assert edge.resolved_target == "b.html"
        # All three observations are retained for review; kinds collapse.
        assert len(edge.references) == 3
        assert set(edge.kinds) == {"include", "import"}

    def test_graph_preserves_source_order(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        assert report.graph["index.html"] == [
            "base.html",
            "partial.html",
            "macros.html",
            "helpers.html",
        ]
        assert report.sorted_graph["index.html"] == [
            "base.html",
            "helpers.html",
            "macros.html",
            "partial.html",
        ]
        # Every batch template appears as a graph key.
        assert set(report.graph) == set(report.templates)

    def test_dynamic_names_are_not_edges(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)

        dynamic_sources = {ref.source for ref in report.dynamic_references}
        assert {"dynamic.html", "candidates.html"} <= dynamic_sources

        dynamic_records = report.dynamic_references
        assert len(dynamic_records) == 3
        for ref in dynamic_records:
            assert ref.dynamic is True
            assert ref.target is None
            assert ref.certainty == DYNAMIC

        # No deterministic edge may point at a dynamic expression, and the
        # dynamic-only template has an empty adjacency list.
        assert report.graph["dynamic.html"] == []
        assert report.graph["candidates.html"] == ["one.html", "two.html"]
        edge_targets = {e.resolved_target for e in report.edges}
        assert "name" not in edge_targets
        assert "layout" not in edge_targets
        # The dynamic candidate item produced no edge.
        assert ("candidates.html", "dynamic_name") not in edge_index(report)

        # The deterministic-only view contains exactly the merged edges.
        assert report.deterministic_edges == report.edges
        assert report.certain_edges == report.edges

    def test_cycles_are_reported_and_flagged(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)

        assert ["cycle_a.html", "cycle_b.html"] in report.cycles
        assert ["cycle_one.html", "cycle_two.html", "cycle_three.html"] in report.cycles
        assert ["self_loop.html"] in report.cycles

        assert report.is_cyclic("cycle_a.html")
        assert report.is_cyclic("cycle_three.html")
        assert report.is_cyclic("self_loop.html")
        assert not report.is_cyclic("index.html")

        cyclic_pairs = {edge.pair for edge in report.cyclic_edges}
        assert {
            ("cycle_a.html", "cycle_b.html"),
            ("cycle_b.html", "cycle_a.html"),
            ("cycle_one.html", "cycle_two.html"),
            ("cycle_two.html", "cycle_three.html"),
            ("cycle_three.html", "cycle_one.html"),
            ("self_loop.html", "self_loop.html"),
        } <= cyclic_pairs

        index = edge_index(report)
        assert index[("cycle_a.html", "cycle_b.html")].in_cycle is True
        assert index[("index.html", "base.html")].in_cycle is False

        # Cycle details carry closed walks.
        pair_cycle = next(
            c
            for c in report.cycle_details
            if c.nodes == ("cycle_a.html", "cycle_b.html")
        )
        assert pair_cycle.path == (
            "cycle_a.html",
            "cycle_b.html",
            "cycle_a.html",
        )
        assert pair_cycle.edges == (
            ("cycle_a.html", "cycle_b.html"),
            ("cycle_b.html", "cycle_a.html"),
        )

    def test_acyclic_graph_has_no_cycles(self):
        env = Environment(
            loader=DictLoader(
                {
                    "root.html": '{% extends "base.html" %}{% include "p.html" %}',
                    "base.html": "base",
                    "p.html": "p",
                }
            )
        )
        report = build_dependency_report(env)
        assert report.cycles == []
        assert report.cycle_details == []
        assert report.cyclic_edges == []
        assert report.cyclic_templates == frozenset()

    def test_shared_dependencies_are_surfaced(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)

        assert report.shared_dependencies["common.html"] == [
            "shared_a.html",
            "shared_b.html",
        ]
        shared = {item.target: item for item in report.shared}
        assert set(shared) == {"common.html"}
        assert shared["common.html"].dependents == ("shared_a.html", "shared_b.html")
        assert shared["common.html"].occurrences == 2

        index = edge_index(report)
        assert index[("shared_a.html", "common.html")].shared is True
        assert index[("shared_b.html", "common.html")].shared is True
        assert index[("index.html", "base.html")].shared is False
        assert report.shared_dependency_names == ["common.html"]

    def test_missing_targets_are_reported_not_errors(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)

        assert report.missing == ["ghost.html", "one.html", "two.html"]
        # Missing transitive targets are missing dependencies, not batch
        # analysis failures.
        assert report.errors == []
        index = edge_index(report)
        assert index[("missing_user.html", "ghost.html")].exists is False
        assert index[("candidates.html", "one.html")].exists is False
        # Existing targets are verified present.
        assert index[("index.html", "base.html")].exists is True

    def test_syntax_error_in_batch_is_collected(self):
        env = Environment(
            loader=DictLoader(
                {
                    "ok.html": "ok",
                    "bad.html": "{% include ",
                }
            )
        )
        report = build_dependency_report(env)
        assert report.templates == ["bad.html", "ok.html"]
        assert len(report.errors) == 1
        error = report.errors[0]
        assert error.template == "bad.html"
        assert error.error_type == "TemplateSyntaxError"
        assert error.lineno == 1
        # The healthy template is still analyzed.
        assert report.analyses["ok.html"].error is None

    def test_strict_mode_raises_on_syntax_error(self):
        env = Environment(loader=DictLoader({"bad.html": "{% include "}))
        with pytest.raises(TemplateSyntaxError):
            build_dependency_report(env, ignore_errors=False)

    def test_strict_mode_raises_on_missing_batch_template(self):
        env = GraphFixture.env()
        with pytest.raises(TemplateNotFound):
            build_dependency_report(env, ["absent.html"], ignore_errors=False)

    def test_missing_explicit_batch_template_recorded_leniently(self):
        env = GraphFixture.env()
        report = build_dependency_report(env, ["absent.html"])
        assert report.templates == ["absent.html"]
        assert len(report.errors) == 1
        assert report.errors[0].error_type == "TemplateNotFound"

    def test_transitive_closure_for_explicit_roots(self):
        env = Environment(
            loader=DictLoader(
                {
                    "root.html": '{% include "mid.html" %}',
                    "mid.html": '{% include "leaf.html" %}',
                    "leaf.html": "leaf",
                    "unrelated.html": "x",
                }
            )
        )
        report = build_dependency_report(env, ["root.html"])
        assert report.templates == ["root.html"]
        assert report.transitive_templates == ["leaf.html", "mid.html"]
        assert report.analyzed_templates == [
            "leaf.html",
            "mid.html",
            "root.html",
        ]
        pairs = set(report.edge_pairs)
        assert {
            ("root.html", "mid.html"),
            ("mid.html", "leaf.html"),
        } <= pairs
        assert ("root.html", "unrelated.html") not in pairs

    def test_follow_transitive_false_limits_to_batch(self):
        env = Environment(
            loader=DictLoader(
                {
                    "root.html": '{% include "mid.html" %}',
                    "mid.html": '{% include "leaf.html" %}',
                    "leaf.html": "leaf",
                }
            )
        )
        report = build_dependency_report(env, ["root.html"], follow_transitive=False)
        assert report.templates == ["root.html"]
        assert report.transitive_templates == []
        assert report.edge_pairs == [("root.html", "mid.html")]
        assert report.external_dependencies == ["mid.html"]
        assert [e.pair for e in report.external_edges] == [("root.html", "mid.html")]
        assert report.internal_edges == []

    def test_extensions_filter(self):
        env = Environment(
            loader=DictLoader(
                {"a.html": "a", "b.txt": "b", "c.html": "c", "d.jinja": "d"}
            )
        )
        report = build_dependency_report(env, extensions=["html"])
        assert report.templates == ["a.html", "c.html"]

    def test_filter_func(self):
        env = Environment(
            loader=DictLoader({"a.html": "a", "b.txt": "b", "c.html": "c"})
        )
        report = build_dependency_report(
            env, filter_func=lambda name: name.endswith(".txt")
        )
        assert report.templates == ["b.txt"]

    def test_extensions_and_filter_func_mutually_exclusive(self):
        env = Environment(loader=DictLoader({"a.html": "a"}))
        with pytest.raises(TypeError):
            build_dependency_report(env, extensions=["html"], filter_func=bool)

    def test_environment_without_loader_raises(self):
        with pytest.raises(TypeError, match="loader"):
            build_dependency_report(Environment())


# ---------------------------------------------------------------------------
# Cycle enumerator unit tests
# ---------------------------------------------------------------------------


class TestCycleEnumerator:
    def test_finds_two_three_and_self_cycles(self):
        cycles = enumerate_cycles(
            {
                "a": ["b"],
                "b": ["a"],
                "c": ["d"],
                "d": ["e"],
                "e": ["c"],
                "loop": ["loop"],
                "leaf": [],
            },
            ["a", "b", "c", "d", "e", "loop", "leaf"],
        )
        assert ["a", "b"] in cycles
        assert ["c", "d", "e"] in cycles
        assert ["loop"] in cycles
        assert len(cycles) == 3

    def test_diamond_is_acyclic(self):
        cycles = enumerate_cycles(
            {
                "root": ["left", "right"],
                "left": ["leaf"],
                "right": ["leaf"],
                "leaf": [],
            },
            ["root", "left", "right", "leaf"],
        )
        assert cycles == []


# ---------------------------------------------------------------------------
# Rendering / review artifacts
# ---------------------------------------------------------------------------


class TestReportRendering:
    def test_to_dict_is_json_safe_and_complete(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        data = report.to_dict()
        # Must serialize without raising (all values are plain data).
        encoded = json.dumps(data, ensure_ascii=False)
        assert isinstance(encoded, str)
        reparsed = json.loads(report.to_json())
        assert reparsed["templates"] == report.templates
        assert reparsed["cycles"] == report.cycles
        assert reparsed["dynamic_references"] == [
            ref.to_dict() for ref in report.dynamic_references
        ]
        assert set(reparsed["shared_dependencies"]) == {"common.html"}
        assert reparsed["missing"] == report.missing
        assert len(reparsed["edges"]) == len(report.edges)
        # Edge dicts carry the classification flags.
        cycle_edge = next(e for e in reparsed["edges"] if e["source"] == "cycle_a.html")
        assert cycle_edge["in_cycle"] is True
        assert cycle_edge["kind"] == "include"

    def test_to_dot_distinguishes_categories(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        dot = report.to_dot()

        assert dot.startswith("digraph JinjaDependencyReport {")
        # Deterministic edges are present as solid edges.
        assert '"index.html" -> "base.html" [label = "extends"]' in dot
        # Cycle edges are highlighted red and cyclic nodes filled.
        assert (
            '"cycle_a.html" -> "cycle_b.html" [label = "include", '
            'color = "#c0392b", penwidth = 2]' in dot
        )
        assert (
            '"cycle_a.html" [label = "cycle_a.html", '
            'fillcolor = "#ffd9d9", penwidth = 2]' in dot
        )
        # Dynamic references go to a dedicated note node with dashed edges,
        # never to a fabricated template target.
        assert "__jinja_dynamic__" in dot
        assert "shape = note" in dot
        assert 'style = dashed, color = "#b8860b"' in dot
        assert "name" in dot  # the rendered dynamic expression
        # Missing targets are dotted.
        assert '"missing_user.html" -> "ghost.html" ' in dot
        assert 'style = "dotted"' in dot

    def test_to_dot_can_disable_dynamic_section(self):
        env = GraphFixture.env()
        dot = build_dependency_report(env).to_dot(include_dynamic=False)
        assert "__jinja_dynamic__" not in dot

    def test_summary_is_reviewable_text(self):
        env = GraphFixture.env()
        report = build_dependency_report(env)
        text = str(report)
        assert "Template dependency report:" in text
        assert "Cyclic relationships:" in text
        assert "cycle_a.html -> cycle_b.html -> cycle_a.html" in text
        assert "Dynamic dependencies" in text
        assert "dynamic.html:1 include: name" in text
        assert "Shared dependencies:" in text
        assert "common.html is used by shared_a.html, shared_b.html" in text
        assert "Deterministic targets not found in loader:" in text
        assert "ghost.html" in text


# ---------------------------------------------------------------------------
# Public API surface and integration
# ---------------------------------------------------------------------------


class TestPublicAPI:
    def test_import_paths_and_aliases(self):
        # Top-level package exports.
        assert jinja2.build_dependency_report is build_dependency_report
        assert jinja2.DependencyReport is DependencyReport
        assert jinja2.TemplateReference is TemplateReference
        assert jinja2.TemplateDependency is TemplateReference
        assert jinja2.find_template_dependencies is collect_template_references

        # The meta module hosts the existing single-template interface and
        # the new batch API.
        assert meta.build_dependency_report is build_dependency_report
        assert meta.dependency_report is build_dependency_report
        assert meta.batch_dependency_report is build_dependency_report
        assert meta.build_dependency_graph is build_dependency_report
        assert meta.generate_dependency_report is build_dependency_report
        assert meta.find_template_dependencies is collect_template_references
        assert callable(meta.find_referenced_templates)

        # Dedicated module and singular compatibility module.
        from jinja2 import dependencies as dependencies_module
        from jinja2 import dependency as singular_module

        assert dependencies_module.build_dependency_report is build_dependency_report
        assert singular_module.build_dependency_report is build_dependency_report
        assert singular_module.DependencyReport is DependencyReport

    def test_environment_method_matches_function(self):
        env = GraphFixture.env()
        via_method = env.dependency_report()
        via_function = build_dependency_report(env)
        assert isinstance(via_method, DependencyReport)
        assert via_method.edge_pairs == via_function.edge_pairs
        assert via_method.cycles == via_function.cycles
        assert via_method.dynamic_references == via_function.dynamic_references

    def test_join_path_override_is_used_for_canonical_names(self):
        class RelativeEnvironment(Environment):
            def join_path(self, template, parent):
                if parent:
                    return posixpath.normpath(
                        posixpath.join(posixpath.dirname(parent), template)
                    )
                return template

        env = RelativeEnvironment(
            loader=DictLoader(
                {
                    "dir/parent.html": '{% include "child.html" %}',
                    "dir/child.html": "child",
                    "dir/a.html": '{% include "b.html" %}',
                    "dir/b.html": '{% include "a.html" %}',
                }
            )
        )
        report = env.dependency_report()

        assert report.graph["dir/parent.html"] == ["dir/child.html"]
        index = edge_index(report)
        assert ("dir/parent.html", "dir/child.html") in index
        assert index[("dir/parent.html", "dir/child.html")].target == "child.html"
        assert index[("dir/parent.html", "dir/child.html")].exists is True
        # Cycle detection runs on resolved canonical names.
        assert ["dir/a.html", "dir/b.html"] in report.cycles
        assert report.is_cyclic("dir/a.html")

    def test_filesystem_loader_batch_with_source_lines(self, tmp_path):
        templates = tmp_path / "templates"
        templates.mkdir()
        (templates / "base.html").write_text(
            "<html>{% block body %}{% endblock %}</html>\n", encoding="utf-8"
        )
        (templates / "index.html").write_text(
            '{% extends "base.html" %}\n{% include "partials/nav.html" %}\n',
            encoding="utf-8",
        )
        partials = templates / "partials"
        partials.mkdir()
        (partials / "nav.html").write_text("nav", encoding="utf-8")
        (templates / "dynamic.html").write_text(
            "{% include section %}\n", encoding="utf-8"
        )
        (templates / "c_a.html").write_text(
            '{% include "c_b.html" %}\n', encoding="utf-8"
        )
        (templates / "c_b.html").write_text(
            '{% include "c_a.html" %}\n', encoding="utf-8"
        )

        env = Environment(loader=FileSystemLoader(str(templates)))
        report = env.dependency_report()

        assert "index.html" in report.templates
        assert "partials/nav.html" in report.templates
        pairs = set(report.edge_pairs)
        assert ("index.html", "base.html") in pairs
        assert ("index.html", "partials/nav.html") in pairs
        assert ("c_a.html", "c_b.html") in pairs
        assert ["c_a.html", "c_b.html"] in report.cycles
        assert any(ref.expression == "section" for ref in report.dynamic_references)
        # Source text was available and attached for review.
        assert any(ref.source_line for ref in report.references)
        index = edge_index(report)
        assert index[("index.html", "base.html")].exists is True
