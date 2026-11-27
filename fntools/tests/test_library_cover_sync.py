"""媒体库封面同步（Emby → 飞牛）：计划、预演、上传读回、去重与还原（无网络）。"""

import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from clients.media import ApiResponse
from core import store as _store
from core.patch import PatchContext
from patches import library_cover_sync as lcs

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPEG = b"\xff\xd8\xff" + b"0" * 64


class FakeEmby:
    def __init__(self):
        self.libs = [{"name": "A1_欧美电影", "id": "3", "tag": "t1"},
                     {"name": "A2_华语电影", "id": "117", "tag": "t2"},
                     {"name": "无封面库", "id": "9", "tag": ""},
                     {"name": "仅Emby", "id": "10", "tag": "t3"}]
        self.images = {"3": PNG, "117": PNG + b"2"}
        self.downloads = 0
        self.reencoded = None

    def library_covers(self):
        return [dict(x) for x in self.libs]

    def download_image(self, item_id, image_type="Primary", *, tag="", max_width=2000, quality=90,
                       max_bytes=None, fmt=""):
        self.downloads += 1
        self.max_bytes = max_bytes
        self.formats = [*getattr(self, "formats", []), fmt]
        if fmt and self.reencoded is not None:
            return self.reencoded, "image/jpeg"
        return self.images.get(item_id), "image/png"


class FakeMedia:
    token = "t"
    base = "http://x"

    def __init__(self):
        self.libs = [("g1", "A1_欧美电影"), ("g2", "A2_华语电影"), ("g3", "无封面库"), ("g4", "飞牛独有")]
        self.posters = {g: {"poster_type": 0, "poster": "orig"} for g, _ in self.libs}
        self.uploads = 0
        self.drop_set = False

    def check_token(self):
        return True, ""

    def mdb_libraries(self):
        return [{"guid": g, "title": t} for g, t in self.libs]

    def upload_image(self, path, item_guid="", *, image_type="poster"):
        self.uploads += 1
        self.uploaded = Path(path).read_bytes()
        self.uploaded_name = Path(path).name
        assert self.uploaded.startswith((b"\x89PNG", b"\xff\xd8\xff"))
        return ApiResponse(True, 200, {"data": {"hash_path": f"h/{self.uploads}.png"}})

    def mdb_set_poster(self, guid, *, custom, poster=""):
        if not self.drop_set:
            self.posters[guid] = {"poster_type": 1 if custom else 0, "poster": poster}
        return ApiResponse(True, 200, {"code": 0})

    def mdb_get_poster(self, guid):
        return ApiResponse(True, 200, {"data": self.posters[guid]})


class CoverSyncTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.patch = lcs.LibraryCoverSync()
        self.media, self.emby = FakeMedia(), FakeEmby()
        cfg = {"emby_url": "http://e", "emby_token": "k", "media_token": "t"}
        patches = [
            patch.object(_store.CONFIG, "all", return_value=cfg),
            patch.object(_store.CONFIG, "get", side_effect=lambda k, d=None: cfg.get(k, d)),
            patch.object(_store, "patch_state", side_effect=lambda pid: self.state),
            patch.object(_store, "set_patch_state", side_effect=lambda pid, **kw: self.state.update(kw)),
            patch.object(_store, "update_patch_mapping",
                         side_effect=lambda pid, f, k, e: (self.state.setdefault(f, {}).pop(k, None)
                                                          if e is None else self.state.setdefault(f, {}).__setitem__(k, e))),
            patch.object(lcs.LibraryCoverSync, "_media", return_value=self.media),
            patch.object(lcs.LibraryCoverSync, "_emby", return_value=self.emby),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_plan_matches_by_name_without_downloading(self):
        plan = self.patch.build_plan({}, self.media, self.emby)
        by = {i["title"]: i for i in plan["items"]}
        self.assertEqual(by["A1_欧美电影"]["action"], "upload")
        self.assertEqual(by["无封面库"]["action"], "skip")
        self.assertEqual(by["飞牛独有"]["action"], "skip")
        self.assertEqual(plan["unmatched_emby"], ["仅Emby"])
        self.assertEqual(self.emby.downloads, 0)

    def test_dry_run_never_writes(self):
        res = self.patch.apply(PatchContext(dry_run=True, settings={}))
        self.assertTrue(res.ok)
        self.assertEqual((self.emby.downloads, self.media.uploads), (0, 0))
        self.assertEqual(self.media.posters["g1"]["poster_type"], 0)
        self.assertTrue(any("将同步" in a for a in res.actions))

    def test_sync_uploads_once_then_skips_unchanged_tag(self):
        first = self.patch.sync_once()
        self.assertEqual(sorted(first["synced"]), ["A1_欧美电影", "A2_华语电影"])
        self.assertEqual(self.media.posters["g1"], {"poster_type": 1, "poster": "h/1.png"})
        second = self.patch.sync_once()
        self.assertEqual(second["synced"], [])
        self.assertEqual(self.media.uploads, 2)
        self.assertEqual(self.emby.downloads, 2)

    def test_changed_tag_same_content_updates_tag_without_upload(self):
        self.patch.sync_once()
        self.emby.libs[0]["tag"] = "t1-new"
        result = self.patch.sync_once()
        self.assertEqual(result["synced"], [])
        self.assertEqual(self.media.uploads, 2)
        self.assertEqual(self.state["synced"]["g1"]["tag"], "t1-new")

    def test_changed_content_uploads_again(self):
        self.patch.sync_once()
        self.emby.libs[0]["tag"] = "t1-new"
        self.emby.images["3"] = PNG + b"changed"
        self.assertEqual(self.patch.sync_once()["synced"], ["A1_欧美电影"])

    def _oversized_covers(self):
        big = PNG + b"0" * lcs.MEDIA_UPLOAD_MAX_BYTES
        self.emby.images.update({"3": big, "117": big})
        return big

    def test_oversized_cover_is_reencoded_before_upload(self):
        big = self._oversized_covers()
        self.emby.reencoded = JPEG
        self.assertEqual(len(self.patch.sync_once()["synced"]), 2)
        self.assertEqual(self.media.uploaded, JPEG)
        self.assertTrue(self.media.uploaded_name.endswith(".jpg"), self.media.uploaded_name)
        self.assertIn("jpg", self.emby.formats)
        self.assertEqual(self.state["synced"]["g1"]["sha256"], hashlib.sha256(big).hexdigest())

    def test_reencoded_cover_is_not_uploaded_again_when_original_is_unchanged(self):
        self._oversized_covers()
        self.emby.reencoded = JPEG
        self.patch.sync_once()
        self.emby.libs[0]["tag"] = "t1-new"
        self.emby.reencoded = JPEG + b"different-encoder-output"
        self.assertEqual(self.patch.sync_once()["synced"], [])
        self.assertEqual(self.media.uploads, 2)

    def test_cover_still_oversized_after_reencode_is_not_uploaded(self):
        self._oversized_covers()
        self.emby.reencoded = b"\xff\xd8\xff" + b"0" * lcs.MEDIA_UPLOAD_MAX_BYTES
        result = self.patch.sync_once()
        self.assertEqual(result["synced"], [])
        self.assertIn("5MB", str(result["errors"]))
        self.assertEqual(self.media.uploads, 0)
        self.assertNotIn("g1", self.state.get("synced", {}))

    def test_invalid_download_is_reported_not_recorded(self):
        self.emby.images["3"] = b"<html>"
        result = self.patch.sync_once()
        self.assertEqual([e["title"] for e in result["errors"]], ["A1_欧美电影"])
        self.assertNotIn("g1", self.state.get("synced", {}))

    def test_readback_mismatch_is_error_and_not_recorded(self):
        self.media.drop_set = True
        result = self.patch.sync_once()
        self.assertEqual(len(result["errors"]), 2)
        self.assertFalse(self.state.get("synced"))

    def test_restore_default(self):
        self.patch.sync_once()
        res = self.patch.restore_default()
        self.assertEqual(sorted(res["restored"]), ["A1_欧美电影", "A2_华语电影"])
        self.assertEqual(self.media.posters["g1"]["poster_type"], 0)
        self.assertFalse(self.state["synced"])

    def test_apply_requires_emby_config(self):
        with patch.object(_store.CONFIG, "all", return_value={"media_token": "t"}):
            res = self.patch.apply(PatchContext(dry_run=True, settings={}))
        self.assertFalse(res.ok)

    def test_reapply_in_upgrade_callback_does_not_sync_inline(self):
        with patch.dict("os.environ", {"FNTOOLS_DEFER_SYNC": "1"}), \
             patch.object(lcs.LibraryCoverSync, "_start_worker"):
            res = self.patch.apply(PatchContext(dry_run=False, settings={}))
        self.assertTrue(res.ok)
        self.assertEqual((self.emby.downloads, self.media.uploads), (0, 0))


class PosterSyncDeferTests(unittest.TestCase):
    def test_emby_poster_sync_skips_inline_scan_in_upgrade_callback(self):
        from patches.emby_poster_sync import EmbyPosterSync
        poster = EmbyPosterSync()
        cfg = {"emby_url": "http://e", "emby_token": "k", "media_token": "t", "media_base": "http://m"}
        fake_emby = type("E", (), {"test": lambda s: (True, "ok"),
                                   "ensure_webhook": lambda s, u: (True, "ok")})()
        fake_media = type("M", (), {"token": "t", "base": "http://m",
                                    "check_token": lambda s: (True, "")})()
        with patch.dict("os.environ", {"FNTOOLS_DEFER_SYNC": "1"}), \
             patch.object(_store.CONFIG, "all", return_value=cfg), \
             patch.object(_store.CONFIG, "get", side_effect=lambda k, d=None: cfg.get(k, "tok")), \
             patch.object(_store, "set_patch_state"), \
             patch.object(EmbyPosterSync, "_emby", return_value=fake_emby), \
             patch.object(EmbyPosterSync, "_media", return_value=fake_media), \
             patch.object(EmbyPosterSync, "_start_worker"), \
             patch.object(EmbyPosterSync, "poll_once", side_effect=AssertionError("不应内联扫描")):
            res = poster.apply(PatchContext(dry_run=False, settings=cfg))
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any("推迟" in a for a in res.actions))


if __name__ == "__main__":
    unittest.main()

