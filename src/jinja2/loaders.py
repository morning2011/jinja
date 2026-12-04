"""API and implementations for loading templates from different data
sources.
"""

from __future__ import annotations

import contextvars
import importlib.util
import os
import posixpath
import sys
import typing as t
import weakref
import zipimport
from collections import abc
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha1
from importlib import import_module
from types import ModuleType

from .exceptions import TemplateNotFound
from .utils import internalcode

if t.TYPE_CHECKING:
    from .environment import Environment
    from .environment import Template


def split_template_path(template: str) -> list[str]:
    """Split a path into segments and perform a sanity check.  If it detects
    '..' in the path it will raise a `TemplateNotFound` error.
    """
    pieces = []
    for piece in template.split("/"):
        if (
            os.sep in piece
            or (os.path.altsep and os.path.altsep in piece)
            or piece == os.path.pardir
        ):
            raise TemplateNotFound(template)
        elif piece and piece != ".":
            pieces.append(piece)
    return pieces


# ---------------------------------------------------------------------------
# Optional loading diagnostics
# ---------------------------------------------------------------------------

#: The diagnostics recorder active in the current context.  Using a
#: context variable lets nested composite loaders (for example a
#: :class:`PrefixLoader` inside a :class:`ChoiceLoader`) share one ordered
#: report without changing the signature of the historical
#: ``get_source(environment, template)`` / ``load(...)`` contract.
_diagnostics_var: ContextVar[LoadDiagnostics | None] = ContextVar(
    "jinja2_loader_diagnostics", default=None
)

#: Nesting depth of instrumented composite lookups.  A plain leaf loader's
#: :meth:`BaseLoader.load` only records a root attempt when this is ``0``,
#: so a leaf invoked by a composite does not get a duplicate record while
#: the composite still records its own child attempt.
_diagnostics_depth_var: ContextVar[int] = ContextVar(
    "jinja2_loader_diagnostics_depth", default=0
)


class LoadAttempt:
    """One ordered attempt to resolve a template through a loader.

    A record is created for every loader a composite loader consults, in
    the order the consultation happens.  When a :class:`PrefixLoader`
    rewrites a logical name such as ``"app/index.html"`` into the local
    name ``"index.html"`` for its child loader, :attr:`name` holds the
    rewritten lookup name while :attr:`requested_name` keeps the name the
    enclosing loader used.

    .. versionadded:: 3.2
    """

    def __init__(
        self,
        loader: BaseLoader,
        name: str,
        *,
        index: int = 0,
        depth: int = 0,
        requested_name: str | None = None,
    ) -> None:
        #: The loader that was consulted.
        self.loader: BaseLoader = loader
        #: The template name passed to ``loader`` (prefix rewritten).
        self.name: str = name
        #: Position of this attempt in :attr:`LoadDiagnostics.attempts`.
        self.index: int = index
        #: Composite nesting depth (``0`` for a top-level composite child).
        self.depth: int = depth
        #: The name requested by the enclosing composite before any
        #: rewriting, or ``None`` when there was no rewriting.
        self.requested_name: str | None = requested_name
        #: Whether the loader returned a template source.
        self.found: bool = False
        #: Source text returned by the loader, when available.
        self.source: str | None = None
        #: Filename returned by the loader, when available.
        self.filename: str | None = None
        #: Reload check callable returned by the loader, when available.
        self.uptodate: t.Callable[[], bool] | None = None
        #: The :class:`TemplateNotFound` raised by the loader on a miss.
        self.error: TemplateNotFound | None = None

    @property
    def status(self) -> str:
        """``"found"`` when the loader supplied a source, else ``"not_found"``."""
        return "found" if self.found else "not_found"

    @property
    def outcome(self) -> str:
        """Alias for :attr:`status`."""
        return self.status

    @property
    def success(self) -> bool:
        """Alias for :attr:`found`."""
        return self.found

    @property
    def ok(self) -> bool:
        """Alias for :attr:`found`."""
        return self.found

    @property
    def hit(self) -> bool:
        """Alias for :attr:`found`."""
        return self.found

    @property
    def template(self) -> str:
        """Alias for :attr:`name`."""
        return self.name

    @property
    def original_name(self) -> str | None:
        """Alias for :attr:`requested_name`."""
        return self.requested_name

    @property
    def loader_name(self) -> str:
        """The class name of :attr:`loader`."""
        return type(self.loader).__name__

    @property
    def exception(self) -> TemplateNotFound | None:
        """Alias for :attr:`error`."""
        return self.error

    def __repr__(self) -> str:
        outcome = "found" if self.found else "not_found"
        return (
            f"<LoadAttempt #{self.index} {type(self.loader).__name__}"
            f" {self.name!r} {outcome}>"
        )


