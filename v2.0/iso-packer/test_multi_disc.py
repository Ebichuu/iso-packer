"""Multi-disc folders (a TV season): one ISO per disc, plus the packing checks taken from makeiso."""
import copy
import json
import os
from contextlib import ExitStack
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import app
from test_support import setUpModule, tearDownModule  # noqa: F401


def make_disc(root: Path, payload: bytes = b"stream") -> Path:
    bdmv = root / "BDMV"
    for name in ("PLAYLIST", "CLIPINF", "STREAM"):
        (bdmv / name).mkdir(parents=True, exist_ok=True)
    (bdmv / "index.bdmv").write_bytes(b"index")
    (bdmv / "MovieObject.bdmv").write_bytes(b"movie")
    (bdmv / "STREAM" / "00000.m2ts").write_bytes(payload)
    return root


class MultiDiscBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.watch = self.root / "watch"
        self.output = self.root / "output"
        self.watch.mkdir()
        self.output.mkdir()
        self.cfg = copy.deepcopy(app.DEFAULT_CONFIG)
        self.cfg.update(watch_dir=str(self.watch), output_dir=str(self.output), cd2_transfer_enabled=False,
                        delete_source_after_success=True)
        self.data = {"items": {}, "active": None, "events": [], "cd2": {}}
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        for name, value in {"state": self.data, "save_state_locked": lambda: None, "log": lambda *_: None}.items():
            self.patches.enter_context(patch.object(app, name, value))


class DiscDiscoveryTests(MultiDiscBase):
    def test_season_folder_yields_each_disc_in_disc_order(self):
        season = self.watch / "Show.S01.2160p.BluRay@Site"
        for name in ("Disc10", "Disc2", "Disc1"):
            make_disc(season / name)
        film = make_disc(self.watch / "Film.2024" / "FILM_DISC")
        candidates = [str(path.relative_to(self.watch)) for path in app.get_candidates(self.watch, self.output)]
        self.assertEqual(candidates, ["Film.2024", "Show.S01.2160p.BluRay@Site/Disc1",
                                      "Show.S01.2160p.BluRay@Site/Disc2", "Show.S01.2160p.BluRay@Site/Disc10"])
        self.assertEqual(app.find_disc_dirs(film.parent), [film / "BDMV"])

    def test_three_levels_deep_and_a_disc_folders_own_subfolders_are_not_discs(self):
        show = self.watch / "Show"
        make_disc(show / "Season 1" / "Disc 1")
        make_disc(show / "Season 1" / "Disc 2")
        # A BDMV nested inside a disc (e.g. a bonus copy) must not count as another disc.
        make_disc(show / "Season 1" / "Disc 2" / "BDMV" / "STREAM" / "extra")
        roots = app.find_disc_roots(show)
        self.assertEqual([root.relative_to(show).as_posix() for root in roots], ["Season 1/Disc 1", "Season 1/Disc 2"])

    def test_names_and_volume_labels(self):
        season = self.watch / "Show.S01.2160p.BluRay@Site"
        disc = make_disc(season / "Disc1")
        self.assertEqual(app.disc_task_label(disc, self.cfg), "Show.S01.2160p.BluRay@Site - Disc1")
        self.assertEqual(app.iso_path_for(disc, self.output, self.cfg).name, "Show.S01.2160p.BluRay@Site - Disc1.iso")
        nested = make_disc(self.watch / "Show" / "Season 1" / "Disc 2")
        self.assertEqual(app.disc_task_label(nested, self.cfg), "Show - Season 1 - Disc 2")
        named = make_disc(season / "Show.S01.D2.2160p.BluRay@Site")
        self.assertEqual(app.disc_task_label(named, self.cfg), "Show.S01.D2.2160p.BluRay@Site")
        film = make_disc(self.watch / "Film.2024")
        self.assertEqual(app.iso_path_for(film, self.output, self.cfg).name, "Film.2024.iso")
        labels = {app.disc_volume_name(disc, self.cfg), app.disc_volume_name(nested, self.cfg)}
        self.assertTrue(all(len(label) <= 32 for label in labels))
        self.assertTrue(app.disc_volume_name(disc, self.cfg).endswith("_DISC1"))
        long_name = "片" * 120
        self.assertLessEqual(len(app.fit_name_bytes(long_name).encode("utf-8")), app.DISC_NAME_MAX_BYTES)

    def test_folder_stays_multi_disc_after_the_first_disc_is_removed(self):
        season = self.watch / "Show.S01"
        disc1 = make_disc(season / "Disc1")
        make_disc(season / "Disc2")
        app.track_disc_group(season.resolve(), {"connected": True, "copy_tasks": []})
        app.delete_source_if_configured(disc1, self.cfg)
        candidates = [path.name for path in app.get_candidates(self.watch, self.output)]
        self.assertEqual(candidates, ["Disc2"])
        self.assertTrue(season.exists())

    def test_last_disc_removes_the_folder(self):
        season = self.watch / "Show.S01"
        disc1 = make_disc(season / "Disc1")
        disc2 = make_disc(season / "Disc2")
        (season / "Show.S01.nfo").write_text("info", encoding="utf-8")
        app.delete_source_if_configured(disc1, self.cfg)
        self.assertTrue(season.exists())
        app.delete_source_if_configured(disc2, self.cfg)
        self.assertFalse(season.exists())

    def test_group_record_is_hidden_and_its_pull_blocks_every_disc(self):
        season = self.watch / "Show.S01"
        make_disc(season / "Disc1")
        make_disc(season / "Disc2")
        key = str(season.resolve())
        self.data["items"][key] = {"status": "waiting_cd2_pull", "pack_iso": True, "cd2_pull_source": "/115/Show.S01",
                                   "cd2_pull_dest": str(self.watch), "cd2_pull_mode": "external"}
        pull = {"kind": "copy", "source": "/115/Show.S01", "target": str(self.watch), "status": "1", "human": "复制中"}
        status = {"connected": True, "copy_tasks": [pull], "downloads": []}
        processed = []
        with patch.object(app, "fetch_cd2_uploads", return_value=({}, status)), \
             patch.object(app, "check_waiting_cd2_uploads"), patch.object(app, "reconcile_cd2_auto_pull_claims"), \
             patch.object(app, "maybe_auto_pull_cd2_candidate"), patch.object(app, "cd2_copy_task_matches_claim", return_value=True), \
             patch.object(app, "process_item", side_effect=lambda *a, **k: processed.append(a[0])):
            app.scan_once(dict(self.cfg, stable_seconds=0))
        self.assertFalse(self.data["items"][key]["pack_iso"])
        discs = {k: v for k, v in self.data["items"].items() if v.get("disc_group_root") == key}
        self.assertEqual(sorted(v["display_name"] for v in discs.values()), ["Show.S01 - Disc1", "Show.S01 - Disc2"])
        self.assertEqual({v["status"] for v in discs.values()}, {"waiting_cd2_pull"})
        self.assertEqual(processed, [])
        self.assertNotIn(key, app.visible_iso_items(self.data["items"]))


