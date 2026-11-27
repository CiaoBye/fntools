"""Verify the unified Docker Web patch script runs cleanly in a browser-like origin."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from core.docker_web_mount import CLIENT_PATCH_JS  # noqa: E402
import server  # noqa: E402


class ComposeOriginTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for client execution")
    def test_same_origin_static_script_fetches_map_and_replaces_compose_icon(self):
        code = r"""
const vm = require('vm');
const requests = [];
const img = {
  parentElement: null,
  dataset: {},
  attrs: { src: '/apps/docker/assets/project-DQLUpbRr.png' },
  getAttribute(k) { return this.attrs[k] || ''; },
  setAttribute(k, v) { this.attrs[k] = String(v); },
  removeAttribute(k) { delete this.attrs[k]; },
};
const wrap = {
  className: 'relative size-[42px] shrink-0',
  nextElementSibling: {
    getAttribute() { return 'example'; },
  },
};
img.parentElement = wrap;
const sandbox = {
  console,
  location: { pathname: '/apps/docker/compose' },
  fetch: (url) => {
    requests.push(url);
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({
        images: {},
        containers: {},
        compose: { example: '/docker/images/fntools-docker/compose/example.png?v=1' },
      }),
    });
  },
  document: {
    readyState: 'complete',
    hidden: false,
    body: { querySelectorAll: () => [img] },
    addEventListener: () => {},
  },
  window: { addEventListener: () => {} },
  MutationObserver: function () { this.observe = () => {}; },
  requestAnimationFrame: (fn) => { fn(); return 1; },
  setInterval: () => {},
};
vm.runInNewContext(SCRIPT, sandbox);
setImmediate(() => process.stdout.write(JSON.stringify({ requests, src: img.attrs.src })));
""".replace("SCRIPT", json.dumps(CLIENT_PATCH_JS))
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10, check=True)
        result = json.loads(out.stdout)
        self.assertEqual(len(result["requests"]), 1)
        self.assertTrue(result["requests"][0].startswith("/docker/images/fntools-docker/map.json?t="))
        self.assertEqual(result["src"], "/docker/images/fntools-docker/compose/example.png?v=1")

    def handler(self, origin="http://nas.test:5666"):
        h = server.Handler.__new__(server.Handler)
        h.headers = {"Host": "nas.test:18080", "Origin": origin}
        h.json = Mock()
        return h

    def test_cors_only_shares_read_only_map_with_same_host(self):
        h = self.handler()
        self.assertEqual(h._cors_origin(server.Handler.COMPOSE_MAP_PATH), "http://nas.test:5666")
        self.assertIsNone(h._cors_origin("/api/patch-custom/compose-icons/assign"))
        self.assertIsNone(h._cors_origin("/api/config"))
        for origin in ("http://evil.test:5666", "http://user@nas.test:5666", "null", "http://nas.test:5666/path"):
            self.assertIsNone(self.handler(origin)._cors_origin(server.Handler.COMPOSE_MAP_PATH))

    def test_script_is_public_but_map_still_needs_session_in_token_mode(self):
        h = self.handler()
        with patch.object(server, "_admin_auth_required", return_value=True), \
             patch.object(h, "_auth_kind", return_value=""):
            self.assertTrue(h._authorize_api("GET", "/api/patch-custom/compose-icons/script.js"))
            self.assertFalse(h._authorize_api("GET", server.Handler.COMPOSE_MAP_PATH))
            self.assertEqual(h.json.call_args.args[0], 401)
        with patch.object(server, "_admin_auth_required", return_value=True), \
             patch.object(h, "_auth_kind", return_value="cookie"):
            self.assertTrue(h._authorize_api("GET", server.Handler.COMPOSE_MAP_PATH))
            self.assertFalse(h._authorize_api("POST", "/api/patch-custom/compose-icons/assign"))


if __name__ == "__main__":
    unittest.main()