class LoadDiagnostics:
    """Ordered diagnostics for a single template load.

    Create an instance and pass it as ``diagnostics=`` to
    :meth:`Environment.get_template`, :meth:`Environment.select_template`,
    :meth:`ChoiceLoader.get_source`, :meth:`ChoiceLoader.load`,
    :meth:`PrefixLoader.get_source` or :meth:`PrefixLoader.load`, or use
    :func:`diagnose_load` as a context manager::

        diagnostics = LoadDiagnostics()
        try:
            template = env.get_template("index.html", diagnostics=diagnostics)
        except TemplateNotFound:
            pass

        for attempt in diagnostics.attempts:
            ...
        diagnostics.found
        diagnostics.loader
        diagnostics.source

    Diagnostics are opt-in.  When no recorder is supplied the loaders take
    their original code paths and return exactly the same results and
    raise exactly the same exceptions as without the feature.

    .. versionadded:: 3.2
    """

    def __init__(self, template: str | None = None) -> None:
        #: The original top-level template name.
        self.template: str | None = template
        #: The ordered lookup attempts, in chronological order.
        self.attempts: list[LoadAttempt] = []
        #: Whether the load ultimately resolved a template.
        self.found: bool = False
        #: Whether the result was served from the environment cache.
        self.cached: bool = False
        #: The concrete loader that supplied the final source.
        self.loader: BaseLoader | None = None
        #: The name used with :attr:`loader` (prefix rewritten if any).
        self.name: str | None = None
        #: The final template source text (source-lookup path only).
        self.source: str | None = None
        #: The final source filename.
        self.filename: str | None = None
        #: The final reload-check callable.
        self.uptodate: t.Callable[[], bool] | None = None
        #: The terminal :class:`TemplateNotFound` when the load failed.
        self.error: TemplateNotFound | None = None
        #: The loaded :class:`Template` on the ``load`` path, if any.
        self.loaded_template: Template | None = None
        self._winner_depth = -1
        self._token: contextvars.Token[LoadDiagnostics | None] | None = None

    # -- context manager support -----------------------------------------

    def __enter__(self) -> LoadDiagnostics:
        self._token = _diagnostics_var.set(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: t.Any,
    ) -> None:
        if self._token is not None:
            _diagnostics_var.reset(self._token)
            self._token = None

    # -- recording helpers used by the loaders ---------------------------

    def add_attempt(
        self,
        loader: BaseLoader,
        name: str,
        *,
        depth: int = 0,
        requested_name: str | None = None,
    ) -> LoadAttempt:
        """Append a new pending attempt and return it."""
        attempt = LoadAttempt(
            loader,
            name,
            index=len(self.attempts),
            depth=depth,
            requested_name=requested_name,
        )
        self.attempts.append(attempt)
        return attempt

    def record_found(
        self,
        attempt: LoadAttempt,
        result: tuple[str, str | None, t.Callable[[], bool] | None] | Template,
    ) -> None:
        """Record a successful lookup.

        ``result`` is either the ``(source, filename, uptodate)`` tuple
        returned by :meth:`BaseLoader.get_source` or a
        :class:`~jinja2.environment.Template` returned by
        :meth:`BaseLoader.load`.
        """
        attempt.found = True

        if isinstance(result, tuple):
            source, filename, uptodate = result
            attempt.source = source
            attempt.filename = filename
            attempt.uptodate = uptodate
            template = None
        else:
            template = result
            attempt.filename = template.filename
            source = None
            filename = template.filename
            uptodate = getattr(template, "_uptodate", None)

        if template is not None:
            self.loaded_template = template

        # The deepest successful attempt is the concrete source provider
        # (for example the leaf loader behind a PrefixLoader inside a
        # ChoiceLoader); shallower composite attempts only wrap it.
        if not self.found or attempt.depth >= self._winner_depth:
            self.found = True
            self.loader = attempt.loader
            self.name = attempt.name
            self.source = source
            self.filename = filename
            self.uptodate = uptodate
            self._winner_depth = attempt.depth

    def record_missing(self, attempt: LoadAttempt, error: TemplateNotFound) -> None:
        """Record a failed lookup."""
        attempt.found = False
        attempt.error = error

    def record_terminal_error(self, error: TemplateNotFound) -> None:
        """Record the exception that terminates the whole load."""
        self.error = error

    def mark_cached(self, loader: BaseLoader, name: str, template: Template) -> None:
        """Record a template served from the environment cache."""
        self.cached = True
        self.found = True
        self.loader = loader
        self.name = name
        self.filename = template.filename
        self.loaded_template = template

    def mark_loaded(
        self, loader: BaseLoader, name: str, template: Template
    ) -> Template:
        """Finalize a top-level ``load`` call that no instrumented
        composite recorded itself (for example a third-party loader)."""
        self.loaded_template = template
        if not self.found:
            self.found = True
            self.loader = loader
            self.name = name
            self.filename = template.filename
        return template

    @property
    def records(self) -> list[LoadAttempt]:
        """Alias for :attr:`attempts`."""
        return self.attempts

    @property
    def source_info(
        self,
    ) -> tuple[str | None, str | None, t.Callable[[], bool] | None] | None:
        """The final ``(source, filename, uptodate)`` tuple, if known."""
        if not self.found:
            return None
        return (self.source, self.filename, self.uptodate)

    def summary(self) -> str:
        """Return a human-readable, ordered description of the attempts."""
        state = "found" if self.found else "no source"
        lines = [
            f"Template load diagnostics for {self.template!r}: "
            f"{len(self.attempts)} attempt(s), {state}"
        ]
        for attempt in self.attempts:
            if attempt.found:
                location = attempt.filename or "<source>"
                lines.append(
                    f"  #{attempt.index} {attempt.loader_name}"
                    f"({attempt.name!r}) -> found at {location}"
                )
            else:
                lines.append(
                    f"  #{attempt.index} {attempt.loader_name}"
                    f"({attempt.name!r}) -> not found"
                )
        return "\n".join(lines)

    def __bool__(self) -> bool:
        return self.found

    def __repr__(self) -> str:
        return (
            f"<LoadDiagnostics template={self.template!r}"
            f" attempts={len(self.attempts)} found={self.found}>"
        )