class DiscPackingTests(MultiDiscBase):
    def run_disc(self, disc, iso_bytes, validate=True):
        calls = {}

        def fake_run_iso(source, target, size, volume_name=""):
            calls["volume"] = volume_name
            target.write_bytes(iso_bytes)
            return SimpleNamespace(returncode=0, stderr="")

        with patch.object(app, "fetch_cd2_uploads", return_value=({}, {"connected": False})), \
             patch.object(app, "check_waiting_cd2_uploads"), \
             patch.object(app, "run_iso", side_effect=fake_run_iso), \
             patch.object(app, "validate_iso", return_value=validate), \
             patch.object(app, "enough_space", return_value=True):
            app.process_item(disc, self.cfg)
        return calls

    def test_one_disc_is_packed_under_the_season_name(self):
        disc = make_disc(self.watch / "Show.S01" / "Disc1")
        make_disc(self.watch / "Show.S01" / "Disc2")
        calls = self.run_disc(disc, b"x" * 1024)
        target = self.output / "Show.S01 - Disc1.iso"
        self.assertTrue(target.exists())
        self.assertTrue(calls["volume"].endswith("_DISC1"))
        self.assertEqual(self.data["items"][str(disc)]["status"], "done")
        self.assertFalse(disc.exists())
        self.assertTrue((self.watch / "Show.S01" / "Disc2").exists())

    def test_failed_check_leaves_no_iso_under_the_final_name(self):
        disc = make_disc(self.watch / "Film.2024", payload=b"s" * 4096)
        self.run_disc(disc, b"tiny")
        self.assertFalse((self.output / "Film.2024.iso").exists())
        self.assertFalse((self.output / "Film.2024.iso.partial").exists())
        item = self.data["items"][str(disc)]
        self.assertEqual(item["status"], "verify_failed")
        self.assertIn("ISO 比原盘目录小", item.get("failure_message") or json.dumps(item, ensure_ascii=False))
        self.assertTrue(disc.exists())

    def test_xorriso_failure_also_removes_the_partial_file(self):
        disc = make_disc(self.watch / "Film.2024")
        self.run_disc(disc, b"x" * 4096, validate=False)
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(self.data["items"][str(disc)]["status"], "verify_failed")

    def test_empty_stream_folder_is_not_ready(self):
        disc = make_disc(self.watch / "Film.2024")
        (disc / "BDMV" / "STREAM" / "00000.m2ts").unlink()
        ready, reason = app.disc_structure_ready(disc)
        self.assertFalse(ready)
        self.assertIn("STREAM", reason)

    def test_lowercase_video_ts_ifo_is_accepted(self):
        dvd = self.watch / "Old.Film" / "VIDEO_TS"
        dvd.mkdir(parents=True)
        (dvd / "video_ts.ifo").write_bytes(b"ifo")
        self.assertTrue(app.disc_structure_ready(dvd.parent)[0])

    def test_one_walk_matches_the_three_separate_walks(self):
        disc = make_disc(self.watch / "Film.2024")
        (disc / "BDMV" / "STREAM" / "00001.m2ts.part").write_bytes(b"p")
        self.assertEqual(app.scan_source_tree(disc), (app.size_of(disc), app.tree_signature(disc), app.has_partial_files(disc)))


