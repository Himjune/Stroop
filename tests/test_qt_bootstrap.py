"""Regression tests for Qt plugins carrying macOS's hidden flag."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from stroop_app.qt_bootstrap import _clear_hidden_flags


@unittest.skipUnless(sys.platform == "darwin", "macOS file flags")
class QtPluginFlagsTests(unittest.TestCase):
    def test_hidden_plugins_recover_again_after_flags_return(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            platforms = root / "platforms"
            platforms.mkdir()
            plugin = platforms / "libqcocoa.dylib"
            plugin.write_bytes(b"plugin contents must stay intact")
            original = plugin.stat().st_flags | stat.UF_NODUMP
            for _ in range(2):
                os.chflags(platforms, platforms.stat().st_flags | stat.UF_HIDDEN)
                os.chflags(plugin, original | stat.UF_HIDDEN)
                self.assertEqual(_clear_hidden_flags(root), 2)
                self.assertEqual(plugin.stat().st_flags, original)
                self.assertFalse(platforms.stat().st_flags & stat.UF_HIDDEN)
                self.assertEqual(plugin.read_bytes(), b"plugin contents must stay intact")
            self.assertEqual(_clear_hidden_flags(root), 0)

    def test_symbolic_link_does_not_change_an_external_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            plugins = parent / "plugins"
            plugins.mkdir()
            external = parent / "external.dylib"
            external.write_bytes(b"outside the plugin tree")
            os.chflags(external, external.stat().st_flags | stat.UF_HIDDEN)
            (plugins / "linked.dylib").symlink_to(external)
            self.assertEqual(_clear_hidden_flags(plugins), 0)
            self.assertTrue(external.stat().st_flags & stat.UF_HIDDEN)


if __name__ == "__main__":
    unittest.main()