# Common alternative names for the diagnostics report and attempt record.
LoaderDiagnostics = LoadDiagnostics
LoadTrace = LoadDiagnostics
LoaderTrace = LoadDiagnostics
TemplateLoadDiagnostics = LoadDiagnostics
Diagnostics = LoadDiagnostics

LoaderAttempt = LoadAttempt
LoadAttemptRecord = LoadAttempt
AttemptRecord = LoadAttempt
Attempt = LoadAttempt


@contextmanager
def diagnose_load(
    template: str | None = None,
) -> t.Iterator[LoadDiagnostics]:
    """Collect :class:`LoadDiagnostics` for the loader calls inside the
    ``with`` block.

    .. code-block:: python

        with diagnose_load("index.html") as diagnostics:
            try:
                template = env.get_template("index.html")
            except TemplateNotFound:
                pass

        print(diagnostics.summary())

    The same recorder is shared by nested composite loaders.  Exceptions
    are not swallowed; the original :class:`TemplateNotFound` propagates
    unchanged.

    .. versionadded:: 3.2
    """
    diagnostics = LoadDiagnostics(template)
    with diagnostics:
        yield diagnostics


#: Alias for :func:`diagnose_load`.
load_diagnostics = diagnose_load


def _resolve_diagnostics(
    diagnostics: LoadDiagnostics | None,
    trace: LoadDiagnostics | None = None,
) -> LoadDiagnostics | None:
    """Return an explicitly passed recorder, a ``trace=`` alias, or the
    recorder active in the current context."""
    if diagnostics is not None:
        return diagnostics
    if trace is not None:
        return trace
    return _diagnostics_var.get()


@contextmanager
def _diagnostic_scope(
    diagnostics: LoadDiagnostics | None,
    *,
    bump_depth: bool = True,
) -> t.Iterator[LoadDiagnostics | None]:
    """Activate ``diagnostics`` for the duration of a loader lookup.

    When ``bump_depth`` is true the nested composite depth counter is
    incremented so root leaf recording in :meth:`BaseLoader.load` is
    suppressed for loader calls made by a composite loop.
    """
    if diagnostics is None:
        yield None
        return

    token = _diagnostics_var.set(diagnostics)
    depth_token: contextvars.Token[int] | None = None
    if bump_depth:
        depth_token = _diagnostics_depth_var.set(_diagnostics_depth_var.get() + 1)
    try:
        yield diagnostics
    finally:
        if depth_token is not None:
            _diagnostics_depth_var.reset(depth_token)
        _diagnostics_var.reset(token)


