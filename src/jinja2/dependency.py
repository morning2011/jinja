"""Compatibility alias for :mod:`jinja2.dependencies`.

The batch template dependency report API lives in
:mod:`jinja2.dependencies` and is also available from :mod:`jinja2.meta`
and the top-level :mod:`jinja2` package.  This module exists so that
``from jinja2.dependency import ...`` (singular) keeps working.
"""

from __future__ import annotations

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
from .dependencies import RELATION_KINDS as RELATION_KINDS
from .dependencies import report_dependencies as report_dependencies
from .dependencies import SharedDependency as SharedDependency
from .dependencies import TemplateAnalysis as TemplateAnalysis
from .dependencies import TemplateDependency as TemplateDependency
from .dependencies import TemplateReference as TemplateReference

__all__ = [
    "INCLUDE",
    "EXTENDS",
    "IMPORT",
    "FROM_IMPORT",
    "RELATION_KINDS",
    "DETERMINISTIC",
    "DYNAMIC",
    "TemplateReference",
    "TemplateDependency",
    "DependencyEdge",
    "DependencyCycle",
    "SharedDependency",
    "DependencyAnalysisError",
    "TemplateAnalysis",
    "DependencyReport",
    "DependencyGraph",
    "collect_template_references",
    "iter_template_references",
    "analyze_template_references",
    "find_template_dependencies",
    "analyze_template",
    "get_template_dependencies",
    "build_dependency_report",
    "dependency_report",
    "batch_dependency_report",
    "build_dependency_graph",
    "generate_dependency_report",
    "analyze_dependency_report",
    "report_dependencies",
    "enumerate_cycles",
]
