"""Lifecycle smoke mode must never apply patches to a real NAS."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))
import server


class LifecycleIsolationTests(unittest.TestCase):
    def test_smoke_server_skips_live_discovery_and_patch_hooks(self):
        httpd = Mock()
        httpd.server_address = ("127.0.0.1", 12345)
        httpd.serve_forever.side_effect = KeyboardInterrupt

        with patch.dict(os.environ, {"FNTOOLS_TEST_MODE": "1"}), \
             patch.object(server.env, "ensure_dirs"), \
             patch.object(server._patch, "load_patches", return_value=[]), \
             patch.object(server._patch, "all_patches", side_effect=AssertionError(
                 "test instance touched patch lifecycle")), \
             patch.object(server._store.CONFIG, "get", side_effect=AssertionError(
                 "test instance discovered live credentials")), \
             patch.object(server._store.STATE, "get", side_effect=AssertionError(
                 "test instance read live patch state")), \
             patch.object(server, "make_server", return_value=httpd) as make_server:
            server.serve(12345)

        make_server.assert_called_once_with(12345, host="127.0.0.1")
        httpd.server_close.assert_called_once()

    def test_smoke_patch_list_does_not_probe_live_services(self):
        item = Mock()
        item.meta.to_dict.return_value = {"id": "example"}
        with patch.dict(os.environ, {"FNTOOLS_TEST_MODE": "1"}), \
             patch.object(server._patch, "status_of", side_effect=AssertionError(
                 "test instance probed live service")), \
             patch.object(server._store, "patch_state", side_effect=AssertionError(
                 "test instance read live patch state")):
            view = server.patch_view(item)
        self.assertEqual(view["meta"]["id"], "example")
        self.assertFalse(view["status"]["available"])

    def test_smoke_server_blocks_patch_mutations_and_webhooks(self):
        handler = server.Handler.__new__(server.Handler)
        handler.json = Mock()
        with patch.dict(os.environ, {"FNTOOLS_TEST_MODE": "1"}), \
             patch.object(handler, "_api", side_effect=AssertionError(
                 "test instance ran patch API")), \
             patch.object(handler, "_hook", side_effect=AssertionError(
                 "test instance ran webhook")):
            for path in ("/api/patches/example/enable", "/hook/emby/anything"):
                handler.path = path
                handler._route("POST")
                self.assertEqual(handler.json.call_args.args[0], 403)


if __name__ == "__main__":
    unittest.main()
