from pathlib import Path, PurePosixPath
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import load_plugin


plugin, _ = load_plugin()


class DiagnosticTests(unittest.TestCase):
    def test_discovery_uses_local_return_mapping_and_selects_readable_current_logs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log_root = root / "plugins"
            log_root.mkdir()
            main = log_root / "p115strmhelper.log"
            main.touch()
            (log_root / "p115strmhelper.log.1").touch()
            (log_root / "p115strmhelper-other.log").symlink_to(main)
            downloader = SimpleNamespace(type="qbittorrent", path_mapping=[
                ("local:/mp/media", "/qb/media"), ("remote:/private", "/qb/remote"),
            ], config={"password": "fixture-unobservable"})
            modules = {
                "app.sdk.services": SimpleNamespace(
                    DownloaderHelper=lambda: SimpleNamespace(get_configs=lambda: {"qb": downloader}),
                ),
                "app.sdk.plugin": SimpleNamespace(PluginManager=lambda: SimpleNamespace(
                    get_installed_plugins=lambda: [
                        SimpleNamespace(id="helper-clone", source_plugin_id="P115StrmHelper"),
                    ],
                )),
                "app.sdk.config": SimpleNamespace(settings=SimpleNamespace(LOG_PATH=root)),
            }
            with patch.dict(sys.modules, modules):
                result = plugin.discover()
            self.assertEqual(result, {"assistant_installed": True, "downloaders": ["qb"],
                                      "logs": [str(main)], "path_suggestions": ["/qb/media => /mp/media"]})
            self.assertFalse(plugin.diagnostics.readable_log(PurePosixPath(log_root / "p115strmhelper-other.log")))

    def test_source_switches_preserve_old_configuration_and_can_disable_independently(self):
        config = {"enabled": True, "downloaders": "qb", "upload_logs": "/fixture/assistant.log"}
        legacy = plugin.Settings.load(config)
        self.assertEqual(plugin.source_config(legacy), {"mp_history": True, "qb": True, "upload": True})
        history_only = plugin.Settings.load({**config, "qb_enabled": False, "upload_enabled": False})
        self.assertEqual(plugin.source_config(history_only), {"mp_history": True, "qb": False, "upload": False})
        self.assertEqual(plugin.Settings.load(history_only.model()), history_only)
        with self.assertRaises(ValueError):
            plugin.Settings.load({**history_only.model(), "history_enabled": False})