class ReplacementTests(MultiDiscBase):
    def test_new_season_version_does_not_replace_another_season(self):
        s1 = app.parse_release_identity("Show.S01.V1.2160p.BluRay@Site")
        s2 = app.parse_release_identity("Show.S02.V2.2160p.BluRay@Site")
        s1v2 = app.parse_release_identity("Show.S01.V2.2160p.BluRay@Site")
        self.assertNotEqual(s1["identity_key"], s2["identity_key"])
        self.assertEqual(s1["identity_key"], s1v2["identity_key"])
        film = app.parse_release_identity("Film.2024.V2.2160p.BluRay@Site")
        self.assertTrue(film["identity_key"].endswith("|"))

    def test_disc_of_a_set_never_removes_other_isos(self):
        disc = make_disc(self.watch / "Show.S01.V2@Site" / "Disc1")
        make_disc(self.watch / "Show.S01.V2@Site" / "Disc2")
        (self.output / "Show.S01.V1@Site - Disc1.iso").write_bytes(b"old")
        target = app.iso_path_for(disc, self.output, self.cfg)
        self.assertEqual(app.find_replacement_iso_candidates(disc, target, self.cfg), [])


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        for name, value in {"APP_DIR": self.root, "CONFIG_PATH": self.root / "config.json",
                            "STATE_PATH": self.root / "state.json", "LOG_PATH": self.root / "iso-packer.log",
                            "_process_config": None, "login_failures": {}}.items():
            self.patches.enter_context(patch.object(app, name, value))
        self.patches.enter_context(patch.dict(os.environ, {"ISO_PACKER_DISABLE_AUTH": "0"}))
        app._config_cache.update(key=None, cfg=None)
        self.addCleanup(app._config_cache.update, key=None, cfg=None)

    def test_first_start_makes_a_random_password(self):
        cfg = app.load_config()
        password = (self.root / app.INITIAL_PASSWORD_FILE).read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(password), 12)
        self.assertTrue(app.verify_login_password(cfg, password))

    def test_unreadable_config_is_kept_and_never_leaves_the_console_open(self):
        (self.root / "config.json").write_text("{broken", encoding="utf-8")
        cfg = app.load_config()
        self.assertTrue(cfg["web_password_hash"])
        self.assertEqual(len(list(self.root.glob("config.json.broken-*"))), 1)

    def test_unreadable_state_is_kept(self):
        (self.root / "state.json").write_text("not json", encoding="utf-8")
        with patch.object(app, "state", {"items": {}}):
            app.load_state()
        self.assertEqual(len(list(self.root.glob("state.json.broken-*"))), 1)

    def test_config_is_read_from_disk_only_when_it_changed(self):
        app.load_config()
        with patch.object(app, "_load_config_unlocked", side_effect=AssertionError("re-read unchanged config")):
            app.load_config()
        cfg = app.load_config()
        cfg["scan_interval_seconds"] = 77
        app.save_config(cfg)
        self.assertEqual(app.load_config()["scan_interval_seconds"], 77)

    def test_login_locks_after_five_wrong_passwords(self):
        app.load_config()
        password = (self.root / app.INITIAL_PASSWORD_FILE).read_text(encoding="utf-8").strip()
        client = app.app.test_client()
        with patch.object(app, "start_worker_once"):
            for _ in range(app.LOGIN_FAILURE_LIMIT):
                self.assertIn("密码不正确", client.post("/login", data={"web_password": "nope"}).get_data(as_text=True))
            locked = client.post("/login", data={"web_password": password})
            self.assertEqual(locked.status_code, 429)
            app.login_failures.clear()
            self.assertEqual(client.post("/login", data={"web_password": password}).status_code, 302)

    def test_session_cookie_is_same_site(self):
        self.assertEqual(app.app.config["SESSION_COOKIE_SAMESITE"], "Lax")


if __name__ == "__main__":
    unittest.main()
