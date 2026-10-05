"""Execute the Compose client in a different document origin and verify auth/CORS."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from patches.compose_icons import CLIENT_SCRIPT
import server


class ComposeOriginTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for client execution")
    def test_script_origin_controls_api_and_image_urls(self):
        code = r"""
const vm = require('vm');
const requests=[], images=[];
const image={parentElement:{textContent:'example'},getAttribute:()=>'',
  setAttribute:(key,value)=>{if(key==='src')images.push(value);}};
const sandbox={URL, console,
  fetch:(url,options)=>{requests.push([url,options.credentials]);return Promise.resolve({ok:true,json:()=>Promise.resolve({projects:{example:'/api/docker-icon?source=compose&name=example'}})});},
  document:{currentScript:{src:'http://nas.test:18080/api/patch-custom/compose-icons/script.js'},
    readyState:'complete',body:{},querySelectorAll:()=>[image]},
  MutationObserver:function(){this.observe=()=>{};},setInterval:()=>{}};
vm.runInNewContext(SCRIPT,sandbox);
setImmediate(()=>process.stdout.write(JSON.stringify({requests,images})));
""".replace("SCRIPT", json.dumps(CLIENT_SCRIPT))
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10, check=True)
        result = json.loads(out.stdout)
        self.assertEqual(result["requests"], [["http://nas.test:18080/api/patch-custom/compose-icons/map", "include"]])
        self.assertEqual(result["images"], ["http://nas.test:18080/api/docker-icon?source=compose&name=example"])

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
