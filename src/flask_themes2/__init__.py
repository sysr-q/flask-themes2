"""
Flask-Themes2
=============

This provides infrastructure for theming support in your Flask applications.
It takes care of:

- Loading themes
- Rendering their templates
- Serving their static media
- Letting themes reference their templates and static media

:copyright: 2013-2026 Chris Carter, <sh4nks>
            2023 <ruby0b>
            2021 Peter Justin
            2012 Drew Lustro
            2010 Matthew "LeafStorm" Frazier
:license:   MIT/X11, see LICENSE for details
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import warnings

# Yarg, here be pirates!
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from operator import attrgetter
from typing import Any
from typing import cast
from typing import TYPE_CHECKING
from typing import TypeAlias
from typing import TypeVar

from flask import abort
from flask import Blueprint
from flask import current_app
from flask import Flask
from flask import json
from flask import render_template
from flask import send_from_directory
from flask import url_for
from jinja2 import pass_context
from jinja2 import TemplateNotFound
from jinja2.loaders import BaseLoader
from jinja2.loaders import FileSystemLoader
from werkzeug.security import safe_join
from werkzeug.utils import cached_property

if TYPE_CHECKING:
    from flask import Response
    from jinja2 import Environment
    from jinja2.runtime import Context

#: A theme loader is a callable that takes an app and returns an iterable
#: of the `Theme` instances it could find for it.
ThemeLoader: TypeAlias = Callable[[Flask], Iterable["Theme"]]


__version__ = "2.1.0.dev0"

__all__ = [
    "Theme",
    "ThemeLoader",
    "ThemeManager",
    "Themes",
    "get_theme",
    "get_theme_manager",
    "get_theme_template_name",
    "get_themes_list",
    "load_themes_from",
    "packaged_themes_loader",
    "render_theme_template",
    "static_file_url",
    "template_exists",
    "theme_paths_loader",
]

_T = TypeVar("_T")

IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

_logger = logging.getLogger(__name__)

THEME_INFO_ATTRIBUTES = frozenset(
    {
        "name",
        "application",
        "identifier",
        "description",
        "localized_desc",
        "author",
        "license",
        "license_url",
        "website",
        "preview",
        "doctype",
        "version",
        "options",
        "info",
        "license_text",
    }
)


def starchain(i: Iterable[Iterable[_T]]) -> Iterator[_T]:
    return itertools.chain(*i)


def get_theme_manager(app: Flask | None = None) -> ThemeManager:
    """Gets the application-specific ThemeManager.

    :param app: The `~flask.Flask` application. Defaults to the current app.
    """
    if app is None:
        app = current_app

    if "themes" not in app.extensions:
        raise RuntimeError("Flask-Themes2 not configured against current app")

    manager: ThemeManager = app.extensions["themes"]
    return manager


def active_theme(ctx: Context) -> str:
    if "_theme" in ctx:
        return cast("str", ctx["_theme"])
    elif ctx.name is not None and ctx.name.startswith("_themes/"):
        return ctx.name[8:].split("/", 1)[0]
    else:
        raise RuntimeError("Could not find the active theme")


@pass_context
def global_theme_template(
    ctx: Context, templatename: str, fallback: bool = True
) -> str:
    theme = active_theme(ctx)
    if not fallback:
        return get_theme_template_name(theme, templatename)
    return get_theme_manager().get_template(theme, templatename)


@pass_context
def global_theme_static(
    ctx: Context,
    filename: str,
    external: bool = False,
    fallback: bool = True,
    **values: Any,
) -> str:
    theme = active_theme(ctx)
    return static_file_url(theme, filename, external, fallback, **values)


@pass_context
def global_theme_get_info(ctx: Context, attribute_name: str, fallback: Any = "") -> Any:
    theme = get_theme(active_theme(ctx))
    value = None
    if attribute_name in THEME_INFO_ATTRIBUTES:
        value = getattr(theme, attribute_name)
    if value is None:
        return theme.options.get(attribute_name, fallback)
    return value


def static_file_url(
    theme: Theme | str,
    filename: str,
    external: bool = False,
    fallback: bool = True,
    **values: Any,
) -> str:
    """
    This is a shortcut for getting the URL of a static file in a theme.

    :param theme: A `Theme` instance or identifier.
    :param filename: The name of the file.
    :param external: Whether the link should be external or not. Defaults to
                     `False`.
    :param fallback: Whether to return the URL of the application's static
                     file of the same name when the theme does not have the
                     file and the application does. Defaults to `True`.
    :param values: Extra values passed on to `~flask.url_for`. Values the
                   static endpoint does not use become query arguments, which
                   makes cache busting like ``v=3`` possible. ``_external``
                   is accepted as an alias of `external`.
    """
    external = values.pop("_external", external)
    if isinstance(theme, Theme):
        theme = theme.identifier

    manager = get_theme_manager()
    # raises KeyError if the theme is not loaded
    get_theme(theme)

    if (
        fallback
        and not manager.static_exists(theme, filename)
        and manager._app_static_exists(filename)
    ):
        return url_for("static", filename=filename, _external=external, **values)

    if manager.static_folder:
        return url_for(
            "_themes.static",
            filename=theme + "/" + filename,
            _external=external,
            **values,
        )
    else:
        return url_for(
            "_themes.static",
            themeid=theme,
            filename=filename,
            _external=external,
            **values,
        )


def render_theme_template(
    theme: Theme | str, template_name: str, _fallback: bool = True, **context: Any
) -> str:
    """
    This renders a template from the given theme. For example::

        return render_theme_template(g.user.theme, 'index.html', posts=posts)

    If `_fallback` is True and the template does not exist within the theme,
    it will fall back on trying to render the template using the application's
    normal templates. (The "active theme" will still be set, though, so you
    can try to extend or include other templates from the theme.)

    :param theme: Either the identifier of the theme to use, or an actual
                  `Theme` instance.
    :param template_name: The name of the template to render.
    :param _fallback: Whether to fall back to the default
    """
    if isinstance(theme, Theme):
        theme = theme.identifier
    context["_theme"] = theme
    if not _fallback:
        return render_template(get_theme_template_name(theme, template_name), **context)
    return render_template(
        get_theme_manager().get_template(theme, template_name), **context
    )


def get_theme_template_name(theme: Theme | str, template_name: str) -> str:
    """
    This returns the name under which the given theme's version of
    ``template_name`` is exposed to Jinja, whether or not it exists.
    """
    if isinstance(theme, Theme):
        theme = theme.identifier
    return f"_themes/{theme}/{template_name}"


### convenience #########################################################


def get_theme(ident: str) -> Theme:
    """
    This gets the theme with the given identifier from the current app's
    theme manager.

    :param ident: The theme identifier.
    """
    return get_theme_manager().themes[ident]


def get_themes_list() -> list[Theme]:
    """
    This returns a list of all the themes in the current app's theme manager,
    sorted by identifier.
    """
    return list(get_theme_manager().list_themes())


def static(themeid: str, filename: str) -> Response:
    try:
        theme = get_theme_manager().themes[themeid]
    except KeyError:
        abort(404)
    return send_from_directory(theme.static_path, filename)


def template_exists(templatename: str) -> bool:
    """
    This checks whether the current app can load a template with the given
    name. The result is cached by the app's `ThemeManager` unless the Jinja
    environment has ``auto_reload`` enabled.

    :param templatename: The full template name, including any
                         ``_themes/<identifier>/`` prefix.
    """
    return get_theme_manager().template_exists(templatename)


def _loader_has_template(env: Environment, templatename: str) -> bool:
    if env.loader is None:
        return False
    try:
        env.loader.get_source(env, templatename)
    except TemplateNotFound:
        return False
    return True


### loaders #############################################################


def list_folders(path: str | os.PathLike[str]) -> Iterator[str]:
    """
    This is a helper function that only returns the directories in a given
    folder.

    :param path: The path to list directories in.
    """
    return (
        name for name in os.listdir(path) if os.path.isdir(os.path.join(path, name))
    )


def load_themes_from(path: str | os.PathLike[str]) -> Iterator[Theme]:
    """
    This is used by the default loaders. You give it a path, and it will find
    valid themes and yield them one by one.

    :param path: The path to search for themes in.
    """
    for basename in (b for b in list_folders(path) if IDENTIFIER.match(b)):
        theme_path = os.path.join(path, basename)
        if not os.path.isfile(os.path.join(theme_path, "info.json")):
            continue
        try:
            t = Theme(theme_path)
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
            _logger.warning(
                "Skipping theme %s: cannot read info.json (%s: %s)",
                theme_path,
                type(e).__name__,
                e,
            )
            continue
        if t.identifier != basename:
            _logger.warning(
                "Skipping theme %s: identifier %r does not match the folder name",
                theme_path,
                t.identifier,
            )
            continue
        yield t


def packaged_themes_loader(app: Flask) -> Iterable[Theme]:
    """
    This theme will find themes that are shipped with the application. It will
    look in the application's root path for a ``themes`` directory - for
    example, the ``someapp`` package can ship themes in the directory
    ``someapp/themes/``.
    """
    themes_path = os.path.join(app.root_path, "themes")
    if os.path.exists(themes_path):
        return load_themes_from(themes_path)
    else:
        return ()


def theme_paths_loader(app: Flask) -> Iterable[Theme]:
    """
    This checks the app's `THEME_PATHS` configuration variable to find
    directories that contain themes. It is a list of paths, or a single
    string of paths separated by `os.pathsep` or ``;``. The theme's
    identifier must match the name of its directory.
    """
    theme_paths: Iterable[str | os.PathLike[str]] = app.config.get("THEME_PATHS", ())

    if isinstance(theme_paths, str):
        parts = (p.strip() for p in re.split(f"[;{os.pathsep}]", theme_paths))
        theme_paths = [p for p in parts if p]
    return starchain(load_themes_from(path) for path in theme_paths)


class ThemeTemplateLoader(BaseLoader):
    """
    This is a template loader that loads templates from the current app's
    loaded themes.
    """

    def __init__(self, as_blueprint: bool = False, app: Flask | None = None) -> None:
        self.as_blueprint = as_blueprint
        self.app = app
        BaseLoader.__init__(self)

    def get_source(
        self, environment: Environment, template: str
    ) -> tuple[str, str | None, Callable[[], bool] | None]:
        if self.as_blueprint and template.startswith("_themes/"):
            template = template[8:]
        try:
            themename, templatename = template.split("/", 1)
            theme = get_theme_manager(self.app).themes[themename]
        except (ValueError, KeyError):
            raise TemplateNotFound(template) from None
        try:
            return theme.jinja_loader.get_source(environment, templatename)
        except TemplateNotFound:
            raise TemplateNotFound(template) from None

    def list_templates(self) -> list[str]:
        res: list[str] = []
        fmt = "_themes/%s/%s"
        for ident, theme in get_theme_manager(self.app).themes.items():
            res.extend((fmt % (ident, t)) for t in theme.jinja_loader.list_templates())
        return res


#########################################################################


class _ThemesBlueprint(Blueprint):
    def __init__(self, themes_app: Flask, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.themes_app = themes_app

    @cached_property
    def jinja_loader(self) -> BaseLoader | None:
        return ThemeTemplateLoader(True, self.themes_app)


class Themes:
    """
    This is the main class you will use to interact
    with Flask-Themes2 on your app.

    It really only implements the bare minimum, the rest
    is passed through to other methods and classes.
    """

    def __init__(self, app: Flask | None = None, **kwargs: Any) -> None:
        """
        If given an app, this will simply call `init_app`,
        and pass through all kwargs to `init_app`,
        making it super easy.

        :param app: the `~flask.Flask` instance to setup themes for.
        :param kwargs: keyword args to pass through to `init_app`. They are
                       kept as defaults for later `init_app` calls.
        """
        self._init_kwargs = kwargs
        if app is not None:
            self.init_app(app, **kwargs)

    def init_app(
        self,
        app: Flask,
        loaders: Iterable[ThemeLoader] | None = None,
        app_identifier: str | None = None,
        manager_cls: type[ThemeManager] | None = None,
        theme_url_prefix: str | None = None,
        static_folder: str | None = None,
    ) -> None:
        """This sets up the theme infrastructure by adding a `ThemeManager`
        to the given app and registering the module/blueprint containing the
        views and templates needed.

        :param app: The `~flask.Flask` instance to set up themes for.
        :param loaders: An iterable of loaders to use. It defaults to
                        `packaged_themes_loader` and `theme_paths_loader`.
        :param app_identifier: The application identifier to use. If not given,
                               it defaults to the app's import name.
        :param manager_cls: If you need a custom manager class, you can pass it
                            in here.
        :param theme_url_prefix: The prefix to use for the URLs on the themes
                                 module. (Defaults to ``/_themes``.)
        :param static_folder: A single folder that holds the static files of
                              all themes as ``<identifier>/<filename>``. It
                              is served instead of each theme's own
                              ``static`` folder. A relative path is resolved
                              against the app's root path.
        """
        defaults = self._init_kwargs
        if loaders is None:
            loaders = defaults.get("loaders")
        if app_identifier is None:
            app_identifier = defaults.get("app_identifier")
        if app_identifier is None:
            app_identifier = app.import_name
        if manager_cls is None:
            manager_cls = defaults.get("manager_cls")
        if manager_cls is None:
            manager_cls = ThemeManager
        if theme_url_prefix is None:
            theme_url_prefix = defaults.get("theme_url_prefix", "/_themes")
        if static_folder is None:
            static_folder = defaults.get("static_folder")
        manager = manager_cls(
            app, app_identifier, loaders=loaders, static_folder=static_folder
        )

        app.add_template_global(global_theme_template, "theme")
        app.add_template_global(global_theme_static, "theme_static")
        app.add_template_global(global_theme_get_info, "theme_get_info")

        # A blueprint can only be configured before its first registration,
        # so every app gets its own instead of sharing a module-level one.
        if manager.static_folder:
            themes_blueprint = _ThemesBlueprint(
                app,
                "_themes",
                __name__,
                static_folder=manager.static_folder,
                static_url_path=f"{app.static_url_path or ''}{theme_url_prefix}",
            )
        else:
            themes_blueprint = _ThemesBlueprint(
                app, "_themes", __name__, url_prefix=theme_url_prefix
            )
            themes_blueprint.add_url_rule(
                "/<themeid>/<path:filename>", "static", view_func=static
            )

        app.register_blueprint(themes_blueprint)

    def init_themes(self, app: Flask, *args: Any, **kwargs: Any) -> None:
        """Deprecated alias of `init_app`."""
        warnings.warn(
            "Themes.init_themes is deprecated, use Themes.init_app instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.init_app(app, *args, **kwargs)


class ThemeManager:
    """
    This is responsible for loading and storing all the themes for an
    application. Calling `refresh` will cause it to invoke all of the theme
    loaders.

    A theme loader is simply a callable that takes an app and returns an
    iterable of `Theme` instances. You can implement your own loaders if your
    app has another way to load themes.

    :param app: The app to bind to. (Each instance is only usable for one
                app.)
    :param app_identifier: The value that the info.json's `application` key
                           is required to have. If you require a more complex
                           check, you can subclass and override the
                           `valid_app_id` method.
    :param loaders: An iterable of loaders to use. The defaults are
                    `packaged_themes_loader` and `theme_paths_loader`, in that
                    order.
    """

    def __init__(
        self,
        app: Flask,
        app_identifier: str,
        loaders: Iterable[ThemeLoader] | None = None,
        static_folder: str | None = None,
    ) -> None:
        self.bind_app(app)
        self.app_identifier = app_identifier
        self.static_folder = (
            os.path.join(app.root_path, static_folder) if static_folder else None
        )

        self._themes: dict[str, Theme] | None = None
        self._template_exists_cache: dict[str, bool] = {}
        self._static_exists_cache: dict[tuple[str, str], bool] = {}
        self._app_static_exists_cache: dict[str, bool] = {}

        #: This is a list of the loaders that will be used to load the themes.
        self.loaders: list[ThemeLoader] = []
        if loaders:
            self.loaders.extend(loaders)
        else:
            self.loaders.extend((packaged_themes_loader, theme_paths_loader))

    @property
    def themes(self) -> dict[str, Theme]:
        """
        This is a dictionary of all the themes that have been loaded. The keys
        are the identifiers and the values are `Theme` objects.
        """
        themes = self._themes
        if themes is None:
            themes = self._themes = self._load_themes()
        return themes

    def list_themes(self) -> list[Theme]:
        """
        This yields all the `Theme` objects, in sorted order.
        """
        return sorted(self.themes.values(), key=attrgetter("identifier"))

    def bind_app(self, app: Flask) -> None:
        """
        If an app wasn't bound when the manager was created, this will bind
        it. The app must be bound for the loaders to work.

        :param app: A `~flask.Flask` instance.
        """
        self.app = app
        app.extensions["themes"] = self

        # kept for backwards compatibility, use get_theme_manager() instead
        app.theme_manager = self  # type: ignore[attr-defined]

    def valid_app_id(self, app_identifier: str) -> bool:
        """
        This checks whether the application identifier given will work with
        this application. The default implementation checks whether the given
        identifier matches the one given at initialization.

        :param app_identifier: The application identifier to check.
        """
        return self.app_identifier == app_identifier

    def refresh(self) -> None:
        """
        This loads all of the themes into the `themes` dictionary. The loaders
        are invoked in the order they are given, so later themes will override
        earlier ones. Any invalid themes found (for example, if the
        application identifier is incorrect) will be skipped.

        The template lookup cache and Jinja's compiled template cache are
        cleared as well, so templates edited on disk are reloaded even when
        ``auto_reload`` is off.
        """
        self._themes = self._load_themes()
        self._template_exists_cache.clear()
        self._static_exists_cache.clear()
        self._app_static_exists_cache.clear()
        jinja_cache = self.app.jinja_env.cache
        if jinja_cache is not None:
            jinja_cache.clear()

    def template_exists(self, templatename: str) -> bool:
        """
        This checks whether the bound app can load a template with the given
        name. Lookups are cached, because Jinja only caches templates it
        found and every miss would otherwise walk the app's and every
        blueprint's loader. The cache is bypassed while the Jinja environment
        has ``auto_reload`` enabled, so new theme overrides are picked up in
        debug mode, and cleared by `refresh`.

        :param templatename: The full template name, including any
                             ``_themes/<identifier>/`` prefix.
        """
        env = self.app.jinja_env
        if env.auto_reload:
            return _loader_has_template(env, templatename)
        cache = self._template_exists_cache
        try:
            return cache[templatename]
        except KeyError:
            exists = cache[templatename] = _loader_has_template(env, templatename)
            return exists

    def get_template(self, theme: Theme | str, template_name: str) -> str:
        """
        This returns the name to render for ``template_name`` in the given
        theme: the theme's own version if it has one, otherwise the
        application's ``template_name``.

        :param theme: Either the identifier of the theme or a `Theme`.
        :param template_name: The name of the template to look up.
        """
        themed_name = get_theme_template_name(theme, template_name)
        if self.template_exists(themed_name):
            return themed_name
        return template_name

    def static_exists(self, theme: Theme | str, filename: str) -> bool:
        """
        This checks whether the given theme ships ``filename`` in its static
        files. Lookups are cached like those of `template_exists`: bypassed
        while the Jinja environment has ``auto_reload`` enabled and cleared
        by `refresh`.

        :param theme: Either the identifier of the theme or a `Theme`.
        :param filename: The static file's name, relative to the theme's
                         static folder.
        """
        if isinstance(theme, Theme):
            theme = theme.identifier
        if self.app.jinja_env.auto_reload:
            return self._static_file_exists(theme, filename)
        cache = self._static_exists_cache
        key = (theme, filename)
        try:
            return cache[key]
        except KeyError:
            exists = cache[key] = self._static_file_exists(theme, filename)
            return exists

    def _static_file_exists(self, theme: str, filename: str) -> bool:
        if self.static_folder:
            path = safe_join(self.static_folder, theme, filename)
        else:
            path = safe_join(self.themes[theme].static_path, filename)
        return path is not None and os.path.isfile(path)

    def _app_static_exists(self, filename: str) -> bool:
        if self.app.jinja_env.auto_reload:
            return self._app_static_file_exists(filename)
        cache = self._app_static_exists_cache
        try:
            return cache[filename]
        except KeyError:
            exists = cache[filename] = self._app_static_file_exists(filename)
            return exists

    def _app_static_file_exists(self, filename: str) -> bool:
        static_folder = self.app.static_folder
        if static_folder is None:
            return False
        path = safe_join(static_folder, filename)
        return path is not None and os.path.isfile(path)

    def _load_themes(self) -> dict[str, Theme]:
        themes: dict[str, Theme] = {}
        for theme in starchain(ldr(self.app) for ldr in self.loaders):
            if self.valid_app_id(theme.application):
                themes[theme.identifier] = theme
            else:
                _logger.debug(
                    "Skipping theme %s: it is for application %r, not %r",
                    theme.path,
                    theme.application,
                    self.app_identifier,
                )
        return themes


class Theme:
    """
    This contains a theme's metadata.

    :param path: The path to the theme directory.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        #: The theme's root path. All the files in the theme are under this
        #: path.
        self.path = os.path.abspath(path)

        with open(os.path.join(self.path, "info.json"), encoding="utf-8") as fd:
            i: dict[str, Any] = json.load(fd)

        #: The raw contents of the theme's info.json.
        self.info = i

        #: The theme's name, as given in info.json. This is the human
        #: readable name.
        self.name: str = i["name"]

        #: The application identifier given in the theme's info.json. Your
        #: application will probably want to validate it.
        self.application: str = i["application"]

        #: The theme's identifier. This is an actual Python identifier,
        #: and in most situations should match the name of the directory the
        #: theme is in.
        self.identifier: str = i["identifier"]

        #: The human readable description. This is the default (English)
        #: version.
        self.description: str | None = i.get("description")

        #: This is a dictionary of localized versions of the description.
        #: The language codes are all lowercase, and the ``en`` key is
        #: preloaded with the base description.
        self.localized_desc: dict[str, str | None] = {
            k.split("_", 1)[1].lower(): v
            for k, v in i.items()
            if k.startswith("description_")
        }
        self.localized_desc.setdefault("en", self.description)

        #: The author's name, as given in info.json. This may or may not
        #: include their email, so it's best just to display it as-is.
        self.author: str = i["author"]

        #: A short phrase describing the license, like "GPL", "BSD", "Public
        #: Domain", or "Creative Commons BY-SA 3.0".
        self.license: str | None = i.get("license")

        #: A URL pointing to the license text online.
        self.license_url: str | None = i.get("license_url")

        #: The URL to the theme's or author's Web site.
        self.website: str | None = i.get("website")

        #: The theme's preview image, within the static folder.
        self.preview: str | None = i.get("preview")

        #: The theme's doctype. This can be ``html4``, ``html5``, or ``xhtml``
        #: with html5 being the default if not specified.
        self.doctype: str = i.get("doctype", "html5")

        #: The theme's version string.
        self.version: str | None = i.get("version")

        #: Any additional options. These are entirely application-specific,
        #: and may determine other aspects of the application's behavior.
        self.options: dict[str, Any] = i.get("options") or {}

    def __repr__(self) -> str:
        return f"<Theme {self.identifier!r} path={self.path!r}>"

    @cached_property
    def static_path(self) -> str:
        """
        The absolute path to the theme's static files directory.
        """
        return os.path.join(self.path, "static")

    @cached_property
    def templates_path(self) -> str:
        """
        The absolute path to the theme's templates directory.
        """
        return os.path.join(self.path, "templates")

    @cached_property
    def license_text(self) -> str | None:
        """
        The contents of the theme's license.txt file, if it exists. This is
        used to display the full license text if necessary. (It is `None` if
        there was not a license.txt.)
        """
        lt_path = os.path.join(self.path, "license.txt")
        if os.path.exists(lt_path):
            with open(lt_path, encoding="utf-8", errors="replace") as fd:
                return fd.read()
        else:
            return None

    @cached_property
    def jinja_loader(self) -> FileSystemLoader:
        """
        This is a Jinja2 template loader that loads templates from the theme's
        ``templates`` directory.
        """
        return FileSystemLoader(self.templates_path)
