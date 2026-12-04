"""Functions that expose information about templates that might be
interesting for introspection.
"""

import typing as t

from . import nodes
from .compiler import CodeGenerator
from .compiler import Frame
from .dependencies import analyze_dependency_report as analyze_dependency_report
from .dependencies import analyze_template as analyze_template
from .dependencies import analyze_template_references as analyze_template_references
from .dependencies import batch_dependency_report as batch_dependency_report
from .dependencies import build_dependency_graph as build_dependency_graph
from .dependencies import build_dependency_report as build_dependency_report
from .dependencies import collect_template_references as collect_template_references
from .dependencies import dependency_report as dependency_report
from .dependencies import DependencyAnalysisError as DependencyAnalysisError
from .dependencies import DependencyCycle as DependencyCycle
from .dependencies import DependencyEdge as DependencyEdge
from .dependencies import DependencyGraph as DependencyGraph
from .dependencies import DependencyReport as DependencyReport
from .dependencies import DETERMINISTIC as DETERMINISTIC
from .dependencies import DYNAMIC as DYNAMIC
from .dependencies import enumerate_cycles as enumerate_cycles
from .dependencies import EXTENDS as EXTENDS
from .dependencies import find_template_dependencies as find_template_dependencies
from .dependencies import FROM_IMPORT as FROM_IMPORT
from .dependencies import generate_dependency_report as generate_dependency_report
from .dependencies import get_template_dependencies as get_template_dependencies
from .dependencies import IMPORT as IMPORT
from .dependencies import INCLUDE as INCLUDE
from .dependencies import iter_template_references as iter_template_references
from .dependencies import report_dependencies as report_dependencies
from .dependencies import SharedDependency as SharedDependency
from .dependencies import TemplateAnalysis as TemplateAnalysis
from .dependencies import TemplateDependency as TemplateDependency
from .dependencies import TemplateReference as TemplateReference

if t.TYPE_CHECKING:
    from .environment import Environment


class TrackingCodeGenerator(CodeGenerator):
    """We abuse the code generator for introspection."""

    def __init__(self, environment: "Environment") -> None:
        super().__init__(environment, "<introspection>", "<introspection>")
        self.undeclared_identifiers: set[str] = set()

    def write(self, x: str) -> None:
        """Don't write."""

    def enter_frame(self, frame: Frame) -> None:
        """Remember all undeclared identifiers."""
        super().enter_frame(frame)

        for _, (action, param) in frame.symbols.loads.items():
            if action == "resolve" and param not in self.environment.globals:
                self.undeclared_identifiers.add(param)


def find_undeclared_variables(ast: nodes.Template) -> set[str]:
    """Returns a set of all variables in the AST that will be looked up from
    the context at runtime.  Because at compile time it's not known which
    variables will be used depending on the path the execution takes at
    runtime, all variables are returned.

    >>> from jinja2 import Environment, meta
    >>> env = Environment()
    >>> ast = env.parse('{% set foo = 42 %}{{ bar + foo }}')
    >>> meta.find_undeclared_variables(ast) == {'bar'}
    True

    .. admonition:: Implementation

       Internally the code generator is used for finding undeclared variables.
       This is good to know because the code generator might raise a
       :exc:`TemplateAssertionError` during compilation and as a matter of
       fact this function can currently raise that exception as well.
    """
    codegen = TrackingCodeGenerator(ast.environment)  # type: ignore
    codegen.visit(ast)
    return codegen.undeclared_identifiers


_ref_types = (nodes.Extends, nodes.FromImport, nodes.Import, nodes.Include)
_RefType = nodes.Extends | nodes.FromImport | nodes.Import | nodes.Include


def find_referenced_templates(ast: nodes.Template) -> t.Iterator[str | None]:
    """Finds all the referenced templates from the AST.  This will return an
    iterator over all the hardcoded template extensions, inclusions and
    imports.  If dynamic inheritance or inclusion is used, `None` will be
    yielded.

    >>> from jinja2 import Environment, meta
    >>> env = Environment()
    >>> ast = env.parse('{% extends "layout.html" %}{% include helper %}')
    >>> list(meta.find_referenced_templates(ast))
    ['layout.html', None]

    This function is useful for dependency tracking.  For example if you want
    to rebuild parts of the website after a layout template has changed.

    The structured counterpart of this iterator is
    :func:`collect_template_references`, which additionally reports the
    statement kind, source location and dynamic-name expression.  The
    iterator here is a compatibility view over that collector and keeps the
    original ``str | None`` yield semantics.
    """
    for reference in iter_template_references(ast):
        yield reference.target
