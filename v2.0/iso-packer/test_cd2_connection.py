"""CD2 connection, pull and scan behaviour that must hold when CD2 is slow, restarts or forgets tasks."""
import copy
import os
import tempfile
import threading
import time
import unittest
from concurrent import futures
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import grpc
from google.protobuf import empty_pb2

import app
from clouddrive2_client.proto import clouddrive_pb2 as pb
from test_support import setUpModule, tearDownModule  # noqa: F401

SERVICE = "clouddrive.CloudDriveFileSrv"


class FakeCd2Server:
    """A real gRPC server answering a few CD2 calls, to test time limits and logins."""

    def __init__(self, copy_delay=0.0, expire_after=None):
        self.copy_delay = copy_delay
        self.expire_after = expire_after
        self.logins = 0
        self.copy_calls = 0
        handlers = {
            "GetToken": grpc.unary_unary_rpc_method_handler(
                self.get_token, request_deserializer=pb.GetTokenRequest.FromString,
                response_serializer=pb.JWTToken.SerializeToString),
            "GetCopyTasks": grpc.unary_unary_rpc_method_handler(
                self.get_copy_tasks, request_deserializer=empty_pb2.Empty.FromString,
                response_serializer=pb.GetCopyTaskResult.SerializeToString),
        }
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        self.server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(SERVICE, handlers),))
        self.port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()

    def get_token(self, request, context):
        self.logins += 1
        return pb.JWTToken(success=True, token=f"token-{self.logins}")

    def get_copy_tasks(self, request, context):
        self.copy_calls += 1
        token = dict(context.invocation_metadata()).get("authorization", "")
        if self.expire_after is not None and token == "Bearer token-1" and self.copy_calls > self.expire_after:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "token expired")
        time.sleep(self.copy_delay)
        return pb.GetCopyTaskResult()

    def stop(self):
        self.server.stop(0)


