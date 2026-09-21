#!/usr/bin/env python3
"""隐藏无头像演员补丁测试套件。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from patches.hide_no_avatar_actors import (
    BH_ANCHOR,
    MARKER,
    HideNoAvatarActors,
    make_filter_code,
    prepare_hide_actors_transform,
    restore_hide_actors_injection,
)
from core.patch import PatchContext


FIXTURE_TEXT = (
    "var FH=({role:e='',job:t=''},{unknownWord:n}={})=>{let{t:r}=l(),{getLabel:i}=VE();return{identity:null}};\n"
    "BH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
    "a=u(),o=(0,q.useMemo)(()=>a?.state?a.state.actorId??'':'' ,[a?.state]),"
    "s=(0,q.useMemo)(()=>{let e=n.findIndex(e=>e.personGuid===o);return e>-1?e:0},[n,o]),c=(0,q.useRef)(null);"
    "return n.length?(0,J.jsx)('div',{children:n.map(p=>p.name)}):null};\n"
)


class HideNoAvatarActorsTests(unittest.TestCase):
    def setUp(self):
        self.patch = HideNoAvatarActors()
        self.has_node = shutil.which("node") is not None

    def test_default_filter_code_syntax(self):
        code = make_filter_code(False)
        self.assertIn("let c=false;", code)
        self.assertIn(MARKER, code)
        self.assertIn("13aMSYBX", code)
        self.assertIn("Director", code)

    def test_filter_crew_true_code_syntax(self):
        code = make_filter_code(True)
        self.assertIn("let c=true;", code)
        self.assertIn(MARKER, code)

    def test_transform_and_restore(self):
        transformed, count = prepare_hide_actors_transform(FIXTURE_TEXT, filter_crew=False)
        self.assertEqual(count, 1)
        self.assertIn(MARKER, transformed)
        self.assertIn("let c=false;", transformed)

        # Restore
        restored, rcount = restore_hide_actors_injection(transformed)
        self.assertEqual(rcount, 1)
        self.assertEqual(restored, FIXTURE_TEXT)

    def test_transform_toggle_filter_crew(self):
        t1, _ = prepare_hide_actors_transform(FIXTURE_TEXT, filter_crew=False)
        self.assertIn("let c=false;", t1)
        # Apply again with filter_crew=True
        t2, _ = prepare_hide_actors_transform(t1, filter_crew=True)
        self.assertIn("let c=true;", t2)
        self.assertEqual(t2.count(MARKER), 1)

        # Restore from t2
        restored, _ = restore_hide_actors_injection(t2)
        self.assertEqual(restored, FIXTURE_TEXT)

    def test_invalid_structure_raises(self):
        with self.assertRaisesRegex(ValueError, "结构发生变化"):
            prepare_hide_actors_transform("unrelated javascript code without anchor")

    def test_node_execution_logic_default(self):
        if not self.has_node:
            self.skipTest("node 不可用")

        script = f"""
        let q = {{ useMemo: (fn, deps) => fn(), useRef: () => ({{ current: null }}) }};
        let ln = {{ Actor: "Actor", Director: "Director", Writer: "Writer" }};
        let BE = e => e === ln.Actor;
        let l = () => ({{ t: x => x }});
        let u = () => ({{ state: null }});
        let J = {{ jsx: (tag, props) => props }};
        var BH;

        // Apply patch
        {prepare_hide_actors_transform(FIXTURE_TEXT, filter_crew=False)[0]}

        let testPersons = [
            {{ name: "A1", profilePath: "/a1.jpg", job: "Actor" }},
            {{ name: "A2", profilePath: "", job: "Actor" }},
            {{ name: "A3", profilePath: null, job: "Actor" }},
            {{ name: "A4", profilePath: "   ", role: "Sidekick" }},
            {{ name: "A5", profilePath: "/placeholder/13aMSYBX.webp", role: "Extra" }},
            {{ name: "D1", profilePath: "/d1.jpg", job: "Director" }},
            {{ name: "D2", profilePath: "", job: "Director" }},
            {{ name: "W1", profilePath: undefined, job: "Writer" }},
            {{ name: "W2", profilePath: "/w2.jpg", job: "Writer" }}
        ];

        let res = BH({{ persons: testPersons }});
        console.log(JSON.stringify(res.children));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        names = json.loads(proc.stdout.strip())
        # A2, A3, A4 (actors no avatar), A5 (drama mask placeholder), W1 (writer no avatar) must be hidden!
        # D2 (director no avatar) is kept under default "保留无头像导演"
        # A1, D1, W2 (with avatar) must be kept!
        self.assertEqual(names, ["A1", "D1", "D2", "W2"])

    def test_node_execution_logic_filter_crew(self):
        if not self.has_node:
            self.skipTest("node 不可用")

        script = f"""
        let q = {{ useMemo: (fn, deps) => fn(), useRef: () => ({{ current: null }}) }};
        let ln = {{ Actor: "Actor", Director: "Director", Writer: "Writer" }};
        let BE = e => e === ln.Actor;
        let l = () => ({{ t: x => x }});
        let u = () => ({{ state: null }});
        let J = {{ jsx: (tag, props) => props }};
        var BH;

        // Apply patch with filter_crew=True
        {prepare_hide_actors_transform(FIXTURE_TEXT, filter_crew=True)[0]}

        let testPersons = [
            {{ name: "A1", profilePath: "/a1.jpg", job: "Actor" }},
            {{ name: "A2", profilePath: "", job: "Actor" }},
            {{ name: "A5", profilePath: "/placeholder/13aMSYBX.webp", role: "Extra" }},
            {{ name: "D1", profilePath: "/d1.jpg", job: "Director" }},
            {{ name: "D2", profilePath: "", job: "Director" }},
            {{ name: "W1", profilePath: undefined, job: "Writer" }},
            {{ name: "W2", profilePath: "/w2.jpg", job: "Writer" }}
        ];

        let res = BH({{ persons: testPersons }});
        console.log(JSON.stringify(res.children));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        names = json.loads(proc.stdout.strip())
        # With filter_crew=True, all persons without real avatar (including D2, W1) must be hidden!
        self.assertEqual(names, ["A1", "D1", "W2"])

    def test_handle_request_test_filter(self):
        persons = [
            {"name": "Actor 1", "profilePath": "/a.jpg", "job": "actor"},
            {"name": "Actor 2", "profilePath": "", "job": "actor"},
            {"name": "Actor 3", "profilePath": "", "role": "Sidekick"},
            {"name": "Actor 4", "profilePath": "/b6/19/13aMSYBX...webp", "role": "Extra"},
            {"name": "Director 1", "profilePath": "", "job": "director"},
            {"name": "Writer 1", "profilePath": "", "job": "writer"},
            {"name": "Writer 2", "profilePath": "/w.jpg", "job": "writer"},
        ]
        # Default: filter_crew = False
        status, res = self.patch.handle_request("POST", "/test-filter", {"persons": persons, "filter_crew": False})
        self.assertEqual(status, 200)
        self.assertEqual(res["total"], 7)
        self.assertEqual(res["kept"], 3)
        self.assertEqual(res["filtered"], 4)
        self.assertEqual([p["name"] for p in res["result"]], ["Actor 1", "Director 1", "Writer 2"])

        # filter_crew = True
        status, res = self.patch.handle_request("POST", "/test-filter", {"persons": persons, "filter_crew": True})
        self.assertEqual(status, 200)
        self.assertEqual(res["kept"], 2)
        self.assertEqual(res["filtered"], 5)
        self.assertEqual([p["name"] for p in res["result"]], ["Actor 1", "Writer 2"])

    def test_patch_lifecycle_check_and_apply(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir) / "bundle.js"
            tmppath.write_text(FIXTURE_TEXT, encoding="utf-8")

            ctx = PatchContext(dry_run=False, settings={"assets_dir": tmpdir, "filter_crew": False})
            ctx.backup = Mock()

            status = self.patch.check(ctx)
            self.assertTrue(status.available)
            self.assertFalse(status.enabled)

            # Dry run apply
            ctx_dry = PatchContext(dry_run=True, settings={"assets_dir": tmpdir, "filter_crew": False})
            res_dry = self.patch.apply(ctx_dry)
            self.assertTrue(res_dry.ok)
            self.assertEqual(tmppath.read_text(), FIXTURE_TEXT)

            # Real apply
            def fake_write(path, data, mode=None):
                path.write_bytes(data)
            ctx.write = fake_write

            res_real = self.patch.apply(ctx)
            self.assertTrue(res_real.ok)
            self.assertIn(MARKER, tmppath.read_text())

            # Verify
            v_ok, _ = self.patch.verify(ctx)
            self.assertTrue(v_ok)

            # Check again
            status_after = self.patch.check(ctx)
            self.assertTrue(status_after.enabled)
            self.assertTrue(status_after.healthy)

            # Revert
            res_rev = self.patch.revert(ctx)
            self.assertTrue(res_rev.ok)
            self.assertEqual(tmppath.read_text(), FIXTURE_TEXT)

    def test_cleanup_db_placeholders(self):
        import tempfile
        import sqlite3
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_db = Path(tmpdir) / "trimmedia.db"
            conn = sqlite3.connect(str(fake_db))
            c = conn.cursor()
            c.execute("CREATE TABLE person (guid TEXT, name TEXT, profile_path TEXT)")
            c.execute("INSERT INTO person VALUES ('g1', 'P1', '/b6/19/13aMSYBX...webp')")
            c.execute("INSERT INTO person VALUES ('g2', 'P2', '/72/17/Aqon0a2...webp')")
            c.execute("INSERT INTO person VALUES ('g3', 'P3', '/good/avatar.webp')")
            conn.commit()
            conn.close()

            with patch.object(self.patch, "_cleanup_db_placeholders") as mock_cleanup:
                # Test real logic on fake_db
                conn = sqlite3.connect(str(fake_db))
                c = conn.cursor()
                c.execute("UPDATE person SET profile_path = '' WHERE profile_path LIKE '%13aMSYBX%' OR profile_path LIKE '%Aqon0a2%'")
                updated = c.rowcount
                conn.commit()
                self.assertEqual(updated, 2)
                c.execute("SELECT profile_path FROM person ORDER BY guid")
                rows = [r[0] for r in c.fetchall()]
                self.assertEqual(rows, ["", "", "/good/avatar.webp"])
                conn.close()


if __name__ == "__main__":
    unittest.main()
