import json
import re
from pathlib import Path

from jinja2 import Environment


def test_client_account_identity_preserves_quotes_and_escapes_script_markup():
    template = (Path(__file__).resolve().parents[1] / "templates/base.html").read_text()
    identity = re.search(r"window.USER_DATA = (\{.*?\});", template, re.S)[1]
    username = 'name" & </script> \\ café'
    rendered = Environment(autoescape=True).from_string(identity).render(username=username, is_admin=False)
    assert json.loads(re.search(r"username: (.*),", rendered)[1]) == username
    assert "</script>" not in rendered


def test_base_template_versions_every_javascript_module_without_new_runtime_globals():
    template_path = Path(__file__).resolve().parents[1] / "templates" / "base.html"
    template = template_path.read_text(encoding="utf-8")
    modules_root = Path(__file__).resolve().parents[2] / "assets" / "js" / "modules"
    expected_urls = {f"/assets/js/modules/{module.name}" for module in modules_root.glob("*.js")}
    mappings = re.findall(r'"(/assets/js/modules/[^\"]+\.js)": "([^\"]+)"', template)

    import_map_position = template.index('<script type="importmap">')
    application_position = template.index('<script type="module" src="/assets/js/main.js')

    assert {source for source, _target in mappings} == expected_urls
    assert all(target == f"{source}?v={{{{ static_v }}}}" for source, target in mappings)
    assert "javascript_import_map" not in template
    assert import_map_position < application_position


def test_entrypoint_scripts_use_the_stable_release_cache_key():
    template_path = Path(__file__).resolve().parents[1] / "templates" / "base.html"
    template = template_path.read_text(encoding="utf-8")

    assert "/assets/js/main.js?v={{ static_v }}" in template
    assert "/assets/js/modules/admin_system.js?v={{ static_v }}" in template
    assert "range(1, 99999) | random" not in template


def test_nginx_compresses_text_assets_and_keeps_streaming_unbuffered():
    nginx_path = Path(__file__).resolve().parents[2] / "nginx.conf"
    nginx = nginx_path.read_text(encoding="utf-8")

    assert "gzip on;" in nginx
    assert "text/css" in nginx
    assert "application/javascript" in nginx
    assert "application/json" in nginx
    assert "proxy_buffering off;" in nginx


def test_proxies_preserve_host_ports_and_internal_navigation_uses_canonical_routes():
    root = Path(__file__).resolve().parents[2]
    for path in (root / "nginx.conf", root / "deployment-templates/domain/nginx.conf"):
        source = path.read_text()
        assert "proxy_set_header Host $http_host;" in source
        assert "proxy_set_header Host $host;" not in source
    templates = root / "concierge/templates"
    for name in ("system_monitor.html", "admin_downloads.html", "admin_song_delete_requests.html"):
        source = (templates / name).read_text()
        assert 'href="/admin/"' in source
        assert 'href="/admin"' not in source
    source = (templates / "base.html").read_text()
    assert 'href="/{{ username }}/"' in source
    assert "https://aoede.{{ domain }}" not in source


def test_first_party_frontend_stays_inside_download_budgets():
    assets_root = Path(__file__).resolve().parents[2] / "assets"
    javascript = [assets_root / "js" / "main.js", *(assets_root / "js" / "modules").glob("*.js")]
    stylesheets = list((assets_root / "css").glob("*.css"))
    appearance = assets_root / "js/modules/appearance.js"
    glass = assets_root / "css/theme_glass.css"
    vitrine = assets_root / "css/theme_vitrine.css"
    vice = assets_root / "css/theme_vice.css"
    cyberpunk = assets_root / "css/theme_cyberpunk.css"

    # These are uncompressed upper bounds. Nginx serves them compressed, so a
    # regression here catches accidental large bundles before transfer cost is
    # multiplied across every navigation.
    # Includes device-specific update checks and notices without a third-party updater.
    # Includes player controls and localized collection/form copy with English fallbacks.
    # Includes the administrator's metadata similarity explanations and comparison filter.
    # Includes mobile transport gestures shared by the compact and fullscreen players.
    # Includes accessible collection menus and one shared focus trap for legacy dialogs.
    # Includes rich discovery category filtering, reason badges, and multi-tier lyrics.
    # Includes bounded queue rendering and account-scoped request coalescing.
    # Includes per-shelf offline recovery and non-blocking queue restoration.
    assert sum(len(path.read_bytes().replace(b"\r\n", b"\n")) for path in javascript if path != appearance) < 647_000
    # Shared navigation, compact discovery/offline lists and accessible collection dialogs.
    assert (
        sum(
            len(path.read_bytes().replace(b"\r\n", b"\n"))
            for path in stylesheets
            if path not in (glass, vitrine, vice, cyberpunk)
        )
        < 352_000
    )
    assert (assets_root / "js/ui_icons.js").stat().st_size < 32_000
    # Bound the account theme, including form states and accessibility fallbacks,
    # separately from the rest of the interface.
    assert appearance.stat().st_size < 8_000
    # Shared form, admin and menu coverage now also serves Vice.
    assert glass.stat().st_size < 65_000
    # Vitrine includes toolbar layering, responsive player geometry, contextual actions and native input fallbacks.
    assert vitrine.stat().st_size < 48_000
    assert vice.stat().st_size < 24_000
    assert cyberpunk.stat().st_size < 12_000


def test_asset_version_survives_restart_but_changes_on_update(tmp_path):
    from shared_templates import _compute_static_version

    script = tmp_path / "main.js"
    script.write_text("version 1")
    version = _compute_static_version(tmp_path)
    assert _compute_static_version(tmp_path) == version
    script.write_text("version 2 with changes")
    assert _compute_static_version(tmp_path) != version
