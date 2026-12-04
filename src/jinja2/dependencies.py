"""Batch template dependency analysis for Jinja templates.

This module turns the statically visible ``include``, ``extends`` and
``import`` / ``from ... import`` relationships of one or more templates
into a reviewable dependency graph.

Every relationship is classified into one of two certainties:

* :data:`DETERMINISTIC` -- the template name is a literal string constant,
  so the target is known at compile time and becomes a real graph edge;
* :data:`DYNAMIC` -- the template name is any other expression (a variable,
  a call, a concatenation, a conditional, ...).  Its target cannot be known
  statically and it is reported as a dynamic reference, never as an edge to
  a guessed template.

Cycles in the graph formed by the deterministic edges are enumerated
explicitly and the edges participating in them are flagged.  Dependencies
shared by several templates are collected separately so that the graph
never hides the many-to-one nature of those relationships.

The single-template introspection helper
:func:`jinja2.meta.find_referenced_templates` keeps its original semantics;
its output is now produced as a view over the structured
:class:`TemplateReference` records collected here.
"""

from __future__ import annotations

import dataclasses
import json
import typing as t
from collections import deque

from . import nodes
from .exceptions import TemplateNotFound
from .exceptions import TemplateSyntaxError

if t.TYPE_CHECKING:
    from .environment import Environment

#: Relation kind of an ``{% include %}`` statement.
INCLUDE: t.Final[str] = "include"

#: Relation kind of an ``{% extends %}`` statement.
EXTENDS: t.Final[str] = "extends"

#: Relation kind of an ``{% import %}`` statement.
IMPORT: t.Final[str] = "import"

#: Relation kind of a ``{% from ... import %}`` statement.
FROM_IMPORT: t.Final[str] = "from_import"

#: All supported relation kinds, in parser traversal order.
RELATION_KINDS: t.Final[tuple[str, ...]] = (
    EXTENDS,
    FROM_IMPORT,
    IMPORT,
    INCLUDE,
)

#: The template name is a static string literal; the edge is certain.
DETERMINISTIC: t.Final[str] = "deterministic"

#: The template name is not a static string literal; the target is dynamic.
DYNAMIC: t.Final[str] = "dynamic"

_KIND_BY_NODE: t.Final[dict[type[nodes.Node], str]] = {
    nodes.Extends: EXTENDS,
    nodes.FromImport: FROM_IMPORT,
    nodes.Import: IMPORT,
    nodes.Include: INCLUDE,
}

#: Node types that carry a template reference.  This mirrors the private
#: ``_ref_types`` tuple in :mod:`jinja2.meta`.
_REF_TYPES: t.Final[tuple[type[nodes.Node], ...]] = (
    nodes.Extends,
    nodes.FromImport,
    nodes.Import,
    nodes.Include,
)


@dataclasses.dataclass(frozen=True, slots=True)
class TemplateReference:
    """One statically observed template-name position.

    A statement such as ``{% include ["a.html", b] %}`` produces two
    records: one deterministic record for ``"a.html"`` (with
    :attr:`target` set and :attr:`dynamic` false) and one dynamic record
    for ``b`` (with :attr:`target` ``None`` and :attr:`dynamic` true).

    Attributes:
        source: Name of the template containing the reference.
        kind: One of :data:`INCLUDE`, :data:`EXTENDS`, :data:`IMPORT` and
            :data:`FROM_IMPORT`.
        target: The literal target name as written in the template, or
            ``None`` for a dynamic name.
        dynamic: ``True`` when the target name is not a static string.
        lineno: Line number of the statement (or of the name item for
            list/tuple candidates).
        position: Zero-based position of this name inside a list/tuple of
            candidate names.
        candidate_count: Number of name positions in the enclosing name
            expression (``1`` for a scalar name).
        expression: Best-effort rendering of the name expression for a
            dynamic reference, useful for manual review.
        source_line: The source line at :attr:`lineno` when source text was
            available during analysis.
        resolved: Canonical loader name after applying
            :meth:`Environment.join_path` (equal to ``target`` for the
            default environment).
        exists: Whether the resolved name is available from the loader;
            ``None`` when no loader/existence check was performed.
    """

    source: str
    kind: str
    target: str | None
    dynamic: bool
    lineno: int | None = None
    position: int = 0
    candidate_count: int = 1
    expression: str | None = None
    source_line: str | None = None
    resolved: str | None = None
    exists: bool | None = None

    @property
    def certainty(self) -> str:
        """Either :data:`DETERMINISTIC` or :data:`DYNAMIC`."""
        return DYNAMIC if self.dynamic else DETERMINISTIC

    @property
    def name(self) -> str | None:
        """Alias for :attr:`target` (the literal name, or ``None`` dynamic)."""
        return self.target

    @property
    def is_dynamic(self) -> bool:
        """Alias for :attr:`dynamic`."""
        return self.dynamic

    @property
    def is_deterministic(self) -> bool:
        """Whether this reference is a static string dependency."""
        return not self.dynamic

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-safe dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True, slots=True)
class DependencyEdge:
    """A unique deterministic dependency between two templates.

    Multiple statements in the same source referencing the same resolved
    target are merged into one edge; the individual observations are kept
    in :attr:`references` for auditability.

    The edge is iterable as a ``(source, resolved_target)`` pair so that
    ``for source, target in report.edges`` style usage keeps working.
    """

    source: str
    target: str
    resolved_target: str
    kind: str
    kinds: tuple[str, ...] = ()
    lineno: int | None = None
    references: tuple[TemplateReference, ...] = ()
    in_cycle: bool = False
    shared: bool = False
    exists: bool | None = None

    @property
    def pair(self) -> tuple[str, str]:
        """The canonical ``(source, resolved_target)`` edge pair."""
        return (self.source, self.resolved_target)

    def __iter__(self) -> t.Iterator[str]:
        yield self.source
        yield self.resolved_target

    def __getitem__(self, index: int) -> str:
        return (self.source, self.resolved_target)[index]

    def __len__(self) -> int:
        return 2

    def to_dict(self) -> dict[str, t.Any]:
        """Return a JSON-safe dictionary representation."""
        return {
            "source": self.source,
            "target": self.target,
            "resolved_target": self.resolved_target,
            "kind": self.kind,
            "kinds": list(self.kinds),
            "lineno": self.lineno,
            "in_cycle": self.in_cycle,
            "shared": self.shared,
            "exists": self.exists,
            "references": [ref.to_dict() for ref in self.references],
        }