class BaseLoader:
    """Baseclass for all loaders.  Subclass this and override `get_source` to
    implement a custom loading mechanism.  The environment provides a
    `get_template` method that calls the loader's `load` method to get the
    :class:`Template` object.

    A very basic example for a loader that looks up templates on the file
    system could look like this::

        from jinja2 import BaseLoader, TemplateNotFound
        from os.path import join, exists, getmtime

        class MyLoader(BaseLoader):

            def __init__(self, path):
                self.path = path

            def get_source(self, environment, template):
                path = join(self.path, template)
                if not exists(path):
                    raise TemplateNotFound(template)
                mtime = getmtime(path)
                with open(path) as f:
                    source = f.read()
                return source, path, lambda: mtime == getmtime(path)
    """

    #: if set to `False` it indicates that the loader cannot provide access
    #: to the source of templates.
    #:
    #: .. versionadded:: 2.4
    has_source_access = True

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, str | None, t.Callable[[], bool] | None]:
        """Get the template source, filename and reload helper for a template.
        It's passed the environment and template name and has to return a
        tuple in the form ``(source, filename, uptodate)`` or raise a
        `TemplateNotFound` error if it can't locate the template.

        The source part of the returned tuple must be the source of the
        template as a string. The filename should be the name of the
        file on the filesystem if it was loaded from there, otherwise
        ``None``. The filename is used by Python for the tracebacks
        if no loader extension is used.

        The last item in the tuple is the `uptodate` function.  If auto
        reloading is enabled it's always called to check if the template
        changed.  No arguments are passed so the function must store the
        old state somewhere (for example in a closure).  If it returns `False`
        the template will be reloaded.
        """
        if not self.has_source_access:
            raise RuntimeError(
                f"{type(self).__name__} cannot provide access to the source"
            )
        raise TemplateNotFound(template)

    def list_templates(self) -> list[str]:
        """Iterates over all templates.  If the loader does not support that
        it should raise a :exc:`TypeError` which is the default behavior.
        """
        raise TypeError("this loader cannot iterate over all templates")

    @internalcode
    def load(
        self,
        environment: Environment,
        name: str,
        globals: t.MutableMapping[str, t.Any] | None = None,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> Template:
        """Loads a template.  This method looks up the template in the cache
        or loads one by calling :meth:`get_source`.  Subclasses should not
        override this method as loaders working on collections of other
        loaders (such as :class:`PrefixLoader` or :class:`ChoiceLoader`)
        will not call this method but `get_source` directly.

        The optional ``diagnostics`` (or ``trace``) recorder is populated
        with the root lookup attempt when this loader is the top-level
        loader.  When called by an instrumented composite loader the
        composite records the attempt itself, so no duplicate record is
        created.
        """
        code = None
        if globals is None:
            globals = {}

        diag = _resolve_diagnostics(diagnostics, trace)
        record_root = diag is not None and _diagnostics_depth_var.get() == 0
        root_attempt = (
            diag.add_attempt(self, name) if record_root and diag is not None else None
        )

        # first we try to get the source for this template together
        # with the filename and the uptodate function.
        try:
            source, filename, uptodate = self.get_source(environment, name)
        except TemplateNotFound as e:
            if root_attempt is not None and diag is not None:
                diag.record_missing(root_attempt, e)
                if diag.error is None:
                    diag.record_terminal_error(e)
            raise

        if root_attempt is not None and diag is not None:
            diag.record_found(root_attempt, (source, filename, uptodate))

        # try to load the code from the bytecode cache if there is a
        # bytecode cache configured.
        bcc = environment.bytecode_cache
        if bcc is not None:
            bucket = bcc.get_bucket(environment, name, filename, source)
            code = bucket.code

        # if we don't have code so far (not cached, no longer up to
        # date) etc. we compile the template
        if code is None:
            code = environment.compile(source, name, filename)

        # if the bytecode cache is available and the bucket doesn't
        # have a code so far, we give the bucket the new code and put
        # it back to the bytecode cache.
        if bcc is not None and bucket.code is None:
            bucket.code = code
            bcc.set_bucket(bucket)

        return environment.template_class.from_code(
            environment, code, globals, uptodate
        )

    def get_source_with_diagnostics(
        self, environment: Environment, template: str
    ) -> LoadDiagnostics:
        """Resolve ``template`` with :meth:`get_source` and return a
        :class:`LoadDiagnostics` report containing the ordered attempts
        and the final source.

        This works for any loader.  Composite loaders such as
        :class:`ChoiceLoader` and :class:`PrefixLoader` contribute their
        detailed per-loader attempts; a plain leaf loader gets a single
        root attempt.  If the template cannot be found the original
        :class:`TemplateNotFound` is raised; the report is available by
        passing a recorder explicitly instead of using this wrapper.
        """
        diagnostics = LoadDiagnostics(template)
        with diagnostics:
            try:
                result = self.get_source(environment, template)
            except TemplateNotFound as e:
                if not diagnostics.attempts:
                    attempt = diagnostics.add_attempt(self, template)
                    diagnostics.record_missing(attempt, e)
                diagnostics.record_terminal_error(e)
                raise

        if not diagnostics.attempts:
            attempt = diagnostics.add_attempt(self, template)
            diagnostics.record_found(attempt, result)

        diagnostics.template = template
        diagnostics.found = True
        diagnostics.source, diagnostics.filename, diagnostics.uptodate = result
        return diagnostics

    #: Alias for :meth:`get_source_with_diagnostics`.
    diagnose = get_source_with_diagnostics

    def load_with_diagnostics(
        self,
        environment: Environment,
        name: str,
        globals: t.MutableMapping[str, t.Any] | None = None,
    ) -> LoadDiagnostics:
        """Load a template through :meth:`load` and return a
        :class:`LoadDiagnostics` report.

        The loaded :class:`~jinja2.environment.Template` is available as
        ``diagnostics.loaded_template``.  If loading fails the original
        :class:`TemplateNotFound` propagates; pass a recorder to
        :meth:`load` or use :func:`diagnose_load` to inspect the attempts
        on failure as well.
        """
        diagnostics = LoadDiagnostics(name)
        with diagnostics:
            try:
                template = self.load(environment, name, globals)
            except TemplateNotFound as e:
                if not diagnostics.attempts:
                    attempt = diagnostics.add_attempt(self, name)
                    diagnostics.record_missing(attempt, e)
                diagnostics.record_terminal_error(e)
                raise

        diagnostics.mark_loaded(self, name, template)
        return diagnostics

    #: Alias for :meth:`load_with_diagnostics`.
    get_load_diagnostics = load_with_diagnostics


class FileSystemLoader(BaseLoader):
    """Load templates from a directory in the file system.

    The path can be relative or absolute. Relative paths are relative to
    the current working directory.

    .. code-block:: python

        loader = FileSystemLoader("templates")

    A list of paths can be given. The directories will be searched in
    order, stopping at the first matching template.

    .. code-block:: python

        loader = FileSystemLoader(["/override/templates", "/default/templates"])

    :param searchpath: A path, or list of paths, to the directory that
        contains the templates.
    :param encoding: Use this encoding to read the text from template
        files.
    :param followlinks: Follow symbolic links in the path.

    .. versionchanged:: 2.8
        Added the ``followlinks`` parameter.
    """

    def __init__(
        self,
        searchpath: str | os.PathLike[str] | t.Sequence[str | os.PathLike[str]],
        encoding: str = "utf-8",
        followlinks: bool = False,
    ) -> None:
        if not isinstance(searchpath, abc.Iterable) or isinstance(searchpath, str):
            searchpath = [searchpath]

        self.searchpath = [os.fspath(p) for p in searchpath]
        self.encoding = encoding
        self.followlinks = followlinks

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, str, t.Callable[[], bool]]:
        pieces = split_template_path(template)

        for searchpath in self.searchpath:
            # Use posixpath even on Windows to avoid "drive:" or UNC
            # segments breaking out of the search directory.
            filename = posixpath.join(searchpath, *pieces)

            if os.path.isfile(filename):
                break
        else:
            plural = "path" if len(self.searchpath) == 1 else "paths"
            paths_str = ", ".join(repr(p) for p in self.searchpath)
            raise TemplateNotFound(
                template,
                f"{template!r} not found in search {plural}: {paths_str}",
            )

        with open(filename, encoding=self.encoding) as f:
            contents = f.read()

        mtime = os.path.getmtime(filename)

        def uptodate() -> bool:
            try:
                return os.path.getmtime(filename) == mtime
            except OSError:
                return False

        # Use normpath to convert Windows altsep to sep.
        return contents, os.path.normpath(filename), uptodate

    def list_templates(self) -> list[str]:
        found = set()
        for searchpath in self.searchpath:
            walk_dir = os.walk(searchpath, followlinks=self.followlinks)
            for dirpath, _, filenames in walk_dir:
                for filename in filenames:
                    template = (
                        os.path.join(dirpath, filename)[len(searchpath) :]
                        .strip(os.sep)
                        .replace(os.sep, "/")
                    )
                    if template[:2] == "./":
                        template = template[2:]
                    if template not in found:
                        found.add(template)
        return sorted(found)


