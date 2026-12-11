"""Suite-wide fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from proxy_scaler import plugins


@pytest.fixture(autouse=True)
def _no_local_plugins(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> None:
    """Export plugins load from the data directory (`data/plugins/` in a
    checkout) and from installed entry points. A developer's own scripts
    there must not change what the export tests see, so every test starts
    with an empty plugins directory and no cached registry; the plugin
    tests point the directory at their own scripts. Entry points are
    turned off too: an installed plugin package would otherwise leak into
    every export assertion."""
    empty: Path = tmp_path_factory.mktemp("no-plugins")
    monkeypatch.setenv(plugins.PLUGINS_DIR_ENV, str(empty))
    monkeypatch.delenv(plugins.PLUGINS_ENABLED_ENV, raising=False)
    monkeypatch.setattr(plugins, "_ENTRY_POINTS_DEFAULT", False)
    plugins._reset_for_tests()
    yield
    plugins._reset_for_tests()
