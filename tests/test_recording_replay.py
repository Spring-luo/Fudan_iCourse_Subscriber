import importlib.util
from contextlib import chdir, closing
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.api.icourse import ICourseClient
from src.data.database import Database
from scripts import replay_transcripts as replay


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.vpn = Mock()
        self.client = ICourseClient(self.vpn)
        self.client.sign_video_url = Mock(return_value="signed-preview")
        self.primary = "https://icourse.fudan.edu.cn/main.mp4?auth_key=server-query"

    def response(self, data):
        r = Mock()
        r.json.return_value = data
        return r

    def setup_open(self, *, watch=True, owner="1", main=True, code=0):
        content = {"save_playback": {"contents": self.primary}} if main else {}
        row = {"sub_id": "2", "course_id": owner, "can_watch": watch,
               "sub_content": json.dumps(content)}
        self.vpn.get.side_effect = [
            self.response({"code": 0, "data": {
                "video_list": {"camera": {"preview_url": "https://example.test/camera.mp4"}}}}),
            self.response({"code": code, "list": [row]}),
        ]

    def test_main_replay_preferred_and_query_unchanged(self):
        self.setup_open()
        self.assertEqual(self.client.get_video_url("1", "2"), self.primary)
        self.client.sign_video_url.assert_not_called()

    def test_transient_non_json_is_retried_before_selecting_main(self):
        self.setup_open()
        original = list(self.vpn.get.side_effect)
        transient = self.response({})
        transient.json.side_effect = ValueError("HTML gateway response")
        self.vpn.get.side_effect = [transient, *original]
        with patch("src.api.icourse.time.sleep"):
            self.assertEqual(self.client.get_video_url("1", "2"), self.primary)
        self.assertEqual(self.vpn.get.call_count, 3)

    def test_persistent_non_json_stops_after_three_attempts(self):
        transient = self.response({})
        transient.json.side_effect = ValueError("HTML gateway response")
        self.vpn.get.return_value = transient
        with patch("src.api.icourse.time.sleep"):
            self.assertIsNone(self.client.get_video_url("1", "2"))
        self.assertEqual(self.vpn.get.call_count, 3)

    def test_watch_denial_stops_all_fallbacks(self):
        self.setup_open(watch=False)
        self.assertIsNone(self.client.get_video_url("1", "2"))
        self.client.sign_video_url.assert_not_called()

    def test_wrong_course_stops_fallback(self):
        self.setup_open(owner="other")
        self.assertIsNone(self.client.get_video_url("1", "2"))

    def test_primary_api_failure_stops_fallback(self):
        self.setup_open(code=5002)
        self.assertIsNone(self.client.get_video_url("1", "2"))

    def test_legacy_gate_is_respected_even_with_nested_url(self):
        self.vpn.get.return_value = self.response(
            {"code": 7001, "data": {"content": {"playback": {"url": self.primary}}}})
        self.assertIsNone(self.client.get_video_url("1", "2"))
        self.assertEqual(self.vpn.get.call_count, 1)

    def test_authorized_preview_remains_available_without_main(self):
        self.setup_open(main=False)
        self.assertEqual(self.client.get_video_url("1", "2"), "signed-preview")


class ReplayDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.source = Database(str(self.folder / "source.db"))
        self.addCleanup(self.source.conn.close)
        self.target = {"course_id": "1", "sub_title": "2026-12-21第1-2节",
                       "date": "2026-12-21", "course_title": "Demo"}
        self.source.upsert_course("1", "Demo", "Teacher")
        self.source.insert_lecture("2", "1", self.target["sub_title"], self.target["date"])
        self.source.insert_lecture("3", "1", "2026-12-20第1-2节", "2026-12-20")
        with self.source.conn:
            self.source.conn.execute(
                "UPDATE lectures SET transcript='original',summary='old summary',"
                "processed_at='2026-12-21T18:00:00',emailed_at='already sent'")
        self.row = replay.resolve(self.source.conn, self.target)
        self.stage = replay.stage_lecture(self.source.conn, self.folder / "stage.db", self.row)
        self.addCleanup(self.stage.conn.close)
        self.result = {"target_index": 0, "status": "success",
                       "source": "recording_asr", "sub_id": "2"}

    def finish_stage(self):
        with self.stage.conn:
            self.stage.conn.execute(
                "UPDATE lectures SET transcript=?,summary='fresh summary',"
                "processed_at='2026-12-22T18:00:00' WHERE sub_id='2'",
                (replay.SOURCE_NOTICE + "new speech",),
            )

    def test_isolation_preserves_original_cached_result(self):
        self.assertIsNone(self.stage.get_lecture("2")["transcript"])
        self.assertIsNone(self.stage.get_lecture("2")["summary"])
        self.assertEqual(self.source.get_lecture("2")["transcript"], "original")
        self.assertEqual(self.source.get_lecture("2")["summary"], "old summary")

    def test_plain_cached_transcript_is_not_a_completed_recording_receipt(self):
        self.assertIsNone(replay.completed_receipt(self.source.conn, self.row, 0))

    def test_resume_requires_the_published_recording_marker_and_matching_index(self):
        self.finish_stage()
        row = replay.resolve(self.stage.conn, self.target)
        receipt = {**self.result, "processed_at": row["processed_at"]}
        with self.stage.conn:
            self.stage.conn.execute("INSERT INTO meta(key,value) VALUES (?,?)",
                ("recording_replay:2", json.dumps(receipt)))
        self.assertEqual(replay.completed_receipt(self.stage.conn, row, 0), receipt)
        self.assertIsNone(replay.completed_receipt(self.stage.conn, row, 1))

    def test_success_updates_only_target_and_preserves_email_history(self):
        self.finish_stage()
        with patch.object(replay, "targets", return_value=[self.target]):
            replay.apply_success(self.source.conn, self.folder / "stage.db", self.result)
        updated = self.source.get_lecture("2")
        self.assertEqual(updated["summary"], "fresh summary")
        self.assertEqual(updated["emailed_at"], "already sent")
        self.assertEqual(self.source.get_lecture("3")["summary"], "old summary")

    def test_failed_result_never_replaces_original(self):
        self.finish_stage()
        bad = {**self.result, "status": "failed"}
        with self.assertRaises(ValueError):
            replay.apply_success(self.source.conn, self.folder / "stage.db", bad)
        self.assertEqual(self.source.get_lecture("2")["summary"], "old summary")

    def test_unmarked_transcript_is_rejected(self):
        self.finish_stage()
        with self.stage.conn:
            self.stage.conn.execute("UPDATE lectures SET transcript='unverified'")
        with patch.object(replay, "targets", return_value=[self.target]), self.assertRaises(ValueError):
            replay.apply_success(self.source.conn, self.folder / "stage.db", self.result)

    def test_newer_remote_result_is_preserved(self):
        self.finish_stage()
        with self.source.conn:
            self.source.conn.execute("UPDATE lectures SET processed_at='2026-12-23T18:00:00'")
        with patch.object(replay, "targets", return_value=[self.target]), self.assertRaises(ValueError):
            replay.apply_success(self.source.conn, self.folder / "stage.db", self.result)
        self.assertEqual(self.source.get_lecture("2")["summary"], "old summary")

    def test_ambiguous_title_is_rejected(self):
        self.source.insert_lecture("4", "1", self.target["sub_title"], self.target["date"])
        with self.assertRaises(ValueError):
            replay.resolve(self.source.conn, self.target)

    def test_manifest_contains_exactly_the_audited_targets(self):
        rows = replay.targets()
        self.assertEqual(len(rows), 47)
        self.assertTrue(all(r["previous_source"] in {"official", "official_partial"} for r in rows))

    def test_known_sub_id_resolves_a_duplicate_without_crossing_ownership(self):
        self.source.insert_lecture("4", "1", self.target["sub_title"], self.target["date"])
        target = {**self.target, "preferred_sub_id": "2"}
        self.assertEqual(replay.resolve(self.source.conn, target)["sub_id"], "2")

    def test_encrypted_worker_artifact_can_be_reassembled(self):
        self.finish_stage()
        self.stage.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with patch.dict(os.environ, {"STUID": "test-user", "UISPSW": "test-password"}):
            replay.encode(self.folder / "stage.db", self.folder / "encrypted")
            replay.decode(self.folder / "encrypted", self.folder / "restored.db")
        with closing(sqlite3.connect(self.folder / "restored.db")) as restored:
            row = replay.resolve(restored, self.target)
            self.assertEqual(row["transcript"], replay.SOURCE_NOTICE + "new speech")
            self.assertEqual(row["emailed_at"], "already sent")