if sys.version_info >= (3, 13):

    def _get_zipimporter_files(z: t.Any) -> dict[str, object]:
        try:
            get_files = z._get_files
        except AttributeError as e:
            raise TypeError(
                "This zip import does not have the required metadata to list templates."
            ) from e
        return get_files()

else:

    def _get_zipimporter_files(z: t.Any) -> dict[str, object]:
        try:
            files = z._files
        except AttributeError as e:
            raise TypeError(
                "This zip import does not have the required metadata to list templates."
            ) from e
        return files  # type: ignore[no-any-return]


class PackageLoader(BaseLoader):
    """Load templates from a directory in a Python package.

    :param package_name: Import name of the package that contains the
        template directory.
    :param package_path: Directory within the imported package that
        contains the templates.
    :param encoding: Encoding of template files.

    The following example looks up templates in the ``pages`` directory
    within the ``project.ui`` package.

    .. code-block:: python

        loader = PackageLoader("project.ui", "pages")

    Only packages installed as directories (standard pip behavior) or
    zip/egg files (less common) are supported. The Python API for
    introspecting data in packages is too limited to support other
    installation methods the way this loader requires.

    There is limited support for :pep:`420` namespace packages. The
    template directory is assumed to only be in one namespace
    contributor. Zip files contributing to a namespace are not
    supported.

    .. versionchanged:: 3.0
        No longer uses ``setuptools`` as a dependency.

    .. versionchanged:: 3.0
        Limited PEP 420 namespace package support.
    """

    def __init__(
        self,
        package_name: str,
        package_path: str = "templates",
        encoding: str = "utf-8",
    ) -> None:
        package_path = os.path.normpath(package_path).rstrip(os.sep)

        # normpath preserves ".", which isn't valid in zip paths.
        if package_path == os.path.curdir:
            package_path = ""
        elif package_path[:2] == os.path.curdir + os.sep:
            package_path = package_path[2:]

        self.package_path = package_path
        self.package_name = package_name
        self.encoding = encoding

        # Make sure the package exists. This also makes namespace
        # packages work, otherwise get_loader returns None.
        import_module(package_name)
        spec = importlib.util.find_spec(package_name)
        assert spec is not None, "An import spec was not found for the package."
        loader = spec.loader
        assert loader is not None, "A loader was not found for the package."
        self._loader = loader
        self._archive = None

        if isinstance(loader, zipimport.zipimporter):
            self._archive = loader.archive
            pkgdir = next(iter(spec.submodule_search_locations))  # type: ignore
            template_root = os.path.join(pkgdir, package_path).rstrip(os.sep)
        else:
            roots: list[str] = []

            # One element for regular packages, multiple for namespace
            # packages, or None for single module file.
            if spec.submodule_search_locations:
                roots.extend(spec.submodule_search_locations)
            # A single module file, use the parent directory instead.
            elif spec.origin is not None:
                roots.append(os.path.dirname(spec.origin))

            if not roots:
                raise ValueError(
                    f"The {package_name!r} package was not installed in a"
                    " way that PackageLoader understands."
                )

            for root in roots:
                root = os.path.join(root, package_path)

                if os.path.isdir(root):
                    template_root = root
                    break
            else:
                raise ValueError(
                    f"PackageLoader could not find a {package_path!r} directory"
                    f" in the {package_name!r} package."
                )

        self._template_root = template_root

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, str, t.Callable[[], bool] | None]:
        # Use posixpath even on Windows to avoid "drive:" or UNC
        # segments breaking out of the search directory. Use normpath to
        # convert Windows altsep to sep.
        p = os.path.normpath(
            posixpath.join(self._template_root, *split_template_path(template))
        )
        up_to_date: t.Callable[[], bool] | None

        if self._archive is None:
            # Package is a directory.
            if not os.path.isfile(p):
                raise TemplateNotFound(template)

            with open(p, "rb") as f:
                source = f.read()

            mtime = os.path.getmtime(p)

            def up_to_date() -> bool:
                return os.path.isfile(p) and os.path.getmtime(p) == mtime

        else:
            # Package is a zip file.
            try:
                source = self._loader.get_data(p)  # type: ignore
            except OSError as e:
                raise TemplateNotFound(template) from e

            # Could use the zip's mtime for all template mtimes, but
            # would need to safely reload the module if it's out of
            # date, so just report it as always current.
            up_to_date = None

        return source.decode(self.encoding), p, up_to_date

    def list_templates(self) -> list[str]:
        results: list[str] = []

        if self._archive is None:
            # Package is a directory.
            offset = len(self._template_root)

            for dirpath, _, filenames in os.walk(self._template_root):
                dirpath = dirpath[offset:].lstrip(os.sep)
                results.extend(
                    os.path.join(dirpath, name).replace(os.sep, "/")
                    for name in filenames
                )
        else:
            files = _get_zipimporter_files(self._loader)

            # Package is a zip file.
            prefix = self._template_root[len(self._archive) :].lstrip(os.sep) + os.sep
            offset = len(prefix)

            for name in files:
                # Find names under the templates directory that aren't directories.
                if name.startswith(prefix) and name[-1] != os.sep:
                    results.append(name[offset:].replace(os.sep, "/"))

        results.sort()
        return results