@dataclasses.dataclass(frozen=True, slots=True)
class DependencyCycle:
    """A directed cycle formed by deterministic edges.

    Attributes:
        nodes: Cycle members in traversal order, without repeating the
            first node at the end.
        path: The closed walk, i.e. ``nodes`` followed by ``nodes[0]``.
        edges: The ``(source, target)`` pairs making up the closed walk.
    """

    nodes: tuple[str, ...]
    path: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, t.Any]:
        return {
            "nodes": list(self.nodes),
            "path": list(self.path),
            "edges": [list(edge) for edge in self.edges],
        }


@dataclasses.dataclass(frozen=True, slots=True)
class SharedDependency:
    """A deterministic target referenced by at least two templates."""

    target: str
    dependents: tuple[str, ...]
    occurrences: int

    def to_dict(self) -> dict[str, t.Any]:
        return {
            "target": self.target,
            "dependents": list(self.dependents),
            "occurrences": self.occurrences,
        }


@dataclasses.dataclass(frozen=True, slots=True)
class DependencyAnalysisError:
    """A template that could not be loaded or parsed during a batch run."""

    template: str
    error_type: str
    message: str
    lineno: int | None = None

    def to_dict(self) -> dict[str, t.Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class TemplateAnalysis:
    """The structured single-template analysis result.

    This is the richer counterpart of
    :func:`jinja2.meta.find_referenced_templates`: it keeps every observed
    reference as a :class:`TemplateReference` with its kind and location.
    """

    name: str
    source: str | None
    references: list[TemplateReference]
    error: DependencyAnalysisError | None = None

    @property
    def deterministic_references(self) -> list[TemplateReference]:
        return [ref for ref in self.references if not ref.dynamic]

    @property
    def certain_references(self) -> list[TemplateReference]:
        """Alias for :attr:`deterministic_references`."""
        return self.deterministic_references

    @property
    def dynamic_references(self) -> list[TemplateReference]:
        return [ref for ref in self.references if ref.dynamic]

    @property
    def dynamic(self) -> list[TemplateReference]:
        """Alias for :attr:`dynamic_references`."""
        return self.dynamic_references

    @property
    def targets(self) -> list[str]:
        """Raw literal target names in observation order, repeats included."""
        return [ref.target for ref in self.references if ref.target is not None]

    @property
    def dependencies(self) -> list[str]:
        """Alias for :attr:`targets`."""
        return self.targets

    def to_dict(self) -> dict[str, t.Any]:
        return {
            "name": self.name,
            "error": self.error.to_dict() if self.error is not None else None,
            "references": [ref.to_dict() for ref in self.references],
        }


def _dot_quote(value: str) -> str:
    """Quote and escape a string for use as a Graphviz DOT label/id."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _dot_id(name: str) -> str:
    """Return a safe DOT node identifier for a template name."""
    return _dot_quote(name)


class DependencyReport:
    """The result of a batch template dependency analysis.

    Instances are produced by :func:`build_dependency_report` (or
    :meth:`Environment.dependency_report`).  The report separates the three
    relationships the caller needs to distinguish:

    * :attr:`edges` / :attr:`deterministic_edges` -- certain dependencies
      with literal names (the dependency graph);
    * :attr:`dynamic_references` / :attr:`dynamic` -- dependencies whose
      names are computed at runtime;
    * :attr:`cycles` -- cyclic relationships in the deterministic graph,
      with :attr:`DependencyEdge.in_cycle` flags on the participating edges.

    Additional review views: :attr:`graph` (adjacency mapping),
    :attr:`shared_dependencies` / :attr:`shared` (many-to-one dependencies),
    :attr:`missing` (literal targets the loader cannot resolve),
    :attr:`errors` (load/parse failures collected during the batch), and
    the :meth:`to_dict`, :meth:`to_json` and :meth:`to_dot` renderers.
    """

    def __init__(
        self,
        *,
        roots: list[str],
        templates: list[str],
        transitive_templates: list[str],
        analyses: dict[str, TemplateAnalysis],
        references: list[TemplateReference],
        edges: list[DependencyEdge],
        cycles: list[list[str]],
        cycle_details: list[DependencyCycle],
        shared_dependencies: dict[str, list[str]],
        missing: list[str],
        errors: list[DependencyAnalysisError],
        follow_transitive: bool = True,
    ) -> None:
        self.roots = roots
        #: The batch templates the report was asked to analyze (the loader
        #: listing when no explicit names were given), sorted.
        self.templates = templates
        #: Additional templates reached through deterministic edges while
        #: following the transitive closure, sorted.
        self.transitive_templates = transitive_templates
        self.analyses = analyses
        self.references = references
        self.edges = edges
        self.cycles = cycles
        self.cycle_details = cycle_details
        self.shared_dependencies = shared_dependencies
        self.missing = missing
        self.errors = errors
        self.follow_transitive = follow_transitive

    @property
    def analyzed_templates(self) -> list[str]:
        """Every template with a stored analysis, batch and transitive."""
        return sorted(self.analyses)

    # -- certain dependencies -------------------------------------------

    @property
    def deterministic_references(self) -> list[TemplateReference]:
        """All references with a static string target."""
        return [ref for ref in self.references if not ref.dynamic]

    @property
    def certain_references(self) -> list[TemplateReference]:
        """Alias for :attr:`deterministic_references`."""
        return self.deterministic_references

    @property
    def deterministic_edges(self) -> list[DependencyEdge]:
        """The unique edges of the certain (deterministic) dependency graph.

        Every edge in :attr:`edges` is deterministic by construction; this
        alias makes the classification explicit for callers.
        """
        return self.edges

    @property
    def certain_edges(self) -> list[DependencyEdge]:
        """Alias for :attr:`deterministic_edges`."""
        return self.edges

    @property
    def static_edges(self) -> list[DependencyEdge]:
        """Alias for :attr:`deterministic_edges`."""
        return self.edges

    @property
    def dependency_edges(self) -> list[DependencyEdge]:
        """Alias for :attr:`deterministic_edges`."""
        return self.edges

    @property
    def edge_pairs(self) -> list[tuple[str, str]]:
        """All deterministic edges as ``(source, resolved_target)`` pairs."""
        return [edge.pair for edge in self.edges]

    # -- dynamic dependencies --------------------------------------------

    @property
    def dynamic_references(self) -> list[TemplateReference]:
        """All references whose template name is not a static literal."""
        return [ref for ref in self.references if ref.dynamic]

    @property
    def dynamic(self) -> list[TemplateReference]:
        """Alias for :attr:`dynamic_references`."""
        return self.dynamic_references

    @property
    def dynamic_edges(self) -> list[TemplateReference]:
        """Dynamic relationships as reference records (there is no target node)."""
        return self.dynamic_references

    @property
    def dynamic_dependencies(self) -> list[TemplateReference]:
        """Alias for :attr:`dynamic_references`."""
        return self.dynamic_references

    # -- graph views ------------------------------------------------------

    @property
    def graph(self) -> dict[str, list[str]]:
        """Canonical adjacency mapping: source template -> targets.

        Targets are listed in first-observation (source/AST) order with
        duplicates removed, matching the order produced by
        :func:`jinja2.meta.find_referenced_templates`.  Use
        :attr:`sorted_graph` for lexicographically sorted adjacency.
        """
        graph: dict[str, list[str]] = {name: [] for name in self.templates}
        for reference in self.references:
            if reference.dynamic or reference.resolved is None:
                continue
            targets = graph.setdefault(reference.source, [])
            if reference.resolved not in targets:
                targets.append(reference.resolved)
        return graph

    @property
    def sorted_graph(self) -> dict[str, list[str]]:
        """Like :attr:`graph` but every target list is sorted."""
        return {source: sorted(targets) for source, targets in self.graph.items()}

    #: Alias for :attr:`graph`.
    adjacency = graph

    @property
    def dependency_graph(self) -> dict[str, list[str]]:
        """Alias for :attr:`graph`."""
        return self.graph

    @property
    def dependencies(self) -> dict[str, list[str]]:
        """Alias for :attr:`graph` (the source -> targets dependency map)."""
        return self.graph

    @property
    def dependency_map(self) -> dict[str, list[str]]:
        """Alias for :attr:`graph`."""
        return self.graph

    @property
    def template_names(self) -> list[str]:
        """Alias for :attr:`templates`."""
        return self.templates

    @property
    def nodes(self) -> list[str]:
        """All template names known to the graph (analyzed plus targets)."""
        nodes = set(self.templates)
        for edge in self.edges:
            nodes.add(edge.source)
            nodes.add(edge.resolved_target)
        return sorted(nodes)

    # -- cycles -----------------------------------------------------------

    @property
    def cyclic_templates(self) -> frozenset[str]:
        """Names of templates that take part in at least one cycle."""
        return frozenset(name for cycle in self.cycles for name in cycle)

    @property
    def cyclic_template_names(self) -> list[str]:
        """Sorted :attr:`cyclic_templates`."""
        return sorted(self.cyclic_templates)

    @property
    def cyclic_edges(self) -> list[DependencyEdge]:
        """Deterministic edges that belong to a reported cycle."""
        return [edge for edge in self.edges if edge.in_cycle]

    @property
    def cycle_paths(self) -> list[list[str]]:
        """Each cycle as a closed walk (first node repeated at the end)."""
        return [list(cycle.path) for cycle in self.cycle_details]

    @property
    def circular_dependencies(self) -> list[list[str]]:
        """Alias for :attr:`cycles`."""
        return self.cycles

    def is_cyclic(self, template: str) -> bool:
        """Return whether ``template`` participates in a cycle."""
        return template in self.cyclic_templates

    # -- shared / external dependencies ----------------------------------

    @property
    def shared(self) -> list[SharedDependency]:
        """Dependencies referenced by two or more distinct templates."""
        occurrences: dict[str, int] = {}
        for edge in self.edges:
            occurrences[edge.resolved_target] = occurrences.get(
                edge.resolved_target, 0
            ) + len(edge.references)
        return [
            SharedDependency(
                target=target,
                dependents=tuple(dependents),
                occurrences=occurrences.get(target, 0),
            )
            for target, dependents in sorted(self.shared_dependencies.items())
        ]

    @property
    def shared_dependency_names(self) -> list[str]:
        """Sorted names of the shared dependencies."""
        return sorted(self.shared_dependencies)

    @property
    def external_dependencies(self) -> list[str]:
        """Deterministic targets that were not part of the analyzed batch."""
        analyzed = set(self.templates)
        return sorted(
            {
                edge.resolved_target
                for edge in self.edges
                if edge.resolved_target not in analyzed
            }
        )

    @property
    def internal_edges(self) -> list[DependencyEdge]:
        """Edges whose target was analyzed as part of this report."""
        analyzed = set(self.templates)
        return [edge for edge in self.edges if edge.resolved_target in analyzed]

    @property
    def external_edges(self) -> list[DependencyEdge]:
        """Edges pointing at templates outside the analyzed batch."""
        analyzed = set(self.templates)
        return [edge for edge in self.edges if edge.resolved_target not in analyzed]

    # -- rendering --------------------------------------------------------

    def to_dict(self) -> dict[str, t.Any]:
        """Return a plain JSON-safe dictionary of the whole report."""
        return {
            "templates": list(self.templates),
            "roots": list(self.roots),
            "transitive_templates": list(self.transitive_templates),
            "analyzed_templates": self.analyzed_templates,
            "follow_transitive": self.follow_transitive,
            "nodes": self.nodes,
            "graph": self.graph,
            "sorted_graph": self.sorted_graph,
            "analyses": {
                name: analysis.to_dict() for name, analysis in self.analyses.items()
            },
            "edges": [edge.to_dict() for edge in self.edges],
            "deterministic_edges": [edge.to_dict() for edge in self.edges],
            "references": [ref.to_dict() for ref in self.references],
            "deterministic_references": [
                ref.to_dict() for ref in self.deterministic_references
            ],
            "dynamic_references": [ref.to_dict() for ref in self.dynamic_references],
            "cycles": [list(cycle) for cycle in self.cycles],
            "cycle_details": [cycle.to_dict() for cycle in self.cycle_details],
            "cyclic_templates": self.cyclic_template_names,
            "cyclic_edges": [edge.to_dict() for edge in self.cyclic_edges],
            "shared_dependencies": {
                target: list(dependents)
                for target, dependents in self.shared_dependencies.items()
            },
            "shared": [item.to_dict() for item in self.shared],
            "external_dependencies": self.external_dependencies,
            "missing": list(self.missing),
            "errors": [error.to_dict() for error in self.errors],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        """Serialize the report to a JSON string."""
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def to_dot(
        self,
        *,
        include_dynamic: bool = True,
        highlight_cycles: bool = True,
    ) -> str:
        """Render the graph as Graphviz DOT source.

        Deterministic edges are solid; cycle edges are drawn in red and the
        cyclic nodes get a red fill.  Dynamic references are drawn as dashed
        amber edges to a dedicated ``dynamic`` note node so they are visually
        distinct from certain edges instead of being attached to a guessed
        target.
        """
        lines = [
            "digraph JinjaDependencyReport {",
            "  rankdir = LR;",
            '  graph [fontname = "sans-serif"];',
            '  node [shape = box, style = "rounded,filled", '
            'fillcolor = "#f5f5f5", fontname = "sans-serif", fontsize = 11];',
            '  edge [fontname = "sans-serif", fontsize = 10];',
        ]

        cyclic = self.cyclic_templates
        for name in self.nodes:
            attributes = [f"label = {_dot_quote(name)}"]
            if highlight_cycles and name in cyclic:
                attributes.append('fillcolor = "#ffd9d9"')
                attributes.append("penwidth = 2")
            lines.append(f"  {_dot_id(name)} [{', '.join(attributes)}];")

        for edge in self.edges:
            attributes = [f"label = {_dot_quote(edge.kind)}"]
            if highlight_cycles and edge.in_cycle:
                attributes.append('color = "#c0392b"')
                attributes.append("penwidth = 2")
            elif edge.shared:
                attributes.append('color = "#1f6feb"')
            if edge.exists is False:
                attributes.append('style = "dotted"')
            lines.append(
                f"  {_dot_id(edge.source)} -> {_dot_id(edge.resolved_target)} "
                f"[{', '.join(attributes)}];"
            )

        if include_dynamic and self.dynamic_references:
            lines.append(
                '  __jinja_dynamic__ [shape = note, style = "dashed,filled", '
                'fillcolor = "#fff3cd", label = '
                f"{_dot_quote('dynamic template name (unknown at compile time)')}];"
            )
            for ref in self.dynamic_references:
                label = ref.kind
                if ref.lineno is not None:
                    label = f"{label} @line {ref.lineno}"
                if ref.expression:
                    label = f"{label}: {ref.expression}"
                lines.append(
                    f"  {_dot_id(ref.source)} -> __jinja_dynamic__ "
                    f'[style = dashed, color = "#b8860b", '
                    f"label = {_dot_quote(label)}];"
                )

        lines.append("}")
        return "\n".join(lines) + "\n"

    def summary(self) -> str:
        """Return a human-readable, reviewable text summary."""
        lines = [
            "Template dependency report: "
            f"{len(self.templates)} batch template(s)"
            + (
                f" plus {len(self.transitive_templates)} transitive"
                if self.transitive_templates
                else ""
            )
            + f", {len(self.edges)} deterministic edge(s), "
            f"{len(self.dynamic_references)} dynamic reference(s), "
            f"{len(self.cycles)} cycle(s), "
            f"{len(self.shared_dependencies)} shared dependency(s), "
            f"{len(self.missing)} missing target(s), "
            f"{len(self.errors)} error(s).",
        ]

        if self.cycles:
            lines.append("")
            lines.append("Cyclic relationships:")
            for cycle in self.cycle_details:
                lines.append("  - " + " -> ".join(cycle.path))

        if self.dynamic_references:
            lines.append("")
            lines.append("Dynamic dependencies (target name not statically known):")
            for ref in self.dynamic_references:
                location = f"{ref.source}:{ref.lineno}" if ref.lineno else ref.source
                expression = ref.expression or type(ref).__name__
                lines.append(f"  - {location} {ref.kind}: {expression}")

        if self.shared_dependencies:
            lines.append("")
            lines.append("Shared dependencies:")
            for target, dependents in sorted(self.shared_dependencies.items()):
                lines.append(f"  - {target} is used by {', '.join(dependents)}")

        if self.missing:
            lines.append("")
            lines.append("Deterministic targets not found in loader:")
            for target in self.missing:
                lines.append(f"  - {target}")

        if self.errors:
            lines.append("")
            lines.append("Analysis errors:")
            for error in self.errors:
                location = f" (line {error.lineno})" if error.lineno else ""
                lines.append(
                    f"  - {error.template}: {error.error_type}: "
                    f"{error.message}{location}"
                )

        return "\n".join(lines)

    def __str__(self) -> str:
        return self.summary()


#: Convenience alias for callers that prefer the name "graph".
DependencyGraph = DependencyReport


# ---------------------------------------------------------------------------
# AST-level extraction
# ---------------------------------------------------------------------------


def _render_expression(node: nodes.Expr) -> str:
    """Render a best-effort compact textual form of a name expression.

    This is only used for human review of dynamic references; it never
    participates in edge classification, so any unexpected node shape falls
    back to the node class name.
    """
    try:
        if isinstance(node, nodes.Const):
            return repr(node.value)
        if isinstance(node, nodes.Name):
            return node.name
        if isinstance(node, nodes.TemplateData):
            return repr(node.data)
        if isinstance(node, nodes.Tuple):
            items = ", ".join(_render_expression(item) for item in node.items)
            return f"({items})"
        if isinstance(node, nodes.List):
            items = ", ".join(_render_expression(item) for item in node.items)
            return f"[{items}]"
        if isinstance(node, nodes.Concat):
            parts = " ~ ".join(_render_expression(item) for item in node.nodes)
            return f"({parts})"
        if isinstance(node, nodes.Getattr):
            return f"{_render_expression(node.node)}.{node.attr}"
        if isinstance(node, nodes.Getitem):
            return f"{_render_expression(node.node)}[{_render_expression(node.arg)}]"
        if isinstance(node, nodes.CondExpr):
            text = (
                f"{_render_expression(node.expr1)} if {_render_expression(node.test)}"
            )
            if node.expr2 is not None:
                text += f" else {_render_expression(node.expr2)}"
            return text
        if isinstance(node, nodes.BinExpr):
            return (
                f"({_render_expression(node.left)} {node.operator} "
                f"{_render_expression(node.right)})"
            )
        if isinstance(node, nodes.UnaryExpr):
            return f"{node.operator}{_render_expression(node.node)}"
        if isinstance(node, nodes.Filter):
            subject = _render_expression(node.node) if node.node is not None else ""
            args = ", ".join(
                [_render_expression(arg) for arg in node.args]
                + [f"{kw.key}={_render_expression(kw.value)}" for kw in node.kwargs]
            )
            if args:
                return f"{subject}|{node.name}({args})"
            return f"{subject}|{node.name}"
        if isinstance(node, nodes.Call):
            func = _render_expression(node.node)
            args = ", ".join(
                [_render_expression(arg) for arg in node.args]
                + [f"{kw.key}={_render_expression(kw.value)}" for kw in node.kwargs]
            )
            return f"{func}({args})"
        return type(node).__name__
    except Exception:  # pragma: no cover - defensive rendering only
        return type(node).__name__


def _iter_node_references(
    node: nodes.Node,
    source_name: str,
    source_lines: list[str] | None,
) -> t.Iterator[TemplateReference]:
    """Yield structured references for one include/extends/import node.

    The classification mirrors :func:`jinja2.meta.find_referenced_templates`
    exactly: static string constants become deterministic records;
    tuple/list candidates are expanded item by item; every other expression
    (and every non-constant item) becomes a dynamic record.  Non-string
    constant items inside a candidate list are ignored, as in the legacy
    iterator.
    """
    kind = _KIND_BY_NODE.get(type(node))
    if kind is None:
        for node_type, node_kind in _KIND_BY_NODE.items():
            if isinstance(node, node_type):
                kind = node_kind
                break
    assert kind is not None  # only called with _REF_TYPES nodes

    template = node.template  # type: ignore[attr-defined]
    statement_lineno = node.lineno

    def line_text(lineno: int | None) -> str | None:
        if source_lines is None or lineno is None or lineno < 1:
            return None
        if lineno > len(source_lines):
            return None
        return source_lines[lineno - 1]

    def make(
        target: str | None,
        *,
        dynamic: bool,
        lineno: int | None = None,
        position: int = 0,
        candidate_count: int = 1,
        expression: str | None = None,
    ) -> TemplateReference:
        effective_lineno = statement_lineno if lineno is None else lineno
        return TemplateReference(
            source=source_name,
            kind=kind,
            target=target,
            dynamic=dynamic,
            lineno=effective_lineno,
            position=position,
            candidate_count=candidate_count,
            expression=expression,
            source_line=line_text(effective_lineno),
        )

    if not isinstance(template, nodes.Const):
        if isinstance(template, (nodes.Tuple, nodes.List)):
            items = template.items
            count = len(items)
            for position, item in enumerate(items):
                item_lineno = getattr(item, "lineno", None) or statement_lineno
                if isinstance(item, nodes.Const):
                    if isinstance(item.value, str):
                        yield make(
                            item.value,
                            dynamic=False,
                            lineno=item_lineno,
                            position=position,
                            candidate_count=count,
                        )
                    # Non-string constant items carry no template name and
                    # are ignored, matching find_referenced_templates.
                else:
                    yield make(
                        None,
                        dynamic=True,
                        lineno=item_lineno,
                        position=position,
                        candidate_count=count,
                        expression=_render_expression(item),
                    )
        else:
            yield make(None, dynamic=True, expression=_render_expression(template))
        return

    value = template.value
    if isinstance(value, str):
        yield make(value, dynamic=False)
    elif isinstance(node, nodes.Include) and isinstance(value, (tuple, list)):
        for position, name in enumerate(value):
            if isinstance(name, str):
                yield make(
                    name,
                    dynamic=False,
                    lineno=template.lineno,
                    position=position,
                    candidate_count=len(value),
                )
    else:
        # A constant that is not a string (or a non-string scalar used as a
        # template name) is reported as dynamic/unknown, matching the None
        # yielded by find_referenced_templates.
        yield make(None, dynamic=True, expression=_render_expression(template))


def iter_template_references(
    ast: nodes.Template,
    *,
    source_name: str = "<template>",
    source: str | None = None,
) -> t.Iterator[TemplateReference]:
    """Iterate over all structured references found in one template AST.

    This is the structured counterpart of
    :func:`jinja2.meta.find_referenced_templates`.  Records are yielded in
    AST document order, expanding list/tuple candidates item by item.

    Pass ``source`` (the original template source) to populate
    :attr:`TemplateReference.source_line` for review.
    """
    source_lines = source.splitlines() if source is not None else None
    for node in ast.find_all(_REF_TYPES):
        yield from _iter_node_references(node, source_name, source_lines)


def collect_template_references(
    ast: nodes.Template,
    *,
    source_name: str = "<template>",
    source: str | None = None,
) -> list[TemplateReference]:
    """Return all :class:`TemplateReference` records for one template AST."""
    return list(iter_template_references(ast, source_name=source_name, source=source))


#: Descriptive alias for callers that prefer the "analyze" verb.
analyze_template_references = collect_template_references


# ---------------------------------------------------------------------------
# Name resolution and single-template analysis
# ---------------------------------------------------------------------------


class _NameResolver:
    """Cache loader existence checks for canonical template names."""

    def __init__(self, environment: Environment, *, check: bool = True) -> None:
        self._environment = environment
        self._check = check
        self._known: set[str] | None = None
        self._cache: dict[str, bool | None] = {}
        if check and environment.loader is not None:
            try:
                self._known = set(environment.list_templates())
            except Exception:
                # Loaders that cannot enumerate templates fall back to
                # probing get_source per target.
                self._known = None

    def check(self, name: str) -> bool | None:
        if not self._check:
            return None
        if self._known is not None:
            return name in self._known
        if name in self._cache:
            return self._cache[name]
        loader = self._environment.loader
        assert loader is not None
        try:
            loader.get_source(self._environment, name)
        except TemplateNotFound:
            result: bool | None = False
        except Exception:
            # The loader cannot answer (e.g. has_source_access is False);
            # existence is genuinely unknown rather than absent.
            result = None
        else:
            result = True
        self._cache[name] = result
        return result


def _resolve_reference(
    environment: Environment,
    resolver: _NameResolver | None,
    ref: TemplateReference,
) -> TemplateReference:
    if ref.dynamic or ref.target is None:
        return ref
    resolved = environment.join_path(ref.target, ref.source)
    exists = resolver.check(resolved) if resolver is not None else None
    return dataclasses.replace(ref, resolved=resolved, exists=exists)


def _analyze_name(
    environment: Environment,
    name: str,
    resolver: _NameResolver | None,
    *,
    source: str | None = None,
    filename: str | None = None,
    capture_errors: bool = True,
) -> TemplateAnalysis:
    loader = environment.loader
    if source is None:
        if loader is None:
            raise TypeError(
                "Cannot load template {name!r}: the environment has no loader. "
                "Pass source explicitly or use collect_template_references."
            )
        try:
            source, filename, _uptodate = loader.get_source(environment, name)
        except TemplateNotFound as exc:
            if not capture_errors:
                raise
            error = DependencyAnalysisError(
                template=name,
                error_type=type(exc).__name__,
                message=str(exc),
            )
            return TemplateAnalysis(name=name, source=None, references=[], error=error)

    try:
        ast = environment.parse(source, name, filename)
    except TemplateSyntaxError as exc:
        if not capture_errors:
            raise
        error = DependencyAnalysisError(
            template=name,
            error_type=type(exc).__name__,
            message=exc.message or str(exc),
            lineno=exc.lineno,
        )
        return TemplateAnalysis(name=name, source=source, references=[], error=error)

    references = [
        _resolve_reference(environment, resolver, ref)
        for ref in iter_template_references(ast, source_name=name, source=source)
    ]
    return TemplateAnalysis(name=name, source=source, references=references)


def analyze_template(
    environment: Environment,
    name: str,
    *,
    source: str | None = None,
) -> TemplateAnalysis:
    """Analyze a single template by name using the environment's loader.

    Load and parse errors are captured on the returned
    :class:`TemplateAnalysis` as :attr:`TemplateAnalysis.error` instead of
    being raised, so callers can inspect a template that cannot be
    compiled.  For AST-only analysis use
    :func:`collect_template_references`.
    """
    resolver = _NameResolver(environment) if environment.loader is not None else None
    return _analyze_name(
        environment, name, resolver, source=source, capture_errors=True
    )


# ---------------------------------------------------------------------------
# Cycle enumeration
# ---------------------------------------------------------------------------


def enumerate_cycles(
    adjacency: dict[str, list[str]],
    nodes: t.Collection[str],
) -> list[list[str]]:
    """Enumerate every elementary directed cycle in ``adjacency``.

    The canonical-start DFS (each cycle is reported from its
    lexicographically smallest member) yields each simple cycle exactly
    once.  Template graphs are small in practice; pathological graphs with
    exponentially many cycles are inherent to exhaustive cycle listing.
    """
    ordered = sorted(nodes)
    rank = {name: index for index, name in enumerate(ordered)}
    cycles: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()

    for start in ordered:
        start_rank = rank[start]
        path: list[str] = [start]
        on_path: set[str] = {start}
        next_index: dict[str, int] = {start: 0}

        while path:
            node = path[-1]
            neighbors = adjacency.get(node, ())
            index = next_index.get(node, 0)

            if index >= len(neighbors):
                path.pop()
                on_path.discard(node)
                next_index.pop(node, None)
                continue

            nxt = neighbors[index]
            next_index[node] = index + 1

            if nxt not in rank or rank[nxt] < start_rank:
                continue
            if nxt == start:
                cycle = tuple(path)
                if cycle not in seen:
                    seen.add(cycle)
                    cycles.append(list(cycle))
            elif nxt in on_path:
                # A back edge to an intermediate node closes a cycle whose
                # smallest member is later in ``ordered``; that outer
                # iteration reports it.
                continue
            else:
                on_path.add(nxt)
                path.append(nxt)
                next_index[nxt] = 0

    return cycles


# ---------------------------------------------------------------------------
# Batch report
# ---------------------------------------------------------------------------


def build_dependency_report(
    environment: Environment,
    templates: t.Iterable[str] | None = None,
    *,
    extensions: t.Collection[str] | None = None,
    filter_func: t.Callable[[str], bool] | None = None,
    follow_transitive: bool = True,
    ignore_errors: bool = True,
    check_existence: bool = True,
) -> DependencyReport:
    """Build a batch dependency report for templates in an environment.

    :param environment: The environment whose loader provides the templates
        and whose :meth:`~Environment.join_path` implements any relative
        name resolution.
    :param templates: Template names to analyze.  When ``None`` (the
        default), all templates reported by
        :meth:`Environment.list_templates` are analyzed, optionally
        filtered by ``extensions`` or ``filter_func``.
    :param extensions: File extensions used to filter the loader's template
        list, like :meth:`Environment.list_templates`.
    :param filter_func: Optional predicate passed to
        :meth:`Environment.list_templates` (or applied to explicit names).
    :param follow_transitive: When ``True`` (the default), deterministic
        targets referenced by the requested templates are analyzed as well,
        so the report covers the full transitive graph.  Set to ``False``
        to report only the requested batch.
    :param ignore_errors: When ``True`` (the default), templates that cannot
        be loaded or parsed are recorded in
        :attr:`DependencyReport.errors` and the batch continues.  When
        ``False``, the first underlying exception is raised.
    :param check_existence: When ``True`` (the default), each deterministic
        target is checked against the loader and the result is stored on
        edges/references and in :attr:`DependencyReport.missing`.

    The returned :class:`DependencyReport` separates deterministic edges,
    dynamic references and cycles.  The semantics of
    :func:`jinja2.meta.find_referenced_templates` are unaffected.
    """
    if environment.loader is None:
        raise TypeError(
            "A dependency report requires an environment with a loader. "
            "Configure a loader (for example DictLoader or FileSystemLoader) "
            "or analyze a parsed AST with collect_template_references."
        )

    if templates is None:
        roots = list(environment.list_templates(extensions, filter_func))
    else:
        roots = list(templates)
        if extensions is not None and filter_func is not None:
            raise TypeError(
                "either extensions or filter_func can be passed, but not both"
            )
        if filter_func is not None:
            roots = [name for name in roots if filter_func(name)]
        if extensions is not None:
            roots = [
                name
                for name in roots
                if "." in name and name.rsplit(".", 1)[1] in extensions
            ]

    resolver = _NameResolver(environment, check=check_existence)

    # Deduplicate the requested batch while preserving its order.  When no
    # explicit names were given the loader listing is already sorted.
    batch = list(dict.fromkeys(roots))
    batch_set = set(batch)

    analyses: dict[str, TemplateAnalysis] = {}
    errors: list[DependencyAnalysisError] = []

    def process(name: str, *, is_batch: bool) -> TemplateAnalysis:
        analysis = _analyze_name(
            environment,
            name,
            resolver,
            capture_errors=ignore_errors,
        )
        analyses[name] = analysis
        if analysis.error is not None:
            # A missing target reached through a deterministic edge is a
            # missing dependency (reported via ``missing``), not a failure
            # of a batch template itself.
            if is_batch or analysis.error.error_type != "TemplateNotFound":
                errors.append(analysis.error)
        return analysis

    # The requested batch is always analyzed in full.
    for name in batch:
        process(name, is_batch=True)

    # Optionally close the graph over deterministic targets.
    queued: set[str] = set()
    queue: deque[str] = deque()
    if follow_transitive:
        for analysis in analyses.values():
            for ref in analysis.references:
                if ref.dynamic or ref.resolved is None:
                    continue
                target = ref.resolved
                if target not in analyses and target not in queued:
                    queued.add(target)
                    queue.append(target)

        while queue:
            name = queue.popleft()
            queued.discard(name)
            if name in analyses:
                continue
            analysis = process(name, is_batch=False)
            for ref in analysis.references:
                if ref.dynamic or ref.resolved is None:
                    continue
                target = ref.resolved
                if target not in analyses and target not in queued:
                    queued.add(target)
                    queue.append(target)

    references: list[TemplateReference] = []
    for analysis in analyses.values():
        references.extend(analysis.references)

    # Merge observations into unique deterministic edges keyed by the
    # canonical (source, resolved target) pair.
    edge_map: dict[tuple[str, str], DependencyEdge] = {}
    for ref in references:
        if ref.dynamic or ref.target is None or ref.resolved is None:
            continue
        key = (ref.source, ref.resolved)
        existing = edge_map.get(key)
        if existing is None:
            edge_map[key] = DependencyEdge(
                source=ref.source,
                target=ref.target,
                resolved_target=ref.resolved,
                kind=ref.kind,
                kinds=(ref.kind,),
                lineno=ref.lineno,
                references=(ref,),
                exists=ref.exists,
            )
        else:
            kinds = tuple(dict.fromkeys((*existing.kinds, ref.kind)))
            lineno = existing.lineno
            if lineno is None:
                lineno = ref.lineno
            exists = existing.exists
            if exists is None:
                exists = ref.exists
            edge_map[key] = dataclasses.replace(
                existing,
                kinds=kinds,
                lineno=lineno,
                references=(*existing.references, ref),
                exists=exists,
            )

    edges = sorted(
        edge_map.values(),
        key=lambda edge: (edge.source, edge.resolved_target, edge.kind),
    )

    adjacency: dict[str, list[str]] = {name: [] for name in analyses}
    for edge in edges:
        targets = adjacency.setdefault(edge.source, [])
        if edge.resolved_target not in targets:
            targets.append(edge.resolved_target)
    for targets in adjacency.values():
        targets.sort()

    all_nodes = set(analyses)
    for edge in edges:
        all_nodes.add(edge.source)
        all_nodes.add(edge.resolved_target)

    cycles = enumerate_cycles(adjacency, all_nodes)

    cycle_edge_keys: set[tuple[str, str]] = set()
    cycle_details: list[DependencyCycle] = []
    for cycle in cycles:
        edges_in_cycle = tuple(
            (cycle[index], cycle[(index + 1) % len(cycle)])
            for index in range(len(cycle))
        )
        cycle_edge_keys.update(edges_in_cycle)
        cycle_details.append(
            DependencyCycle(
                nodes=tuple(cycle),
                path=tuple([*cycle, cycle[0]]),
                edges=edges_in_cycle,
            )
        )

    dependents: dict[str, set[str]] = {}
    for edge in edges:
        dependents.setdefault(edge.resolved_target, set()).add(edge.source)
    shared_dependencies = {
        target: sorted(sources)
        for target, sources in sorted(dependents.items())
        if len(sources) >= 2
    }
    shared_targets = set(shared_dependencies)

    edges = [
        dataclasses.replace(
            edge,
            in_cycle=(edge.pair in cycle_edge_keys),
            shared=(edge.resolved_target in shared_targets),
        )
        for edge in edges
    ]

    missing = sorted({edge.resolved_target for edge in edges if edge.exists is False})

    batch_sorted = sorted(batch_set)
    transitive_sorted = sorted(
        name
        for name in analyses
        if name not in batch_set and analyses[name].error is None
    )

    return DependencyReport(
        roots=roots,
        templates=batch_sorted,
        transitive_templates=transitive_sorted,
        analyses=analyses,
        references=references,
        edges=edges,
        cycles=cycles,
        cycle_details=cycle_details,
        shared_dependencies=shared_dependencies,
        missing=missing,
        errors=errors,
        follow_transitive=follow_transitive,
    )


#: Verb-named alias for :func:`build_dependency_report`.
dependency_report = build_dependency_report

#: Explicit batch alias for :func:`build_dependency_report`.
batch_dependency_report = build_dependency_report

#: Graph-oriented alias for :func:`build_dependency_report`.
build_dependency_graph = build_dependency_report

#: Alternative class name for :class:`TemplateReference`.
TemplateDependency = TemplateReference

#: AST-level single-template analysis alias.  Call it with the AST returned
#: by :meth:`Environment.parse`; it returns structured reference records.
find_template_dependencies = collect_template_references

#: Name-level single-template analysis alias.
get_template_dependencies = analyze_template

#: Additional report-builder naming aliases.
generate_dependency_report = build_dependency_report
analyze_dependency_report = build_dependency_report
report_dependencies = build_dependency_report