class PublicationTests(unittest.TestCase):
    def test_fast_forward_preserves_other_files_and_rejects_a_stale_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origin, repo = root / "origin.git", root / "repo"
            def command(*args):
                return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)
            command("init", "--bare", str(origin))
            command("init", str(repo))
            with chdir(repo):
                Path("data/shards").mkdir(parents=True)
                Path("README.md").write_text("keep", encoding="utf-8")
                Path("data/icourse-index.enc").write_bytes(b"old encrypted index")
                Path("data/shards/old.enc").write_bytes(b"old encrypted shard")
                command("add", ".")
                command("-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-m", "original")
                command("branch", "-M", "data")
                command("remote", "add", "origin", str(origin))
                command("push", "origin", "data")
                parent = command("rev-parse", "HEAD").decode().strip()
                encrypted = root / "encrypted"
                (encrypted / "shards").mkdir(parents=True)
                (encrypted / "icourse-index.enc").write_bytes(b"new encrypted index")
                (encrypted / "shards/new.enc").write_bytes(b"new encrypted shard")
                commit = replay.commit_state(encrypted, parent)
                self.assertEqual(command("show", commit + ":README.md"), b"keep")
                paths = command("ls-tree", "-r", "--name-only", commit).decode()
                self.assertIn("data/shards/new.enc", paths)
                self.assertNotIn("data/shards/old.enc", paths)
                (encrypted / "icourse-index.enc").write_bytes(b"different stale update")
                with self.assertRaises(subprocess.CalledProcessError):
                    replay.commit_state(encrypted, parent)
                remote = command("ls-remote", "origin", "refs/heads/data").decode()
                self.assertTrue(remote.startswith(commit))


class RecordingOnlyTests(unittest.TestCase):
    def test_cached_transcript_and_official_fallback_are_both_bypassed(self):
        # Stub optional media engines; exercise the real runner's source selection.
        fake_ppt = types.ModuleType("src.pipeline.ppt_pipeline")
        fake_ppt.PPTPipeline = Mock()
        fake_asr = types.ModuleType("src.ai.transcriber")
        fake_asr.IncompleteAudioError = type("IncompleteAudioError", (RuntimeError,), {})
        fake_asr.NoAudioStreamError = type("NoAudioStreamError", (RuntimeError,), {})
        fake_bucketer = types.ModuleType("src.ai.bucketer")
        with patch.dict(sys.modules, {"src.pipeline.ppt_pipeline": fake_ppt,
                                     "src.ai.transcriber": fake_asr,
                                     "src.ai.bucketer": fake_bucketer}):
            spec = importlib.util.spec_from_file_location(
                "recording_runner_test", Path(__file__).parents[1] / "src/pipeline/lecture_runner.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        client, db, scheduler, reporter = Mock(), Mock(), Mock(), Mock()
        scheduler.audio_downloader.get.return_value = None
        db.get_lecture.return_value = {"transcript": "cached official"}
        runner = module.LectureRunner(client, db, scheduler, Mock(), Mock(), reporter,
                                      recording_only=True)
        with patch.object(module.config, "use_official_transcript_for", return_value=True):
            result = runner._get_transcript({"transcript": "cached official"}, "1", "2")
        self.assertEqual(result, (None, None, False))
        client.get_transcript_segments.assert_not_called()
        scheduler.audio_downloader.schedule.assert_called_once()
        self.assertTrue(runner._needs_audio("1", "2"))


if __name__ == "__main__":
    unittest.main()