class DictLoader(BaseLoader):
    """Loads a template from a Python dict mapping template names to
    template source.  This loader is useful for unittesting:

    >>> loader = DictLoader({'index.html': 'source here'})

    Because auto reloading is rarely useful this is disabled by default.
    """

    def __init__(self, mapping: t.Mapping[str, str]) -> None:
        self.mapping = mapping

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, None, t.Callable[[], bool]]:
        if template in self.mapping:
            source = self.mapping[template]
            return source, None, lambda: source == self.mapping.get(template)
        raise TemplateNotFound(template)

    def list_templates(self) -> list[str]:
        return sorted(self.mapping)


class FunctionLoader(BaseLoader):
    """A loader that is passed a function which does the loading.  The
    function receives the name of the template and has to return either
    a string with the template source, a tuple in the form ``(source,
    filename, uptodatefunc)`` or `None` if the template does not exist.

    >>> def load_template(name):
    ...     if name == 'index.html':
    ...         return '...'
    ...
    >>> loader = FunctionLoader(load_template)

    The `uptodatefunc` is a function that is called if autoreload is enabled
    and has to return `True` if the template is still up to date.  For more
    details have a look at :meth:`BaseLoader.get_source` which has the same
    return value.
    """

    def __init__(
        self,
        load_func: t.Callable[
            [str],
            str | tuple[str, str | None, t.Callable[[], bool] | None] | None,
        ],
    ) -> None:
        self.load_func = load_func

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, str | None, t.Callable[[], bool] | None]:
        rv = self.load_func(template)

        if rv is None:
            raise TemplateNotFound(template)

        if isinstance(rv, str):
            return rv, None, None

        return rv