class Cd2ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cache = {"key": None, "client": None, "auth_mode": None, "last_error": None, "checked_at": None,
                      "last_success_at": None, "upload_map": {}, "upload_status": None}
        self.stack.enter_context(patch.object(app, "cd2_client_cache", self.cache))
        self.addCleanup(lambda: self.cache["client"] and self.cache["client"].close())

    def start(self, **kwargs):
        server = FakeCd2Server(**kwargs)
        self.addCleanup(server.stop)
        return server, {"cd2_api_enabled": True, "cd2_api_addr": f"127.0.0.1:{server.port}",
                        "cd2_auth_mode": "password", "cd2_api_username": "u", "cd2_api_password": "p"}

    def test_a_hung_cd2_call_ends_with_a_clear_message(self):
        server, cfg = self.start(copy_delay=3)
        client = app.get_cd2_client(cfg)
        with patch.object(app, "CD2_RPC_TIMEOUT_SECONDS", 0.5):
            started = time.monotonic()
            with self.assertRaises(grpc.RpcError) as raised:
                client.get_copy_tasks()
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(app.cd2_error_message(raised.exception), app.CD2_RPC_ERROR_MESSAGES["DEADLINE_EXCEEDED"])

    def test_expired_login_is_renewed_on_the_next_call(self):
        server, cfg = self.start(expire_after=1)
        client = app.get_cd2_client(cfg)
        client.get_copy_tasks()
        with self.assertRaises(grpc.RpcError):
            client.get_copy_tasks()
        renewed = app.get_cd2_client(cfg)
        self.assertIsNot(renewed, client)
        renewed.get_copy_tasks()
        self.assertEqual(server.logins, 2)
        self.assertIs(app.get_cd2_client(cfg), renewed)

    def test_settings_test_does_not_replace_the_running_connection(self):
        server, cfg = self.start()
        running = app.get_cd2_client(cfg)
        form = {"cd2_api_enabled": "1", "cd2_api_addr": "127.0.0.1:1", "cd2_auth_mode": "password",
                "cd2_api_username": "u", "cd2_api_password": "wrong"}
        with patch.object(app, "load_config", return_value=dict(cfg)), \
             patch.object(app, "apply_cd2_api_form", side_effect=lambda c, f: c.update(f)), \
             patch.dict(os.environ, {"ISO_PACKER_DISABLE_AUTH": "1"}), patch.object(app, "start_worker_once"):
            response = app.app.test_client().post("/api/cd2/test", data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIs(self.cache["client"], running)
        running.get_copy_tasks()

    def test_unreachable_cd2_is_retried_once_per_poll_interval(self):
        cfg = dict(app.DEFAULT_CONFIG, cd2_api_enabled=True, cd2_api_password="t", cd2_queue_poll_seconds=30)
        with patch.object(app, "connect_cd2_client", return_value=(None, "CD2 API 地址不可达")) as connect:
            first = app.fetch_cd2_uploads(cfg)[1]
            second = app.fetch_cd2_uploads(cfg)[1]
        self.assertEqual(connect.call_count, 1)
        self.assertFalse(first["connected"])
        self.assertEqual(second["last_error"], "CD2 API 地址不可达")


def remote_dir(path):
    return SimpleNamespace(name=path.rsplit("/", 1)[-1], fullPathName=path, isDirectory=True, writeTime="2026-12-01T00:00:00Z")


class FakeTreeClient:
    def __init__(self, tree):
        self.tree = tree
        self.listed = []

    def get_sub_files(self, path, force_refresh=False):
        self.listed.append(path)
        return [remote_dir(child) for child in self.tree.get(path, [])]


class RemoteSeasonTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = {"items": {}, "active": None, "events": [], "cd2": {}}
        for name, value in {"state": self.data, "save_state_locked": lambda: None, "cd2_remote_layout_cache": {}}.items():
            self.stack.enter_context(patch.object(app, name, value))
        self.cfg = dict(app.DEFAULT_CONFIG, cd2_api_enabled=True, cd2_remote_source_dirs=["/115/source"],
                        cd2_remote_scan_depth=1, watch_dir="/watch")
        self.tree = {
            "/115/source": ["/115/source/Film", "/115/source/Show.S01", "/115/source/Empty"],
            "/115/source/Film": ["/115/source/Film/BDMV"],
            "/115/source/Show.S01": ["/115/source/Show.S01/Disc1", "/115/source/Show.S01/Disc2"],
            "/115/source/Show.S01/Disc1": ["/115/source/Show.S01/Disc1/BDMV"],
            "/115/source/Show.S01/Disc2": ["/115/source/Show.S01/Disc2/BDMV"],
            "/115/source/Empty": ["/115/source/Empty/extras"],
        }

    def test_a_season_is_one_candidate_with_its_disc_count(self):
        client = FakeTreeClient(self.tree)
        payload = app.scan_cd2_remote_candidates(self.cfg, client=client)
        found = {candidate["path"]: candidate["disc_count"] for candidate in payload["candidates"]}
        self.assertEqual(found, {"/115/source/Film": 1, "/115/source/Show.S01": 2})
        self.assertEqual(app.cd2_disc_type_for_remote_path(client, "/115/source/Show.S01"), "BDMV")

    def test_unchanged_disc_folders_are_not_listed_again(self):
        client = FakeTreeClient(self.tree)
        app.scan_cd2_remote_candidates(self.cfg, client=client)
        client.listed.clear()
        app.scan_cd2_remote_candidates(self.cfg, client=client)
        # Only the root and the folder without discs are read again.
        self.assertEqual(sorted(client.listed), ["/115/source", "/115/source/Empty", "/115/source/Empty/extras"])


class MissingCopyTaskTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = {"items": {}, "active": None, "events": [], "cd2": {}}
        for name, value in {"state": self.data, "save_state_locked": lambda: None, "log": lambda *_: None}.items():
            self.stack.enter_context(patch.object(app, name, value))
        watch = Path(self.temp.name) / "watch"
        self.cfg = dict(app.DEFAULT_CONFIG, cd2_api_enabled=True, watch_dir=str(watch), cd2_remote_source_dirs=["/115/source"],
                        cd2_path_aliases=[{"local": str(watch), "remote": "/115/watch"}])
        self.claim_key = app.cd2_auto_pull_claim_key("/115/source/Film", "/115/watch")
        app.cd2_auto_pull_claims_locked()[self.claim_key] = {
            "source_path": "/115/source/Film", "dest_dir": "/115/watch", "mode": "auto", "status": "submitted",
            "local_path": str(watch / "Film"), "created_at": app.now(), "updated_at": app.now()}
        self.data["items"][str(watch / "Film")] = {"status": "waiting_cd2_pull", "cd2_pull_source": "/115/source/Film",
                                                                "cd2_pull_dest": "/115/watch", "cd2_pull_mode": "auto"}
        self.status = {"connected": True, "copy_tasks": [], "copy_tasks_complete": True}

    def claim(self):
        return app.cd2_auto_pull_claims_locked().get(self.claim_key)

    def run_with(self, sizes):
        def detail(request, metadata=None):
            if request.path not in sizes:
                raise RuntimeError("file not found")
            size, files = sizes[request.path]
            return SimpleNamespace(totalSize=size, totalFileCount=files)

        client = SimpleNamespace(stub=SimpleNamespace(GetFileDetailProperties=detail))
        with patch.object(app, "get_cd2_client", return_value=client):
            app.reconcile_cd2_auto_pull_claims(self.cfg, self.status)
            self.claim() and self.claim().update(missing_since="2000-01-01 00:00:00")
            app.reconcile_cd2_auto_pull_claims(self.cfg, self.status)

    def test_finished_copy_is_recognised_by_size(self):
        self.run_with({"/115/source/Film": (100, 3), "/115/watch/Film": (100, 3)})
        self.assertEqual(self.claim()["status"], "completed")
        item = self.data["items"][self.claim()["local_path"]]
        self.assertTrue(item["cd2_pull_finished_at"])

    def test_copy_that_never_happened_is_pulled_again(self):
        self.run_with({"/115/source/Film": (100, 3)})
        self.assertIsNone(self.claim())
        self.assertEqual(self.data["items"], {})
        self.assertFalse(app.cd2_pull_recent_failure("/115/source/Film"))

    def test_partial_copy_stops_for_a_person_to_check(self):
        self.run_with({"/115/source/Film": (100, 3), "/115/watch/Film": (40, 1)})
        self.assertEqual(self.claim()["status"], "failed")
        self.assertEqual(self.claim()["failure_code"], "cd2_copy_incomplete")
        self.assertEqual(app.cd2_auto_pull_active_count(), 0)

    def test_the_first_absence_only_starts_the_wait(self):
        with patch.object(app, "get_cd2_client") as client:
            app.reconcile_cd2_auto_pull_claims(self.cfg, self.status)
            app.reconcile_cd2_auto_pull_claims(self.cfg, self.status)
        client.assert_not_called()
        self.assertEqual(self.claim()["status"], "submitted")


class PauseAndPushTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = {"items": {}, "active": None, "events": [], "cd2": {}}
        for name, value in {"state": self.data, "save_state_locked": lambda: None, "log": lambda *_: None,
                            "cd2_push_scan_timers": {}}.items():
            self.stack.enter_context(patch.object(app, name, value))
        self.cfg = dict(app.DEFAULT_CONFIG, cd2_api_enabled=True, cd2_auto_pull_enabled=True,
                        cd2_remote_source_dirs=["/115/source"], cd2_remote_pull_dest_dir="/115/watch",
                        cd2_upload_manual_paused=True, enabled=True)
        self.stack.enter_context(patch.object(app, "_process_config", self.cfg))

    def test_auto_pull_waits_quietly_during_the_upload_pause(self):
        with patch.object(app, "controlled_cd2_remote_candidates") as scan:
            result = app.maybe_auto_pull_cd2_candidate(self.cfg, {"connected": True, "copy_tasks": []})
        scan.assert_not_called()
        self.assertFalse(result["created"])
        self.assertNotIn("pull", self.data["cd2"])

    def test_a_pull_refused_by_the_pause_is_not_a_failure(self):
        client = SimpleNamespace(get_sub_files=lambda path, force_refresh=False: [remote_dir(f"{path}/BDMV")],
                                 copy_file_safe=lambda *a, **k: None)
        with patch.object(app, "get_cd2_client", return_value=client):
            result, code = app.create_cd2_pull_task(self.cfg, "/115/source/Film", mode="manual")
        self.assertEqual(code, 409)
        self.assertIn("暂停", result["message"])
        self.assertFalse(app.cd2_pull_recent_failure("/115/source/Film"))
        self.assertEqual(app.cd2_auto_pull_claims_locked(), {})

    def test_upload_event_is_not_swallowed_by_a_waiting_file_check(self):
        started = []

        class RecordingTimer:
            def __init__(self, delay, function):
                self.delay = delay
                started.append(delay)

            def is_alive(self):
                return True

            def start(self):
                pass

        self.cfg["cd2_upload_manual_paused"] = False
        with patch.object(app.threading, "Timer", RecordingTimer):
            app.schedule_cd2_push_recheck(self.cfg, {"type": "FILE_SYSTEM_CHANGE", "path": "/115/source/Film"})
            app.schedule_cd2_push_recheck(self.cfg, {"type": "TRANSFER_TASK_STATUS"})
            app.schedule_cd2_push_recheck(self.cfg, {"type": "TRANSFER_TASK_STATUS"})
        self.assertEqual(started, [app.CD2_FILE_CHANGE_DELAY_SECONDS, 1.0])

    def test_two_scans_never_run_at_once(self):
        inside = threading.Event()
        release = threading.Event()
        calls = []

        def slow_scan(cfg):
            calls.append(cfg)
            inside.set()
            release.wait(5)

        with patch.object(app, "_scan_once", side_effect=slow_scan), patch.object(app, "scan_wakeup", threading.Event()) as wakeup:
            worker = threading.Thread(target=app.scan_once, args=(self.cfg,))
            worker.start()
            inside.wait(5)
            app.scan_once(self.cfg)
            release.set()
            worker.join(5)
        self.assertEqual(len(calls), 1)
        self.assertTrue(wakeup.is_set())

    def test_reading_a_file_does_not_hold_a_source_back(self):
        status = {"connected": True, "copy_tasks": [], "downloads": [{"kind": "download", "path": "/watch/Film/BDMV/STREAM/0.m2ts", "status": "downloading"}]}
        self.assertIsNone(app.cd2_pending_source_task(Path("/watch/Film"), status, self.cfg))


class PathMappingTests(unittest.TestCase):
    def test_cloud_mounted_at_root(self):
        cfg = {"cd2_path_aliases": [{"local": "/CloudNAS", "remote": "/"}]}
        self.assertEqual(app.cd2_local_path_to_remote("/CloudNAS/115/mkiso", cfg), "/115/mkiso")
        self.assertEqual(app.cd2_remote_path_for_refresh("/CloudNAS/115/mkiso", cfg), "/115/mkiso")
        self.assertTrue(app.remote_path_under("/115/source/Film", "/"))

    def test_nested_alias_wins_over_its_parent(self):
        cfg = {"cd2_path_aliases": [{"local": "/CloudNAS", "remote": "/"}, {"local": "/CloudNAS/115", "remote": "/115open"}]}
        self.assertEqual(app.cd2_local_path_to_remote("/CloudNAS/115/mkiso", cfg), "/115open/mkiso")

    def test_picked_local_pull_folder_becomes_a_cloud_path(self):
        cfg = {"cd2_path_aliases": [{"local": "/CloudNAS", "remote": "/"}], "cd2_remote_pull_dest_dir": "/CloudNAS/115/watch"}
        self.assertEqual(app.cd2_pull_dest_dir_from_cfg(cfg), "/115/watch")


class UploadQueueDuplicateAndFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = {"items": {}, "active": None, "events": [], "cd2": {}}
        self.cfg = copy.deepcopy(app.DEFAULT_CONFIG)
        self.cfg.update({
            "enabled": True,
            "watch_dir": str(self.root / "watch"),
            "output_dir": str(self.root / "output"),
            "cd2_transfer_enabled": True,
            "cd2_require_mount": False,
            "cd2_upload_schedule_enabled": False,
            "cd2_mount_root": str(self.root / "cloud"),
            "cd2_target_dir": str(self.root / "cloud" / "mkiso"),
            "cd2_path_aliases": [{"local": str(self.root / "cloud"), "remote": "/115"}],
            "delete_source_after_success": False,
        })
        for name, value in {
            "state": self.data,
            "_process_config": self.cfg,
            "save_state_locked": lambda: None,
            "log": lambda *_: None,
        }.items():
            self.stack.enter_context(patch.object(app, name, value))

    def _raw_upload(self, key, status, enum_value, current=0, total=10, path="/115/mkiso/Movie.iso", error=""):
        return SimpleNamespace(
            key=key, destPath=path, status=status, statusEnum=enum_value,
            transferedBytes=current, size=total, errorMessage=error,
        )

    def test_duplicate_path_prefers_active_upload_over_stale_error_or_finish_in_any_order(self):
        for stale_status, stale_enum in (("Error", 9), ("Finish", 5)):
            for reverse in (False, True):
                with self.subTest(stale=stale_status, reverse=reverse):
                    active = self._raw_upload("k-new", "Transfer", 3, current=4, total=10)
                    stale = self._raw_upload("k-old", stale_status, stale_enum, current=10 if stale_enum == 5 else 0, total=10, error="old err")
                    pages = [SimpleNamespace(uploadFiles=[active]), SimpleNamespace(uploadFiles=[stale])]
                    if reverse:
                        pages.reverse()
                    status = {"uploads": []}
                    upload_map = app.attach_cd2_upload_pages(status, pages)
                    self.assertEqual(len(status["uploads"]), 2)
                    chosen = upload_map["/115/mkiso/Movie.iso"]
                    self.assertEqual(chosen["key"], "k-new")
                    self.assertEqual(chosen["status_enum"], "3")

    def test_waiting_upload_ignores_excluded_old_error_and_tracks_reupload(self):
        target = self.root / "cloud" / "mkiso" / "Movie.iso"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 10)
        source_key = "/watch/Movie"
        binding = app.upload_control_binding(self.cfg)
        item = {
            "status": "waiting_cd2_upload",
            "target": str(target),
            "cd2_upload_claim": {
                "generation": "g2",
                "binding": binding,
                "source": source_key,
                "target": app.normalize_upload_path(str(target)),
                "expected_size": 10,
                "excluded_keys": ["k-old-err"],
            },
        }
        self.data["items"][source_key] = item
        old_err = {"key": "k-old-err", "path": "/115/mkiso/Movie.iso", "status": "Error", "status_enum": "9", "current": 0, "total": 10, "error": "old"}
        new_active = {"key": "k-new", "path": "/115/mkiso/Movie.iso", "status": "Transfer", "status_enum": "3", "current": 3, "total": 10, "error": ""}
        new_done = {"key": "k-new", "path": "/115/mkiso/Movie.iso", "status": "Finish", "status_enum": "5", "current": 10, "total": 10, "error": ""}

        # Before the re-upload appears, an excluded old Error must not fail the new task.
        app.check_waiting_cd2_uploads(
            self.cfg,
            {"/115/mkiso/Movie.iso": old_err},
            {"connected": True, "checked_at": "t1", "upload_queue_complete": True, "uploads": [old_err]},
        )
        self.assertEqual(item["status"], "waiting_cd2_upload")

        # When both old Error and new Transfer exist, the new upload is bound and tracked.
        app.check_waiting_cd2_uploads(
            self.cfg,
            {"/115/mkiso/Movie.iso": old_err},
            {"connected": True, "checked_at": "t2", "upload_queue_complete": True, "uploads": [new_active, old_err]},
        )
        self.assertEqual(item["status"], "waiting_cd2_upload")
        self.assertEqual(item["cd2_upload_claim"].get("upload_key"), "k-new")

        # When the bound upload finishes while old Error remains, it completes cleanly.
        app.check_waiting_cd2_uploads(
            self.cfg,
            {"/115/mkiso/Movie.iso": old_err},
            {"connected": True, "checked_at": "t3", "upload_queue_complete": True, "uploads": [old_err, new_done]},
        )
        self.assertEqual(item["status"], "transfer_done")

    def test_waiting_upload_fails_when_bound_reupload_errors_despite_old_finish(self):
        target = self.root / "cloud" / "mkiso" / "Movie.iso"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 10)
        source_key = "/watch/Movie"
        binding = app.upload_control_binding(self.cfg)
        item = {
            "status": "waiting_cd2_upload",
            "target": str(target),
            "cd2_upload_claim": {
                "generation": "g2",
                "binding": binding,
                "source": source_key,
                "target": app.normalize_upload_path(str(target)),
                "expected_size": 10,
                "excluded_keys": ["k-old-fin"],
                "upload_key": "k-new-err",
            },
        }
        self.data["items"][source_key] = item
        old_fin = {"key": "k-old-fin", "path": "/115/mkiso/Movie.iso", "status": "Finish", "status_enum": "5", "current": 10, "total": 10, "error": ""}
        new_err = {"key": "k-new-err", "path": "/115/mkiso/Movie.iso", "status": "Error", "status_enum": "9", "current": 2, "total": 10, "error": "disk full"}

        app.check_waiting_cd2_uploads(
            self.cfg,
            {"/115/mkiso/Movie.iso": old_fin},
            {"connected": True, "checked_at": "t1", "upload_queue_complete": True, "uploads": [old_fin, new_err]},
        )
        self.assertEqual(item["status"], "transfer_failed")
        self.assertEqual(item.get("failure_code"), "cd2_upload_failed")

    def _run_process_item_with_existing_target(self, responses):
        output_dir = Path(self.cfg["output_dir"])
        cd2_dir = Path(self.cfg["cd2_target_dir"])
        source = Path(self.cfg["watch_dir"]) / "Film.2026"
        (source / "BDMV" / "STREAM").mkdir(parents=True)
        (source / "BDMV" / "index.bdmv").write_bytes(b"idx")
        (source / "BDMV" / "MovieObject.bdmv").write_bytes(b"obj")
        (source / "BDMV" / "STREAM" / "00000.m2ts").write_bytes(b"video-data")
        output_dir.mkdir(parents=True, exist_ok=True)
        cd2_dir.mkdir(parents=True, exist_ok=True)
        iso_bytes = b"valid-iso-content-padding-32byte"
        target = output_dir / f"{source.name}.iso"
        existing_target = cd2_dir / target.name
        target.write_bytes(iso_bytes)
        existing_target.write_bytes(iso_bytes)
        app.record_output_provenance(source, target)

        calls = []

        def fake_fetch(_cfg):
            idx = min(len(calls), len(responses) - 1)
            calls.append(idx)
            return responses[idx]

        with patch.object(app, "fetch_cd2_uploads", side_effect=fake_fetch), \
             patch.object(app, "check_waiting_cd2_uploads"), \
             patch.object(app, "source_readiness_blocker", return_value=(None, None, None)), \
             patch.object(app, "validate_iso", return_value=True), \
             patch.object(app, "transfer_iso_to_mount", side_effect=AssertionError("should reuse existing target")):
            app._process_item(source, self.cfg)
        return source, target, existing_target, len(calls)

    def test_process_item_refreshes_upload_queue_before_assuming_existing_iso_done(self):
        target_name = "Film.2026.iso"
        remote_path = f"/115/mkiso/{target_name}"
        old_finish = {"key": "k1", "path": remote_path, "status": "Finish", "status_enum": "5", "current": 32, "total": 32}
        now_uploading = {"key": "k2", "path": remote_path, "status": "Transfer", "status_enum": "3", "current": 5, "total": 32}

        # Pre-pack snapshot saw Finish, but fresh post-pack check sees an active upload: must wait and keep local ISO.
        source, target, _existing, fetch_count = self._run_process_item_with_existing_target([
            ({remote_path: old_finish}, {"connected": True, "upload_queue_complete": True, "uploads": [old_finish]}),
            ({remote_path: now_uploading}, {"connected": True, "upload_queue_complete": True, "uploads": [old_finish, now_uploading]}),
        ])
        self.assertEqual(fetch_count, 2)
        self.assertEqual(self.data["items"][str(source)]["status"], "waiting_cd2_upload")
        self.assertTrue(target.exists())

    def test_process_item_uses_fresh_finish_after_packing(self):
        target_name = "Film.2026.iso"
        remote_path = f"/115/mkiso/{target_name}"
        was_uploading = {"key": "k1", "path": remote_path, "status": "Transfer", "status_enum": "3", "current": 5, "total": 32}
        now_finish = {"key": "k1", "path": remote_path, "status": "Finish", "status_enum": "5", "current": 32, "total": 32}

        # Pre-pack snapshot saw Transfer, fresh post-pack check sees Finish: completes and removes local duplicate.
        source, target, _existing, fetch_count = self._run_process_item_with_existing_target([
            ({remote_path: was_uploading}, {"connected": True, "upload_queue_complete": True, "uploads": [was_uploading]}),
            ({remote_path: now_finish}, {"connected": True, "upload_queue_complete": True, "uploads": [now_finish]}),
        ])
        self.assertEqual(fetch_count, 2)
        self.assertEqual(self.data["items"][str(source)]["status"], "transfer_done")
        self.assertFalse(target.exists())

    def test_process_item_keeps_files_when_a_failed_upload_sits_next_to_an_old_finish(self):
        remote_path = "/115/mkiso/Film.2026.iso"
        finish = {"key": "k1", "path": remote_path, "status": "Finish", "status_enum": "5", "current": 32, "total": 32}
        error = {"key": "k2", "path": remote_path, "status": "Error", "status_enum": "9", "current": 2, "total": 32}
        self.cfg["delete_source_after_success"] = True
        response = ({remote_path: finish}, {"connected": True, "upload_queue_complete": True, "uploads": [finish, error]})
        with patch.object(app, "cloud_iso_matches", return_value=(True, "")):
            source, target, existing, _ = self._run_process_item_with_existing_target([response])
        item = self.data["items"][str(source)]
        self.assertTrue(source.exists() and target.exists() and existing.exists())
        self.assertEqual((item["status"], item.get("failure_code")), ("transfer_failed", "target_exists"))

    def test_process_item_checks_the_cloud_copy_before_deleting_anything(self):
        remote_path = "/115/mkiso/Film.2026.iso"
        finish = {"key": "k1", "path": remote_path, "status": "Finish", "status_enum": "5", "current": 32, "total": 32}
        self.cfg["delete_source_after_success"] = True
        response = ({remote_path: finish}, {"connected": True, "upload_queue_complete": True, "uploads": [finish]})
        for index, result in enumerate([(False, "大小不一致"), (None, "没能刷新网盘目录")]):
            with self.subTest(result=result), patch.object(app, "cloud_iso_matches", return_value=result) as check:
                self.cfg["watch_dir"] = str(self.root / f"watch{index}")
                source, target, _existing, _ = self._run_process_item_with_existing_target([response])
                check.assert_called_once()
                self.assertTrue(source.exists() and target.exists())
                self.assertEqual(self.data["items"][str(source)]["status"], "transfer_failed")

    def _waiting_item(self, **claim):
        target = self.root / "cloud" / "mkiso" / "Movie.iso"
        item = {"status": "waiting_cd2_upload", "target": str(target), "delete_source_pending": True, "cd2_upload_claim": {
            "generation": "g1", "binding": app.upload_control_binding(self.cfg), "source": "/watch/Movie",
            "target": app.normalize_upload_path(str(target)), "expected_size": 10, "excluded_keys": [], **claim}}
        self.data["items"]["/watch/Movie"] = item
        return item

    def _check_at(self, clock, uploads=(), connected=True):
        status = {"connected": connected, "checked_at": f"t{clock}", "upload_queue_complete": True, "uploads": list(uploads)}
        with patch.object(app.time, "time", return_value=1_000_000.0 + clock):
            app.check_waiting_cd2_uploads(self.cfg, {entry["path"]: entry for entry in uploads}, status)

    def test_upload_gone_from_the_queue_stops_blocking_the_next_disc(self):
        item = self._waiting_item()
        self._check_at(0)
        self._check_at(1799)
        self.assertEqual(item["status"], "waiting_cd2_upload")
        self.assertTrue(app.previous_upload_pending(self.cfg))
        self._check_at(1800)
        self.assertEqual((item["status"], item["failure_code"]), ("transfer_failed", "cd2_upload_missing"))
        self.assertTrue(item["delete_source_pending"])
        self.assertIsNone(app.previous_upload_pending(self.cfg))
        # "Recheck" gets the full wait again.
        app.reset_task_for_recheck("/watch/Movie", self.cfg)
        self._check_at(1900)
        self.assertEqual(item["status"], "waiting_cd2_upload")

    def test_missing_upload_wait_restarts_when_seen_again_or_disconnected(self):
        active = {"key": "k1", "path": "/115/mkiso/Movie.iso", "status": "Transfer", "status_enum": "3", "current": 3, "total": 10}
        for middle in ({"uploads": [active]}, {"connected": False}):
            with self.subTest(middle=middle):
                item = self._waiting_item()
                self._check_at(0)
                self._check_at(1000, **middle)
                self._check_at(2000)
                self.assertEqual(item["status"], "waiting_cd2_upload")
                self._check_at(3800)
                self.assertEqual(item["status"], "transfer_failed")

    def test_finish_that_cannot_be_confirmed_stops_waiting(self):
        done = {"key": "k1", "path": "/115/mkiso/Movie.iso", "status": "Finish", "status_enum": "5", "current": 10, "total": 10}
        for claim in ({}, {"upload_key": "k1"}):
            with self.subTest(claim=claim), patch.object(app, "cloud_iso_matches", return_value=(None, "网盘目录里还没看到这个 ISO")):
                item = self._waiting_item(**claim)
                for clock in range(0, 1800, 300):
                    self._check_at(clock, [done])
                    self.assertEqual(item["status"], "waiting_cd2_upload")
                self._check_at(1800, [done])
                self.assertEqual((item["status"], item["failure_code"]), ("transfer_failed", "cd2_upload_missing"))


if __name__ == "__main__":
    unittest.main()
