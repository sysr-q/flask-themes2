# Changelog

## 2.1.0

Unreleased

- `Themes.init_themes` is renamed to `init_app` like other Flask extensions; the old name still works but warns.
- The module level `themes_blueprint` is removed and `init_app` now creates the `_themes` blueprint per app.
- Theme templates are looked up in the themes of the app the blueprint belongs to instead of `current_app`, so a `ThemeManager` also works outside of its app's context.
- Keyword arguments passed to `Themes()` without an app are kept as defaults for `init_app` instead of being dropped.
- A relative `static_folder` is resolved against the application's root path.
- `ThemeManager.refresh()` also clears the static file lookup caches and Jinja's template cache, so edited templates are reloaded.
- `theme_static` and `static_file_url` fall back to the application's static file when the theme does not have the file and the application does. You can opt out with `fallback=False`.
- `theme_static` and `static_file_url` pass extra keyword arguments on to `url_for`, so `theme_static('style.css', v=3)` appends `?v=3` for cache busting. `_external` is accepted as an alias of `external`.
- Themes with an unreadable `info.json` or a mismatching identifier are skipped with a logged warning instead of silently.
- A `THEME_PATHS` string is split on `os.pathsep` as well as `;`.
- `app.theme_manager` is deprecated and will be removed in the next major release, use `get_theme_manager()` or `app.extensions["themes"]`.
- Requires Flask >= 2.3