class PrefixLoader(BaseLoader):
    """A loader that is passed a dict of loaders where each loader is bound
    to a prefix.  The prefix is delimited from the template by a slash per
    default, which can be changed by setting the `delimiter` argument to
    something else::

        loader = PrefixLoader({
            'app1':     PackageLoader('mypackage.app1'),
            'app2':     PackageLoader('mypackage.app2')
        })

    By loading ``'app1/index.html'`` the file from the app1 package is loaded,
    by loading ``'app2/index.html'`` the file from the second.
    """

    def __init__(
        self, mapping: t.Mapping[str, BaseLoader], delimiter: str = "/"
    ) -> None:
        self.mapping = mapping
        self.delimiter = delimiter

    def get_loader(self, template: str) -> tuple[BaseLoader, str]:
        try:
            prefix, name = template.split(self.delimiter, 1)
            loader = self.mapping[prefix]
        except (ValueError, KeyError) as e:
            raise TemplateNotFound(template) from e
        return loader, name

    def get_source(
        self,
        environment: Environment,
        template: str,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> tuple[str, str | None, t.Callable[[], bool] | None]:
        diag = _resolve_diagnostics(diagnostics, trace)
        depth = _diagnostics_depth_var.get()

        if diag is None:
            loader, name = self.get_loader(template)
            try:
                return loader.get_source(environment, name)
            except TemplateNotFound as e:
                # re-raise the exception with the correct filename here.
                # (the one that includes the prefix)
                raise TemplateNotFound(template) from e

        if diag.template is None:
            diag.template = template

        with _diagnostic_scope(diag):
            try:
                loader, name = self.get_loader(template)
            except TemplateNotFound as e:
                # The prefix could not be routed to a child loader.
                attempt = diag.add_attempt(self, template, depth=depth)
                diag.record_missing(attempt, e)
                diag.record_terminal_error(e)
                raise

            # ``name`` is the logical name with the prefix removed; the
            # child loader performs its lookup under that rewritten name.
            attempt = diag.add_attempt(
                loader, name, depth=depth, requested_name=template
            )
            try:
                result = loader.get_source(environment, name)
            except TemplateNotFound as e:
                diag.record_missing(attempt, e)
                # re-raise the exception with the correct filename here.
                # (the one that includes the prefix)
                error = TemplateNotFound(template)
                diag.record_terminal_error(error)
                raise error from e

            diag.record_found(attempt, result)
            return result

    @internalcode
    def load(
        self,
        environment: Environment,
        name: str,
        globals: t.MutableMapping[str, t.Any] | None = None,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> Template:
        diag = _resolve_diagnostics(diagnostics, trace)
        depth = _diagnostics_depth_var.get()

        if diag is None:
            loader, local_name = self.get_loader(name)
            try:
                return loader.load(environment, local_name, globals)
            except TemplateNotFound as e:
                # re-raise the exception with the correct filename here.
                # (the one that includes the prefix)
                raise TemplateNotFound(name) from e

        if diag.template is None:
            diag.template = name

        with _diagnostic_scope(diag):
            try:
                loader, local_name = self.get_loader(name)
            except TemplateNotFound as e:
                attempt = diag.add_attempt(self, name, depth=depth)
                diag.record_missing(attempt, e)
                diag.record_terminal_error(e)
                raise

            attempt = diag.add_attempt(
                loader, local_name, depth=depth, requested_name=name
            )
            try:
                template = loader.load(environment, local_name, globals)
            except TemplateNotFound as e:
                diag.record_missing(attempt, e)
                # re-raise the exception with the correct filename here.
                # (the one that includes the prefix)
                error = TemplateNotFound(name)
                diag.record_terminal_error(error)
                raise error from e

            diag.record_found(attempt, template)
            return template

    def list_templates(self) -> list[str]:
        result = []
        for prefix, loader in self.mapping.items():
            for template in loader.list_templates():
                result.append(prefix + self.delimiter + template)
        return result


class ChoiceLoader(BaseLoader):
    """This loader works like the `PrefixLoader` just that no prefix is
    specified.  If a template could not be found by one loader the next one
    is tried.

    >>> loader = ChoiceLoader([
    ...     FileSystemLoader('/path/to/user/templates'),
    ...     FileSystemLoader('/path/to/system/templates')
    ... ])

    This is useful if you want to allow users to override builtin templates
    from a different location.
    """

    def __init__(self, loaders: t.Sequence[BaseLoader]) -> None:
        self.loaders = loaders

    def get_source(
        self,
        environment: Environment,
        template: str,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> tuple[str, str | None, t.Callable[[], bool] | None]:
        diag = _resolve_diagnostics(diagnostics, trace)
        depth = _diagnostics_depth_var.get()

        if diag is None:
            for loader in self.loaders:
                try:
                    return loader.get_source(environment, template)
                except TemplateNotFound:
                    pass
            raise TemplateNotFound(template)

        if diag.template is None:
            diag.template = template

        with _diagnostic_scope(diag):
            for loader in self.loaders:
                attempt = diag.add_attempt(loader, template, depth=depth)
                try:
                    result = loader.get_source(environment, template)
                except TemplateNotFound as e:
                    diag.record_missing(attempt, e)
                    continue

                diag.record_found(attempt, result)
                return result

            error = TemplateNotFound(template)
            diag.record_terminal_error(error)
            raise error

    @internalcode
    def load(
        self,
        environment: Environment,
        name: str,
        globals: t.MutableMapping[str, t.Any] | None = None,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> Template:
        diag = _resolve_diagnostics(diagnostics, trace)
        depth = _diagnostics_depth_var.get()

        if diag is None:
            for loader in self.loaders:
                try:
                    return loader.load(environment, name, globals)
                except TemplateNotFound:
                    pass
            raise TemplateNotFound(name)

        if diag.template is None:
            diag.template = name

        with _diagnostic_scope(diag):
            for loader in self.loaders:
                attempt = diag.add_attempt(loader, name, depth=depth)
                try:
                    template = loader.load(environment, name, globals)
                except TemplateNotFound as e:
                    diag.record_missing(attempt, e)
                    continue

                diag.record_found(attempt, template)
                return template

            error = TemplateNotFound(name)
            diag.record_terminal_error(error)
            raise error

    def list_templates(self) -> list[str]:
        found = set()
        for loader in self.loaders:
            found.update(loader.list_templates())
        return sorted(found)


class _TemplateModule(ModuleType):
    """Like a normal module but with support for weak references"""


class ModuleLoader(BaseLoader):
    """This loader loads templates from precompiled templates.

    Example usage:

    >>> loader = ModuleLoader('/path/to/compiled/templates')

    Templates can be precompiled with :meth:`Environment.compile_templates`.
    """

    has_source_access = False

    def __init__(
        self,
        path: str | os.PathLike[str] | t.Sequence[str | os.PathLike[str]],
    ) -> None:
        package_name = f"_jinja2_module_templates_{id(self):x}"

        # create a fake module that looks for the templates in the
        # path given.
        mod = _TemplateModule(package_name)

        if not isinstance(path, abc.Iterable) or isinstance(path, str):
            path = [path]

        mod.__path__ = [os.fspath(p) for p in path]

        sys.modules[package_name] = weakref.proxy(
            mod, lambda x: sys.modules.pop(package_name, None)
        )

        # the only strong reference, the sys.modules entry is weak
        # so that the garbage collector can remove it once the
        # loader that created it goes out of business.
        self.module = mod
        self.package_name = package_name

    @staticmethod
    def get_template_key(name: str) -> str:
        return "tmpl_" + sha1(name.encode("utf-8")).hexdigest()

    @staticmethod
    def get_module_filename(name: str) -> str:
        return ModuleLoader.get_template_key(name) + ".py"

    @internalcode
    def load(
        self,
        environment: Environment,
        name: str,
        globals: t.MutableMapping[str, t.Any] | None = None,
        diagnostics: LoadDiagnostics | None = None,
        trace: LoadDiagnostics | None = None,
    ) -> Template:
        diag = _resolve_diagnostics(diagnostics, trace)
        record_root = diag is not None and _diagnostics_depth_var.get() == 0
        attempt = (
            diag.add_attempt(self, name) if record_root and diag is not None else None
        )

        try:
            key = self.get_template_key(name)
            module = f"{self.package_name}.{key}"
            mod = getattr(self.module, module, None)

            if mod is None:
                try:
                    mod = __import__(module, None, None, ["root"])
                except ImportError as e:
                    raise TemplateNotFound(name) from e

                # remove the entry from sys.modules, we only want the attribute
                # on the module object we have stored on the loader.
                sys.modules.pop(module, None)

            if globals is None:
                globals = {}

            template = environment.template_class.from_module_dict(
                environment, mod.__dict__, globals
            )
        except TemplateNotFound as e:
            if attempt is not None and diag is not None:
                diag.record_missing(attempt, e)
                if diag.error is None:
                    diag.record_terminal_error(e)
            raise

        if attempt is not None and diag is not None:
            diag.record_found(attempt, template)
        return template
