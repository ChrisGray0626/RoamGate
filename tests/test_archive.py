"""归档恢复、同名冲突和在线搜索分页。"""
import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from roamgate.app import worker_finished
from roamgate.archive import Archiver
from roamgate.audio import command, prepare
from roamgate.catalog import track_id, track_params
from roamgate.gateway import merge_songs
from roamgate.favorites import Favorites
from roamgate.lyrics import parse, synced
from roamgate.state import TrackStore
from tests import temporary_workspace

TRACK = {"source": "owned", "id": "1", "name": "测试", "artist": "歌手", "album": "专辑", "duration": 180}


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = temporary_workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = TrackStore(self.root)
        self.addCleanup(self.store.close)
        self.key = track_id(TRACK)
        self.worker = Archiver(self.store, None, None, self.root)

    def test_restricted_tracks_are_excluded(self):
        self.assertIsNone(track_params({**TRACK, "is_vip": True}))
        self.assertIsNone(track_params({**TRACK, "extra": {"preview_only": "1"}}))
        self.assertNotEqual(self.key, track_id({**TRACK, "source": "other"}))

    async def test_catalog_tags_and_duration(self):
        raw = self.root / "tone.part"
        await command("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                      "-metadata", "title=Test", "-metadata", "artist=Singer", "-metadata", "album=原专辑",
                      "-f", "flac", str(raw))
        track = {**TRACK, "name": "测试 (3D环绕版)", "duration": 1}
        audio, embedded, album_artist = await prepare(raw, track)
        self.assertFalse(embedded)
        self.assertEqual(album_artist, "歌手")
        output = await command("ffprobe", "-v", "error", "-show_entries", "format_tags",
                               "-of", "json", str(audio))
        tags = json.loads(output)["format"]["tags"]
        self.assertEqual((tags["title"], tags["artist"], tags["album"]), (track["name"], "歌手", "原专辑"))
        self.assertEqual({k.lower(): v for k, v in tags.items()}["album_artist"], "歌手")
        with self.assertRaisesRegex(ValueError, "时长不符"):
            await prepare(raw, TRACK)

    async def test_mp3_albumartist_fallback_and_explicit_catalog(self):
        for metadata, expected in (({}, "歌手"), ({"albumArtist": "目录专辑艺人"}, "目录专辑艺人")):
            with self.subTest(metadata=metadata):
                raw = self.root / "tone.part"
                await command("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                              "sine=duration=1", "-f", "mp3", str(raw))
                track = track_params({**TRACK, **metadata, "duration": 1})
                audio, _, album_artist = await prepare(raw, track)
                self.assertEqual(album_artist, expected)
                tags = json.loads(await command("ffprobe", "-v", "error", "-show_entries",
                                  "format_tags", "-of", "json", str(audio)))["format"]["tags"]
                self.assertEqual({k.lower(): v for k, v in tags.items()}["album_artist"], expected)

    def test_lyrics_timing_and_plain_text(self):
        lyrics = parse("[offset:-100]\n[00:02][00:00.5]重复行")
        self.assertEqual(lyrics["offset"], -100)
        self.assertEqual([line["start"] for line in lyrics["line"]], [500, 2000])
        self.assertEqual(parse("[ar:歌手]\n正文")["line"], [{"value": "正文"}])
        self.assertFalse(synced("正文"))
        self.assertIsNone(parse("[00:00]暂无歌词"))

    def test_legacy_lyrics_ambiguous(self):
        other = {**TRACK, "id": "2", "album": "新版"}
        self.store.remember({self.key: TRACK, track_id(other): other})
        self.assertIsNone(self.store.lyric_track("歌手", "测试"))

    async def test_embedded_lyrics_survive_archive(self):
        raw = self.root / "tone.part"
        lrc = "[00:00.25]内嵌测试"
        await command("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                      "-metadata", f"lyrics={lrc}", "-metadata", "ALBUMARTIST=合辑艺人", "-f", "flac", str(raw))
        track = {**TRACK, "duration": 1, "album_artist": "目录专辑艺人"}
        self.store.remember({self.key: track})
        self.worker.catalog = AsyncMock()
        with patch.object(self.worker, "download", return_value=await prepare(raw, track)):
            path = self.root / await self.worker.publish(self.key, track)
        self.assertEqual(path.relative_to(self.root).as_posix(), "合辑艺人 - 专辑/测试.flac")
        self.worker.catalog.lyrics.assert_not_awaited()
        self.assertFalse(path.with_suffix(".lrc").exists())
        output = await command("ffprobe", "-v", "error", "-show_entries", "format_tags",
                               "-of", "json", str(path))
        tags = {k.lower(): v for k, v in json.loads(output)["format"]["tags"].items()}
        self.assertIn(lrc, tags.values())
        self.assertEqual(tags.get("album_artist") or tags.get("albumartist"), "合辑艺人")

    def test_local_first_and_live_on_next_page(self):
        local = [{"id": "original", "title": "测试", "artist": "歌手", "album": "专辑", "duration": "180"}]
        live = {**TRACK, "id": "2", "name": "测试 (Live)"}
        tracks = [TRACK, live]
        self.assertEqual(merge_songs(local, tracks, self.worker, 0, 1), local)
        self.assertIsNone(self.store.track(track_id(live)))
        self.assertEqual(merge_songs(local, tracks, self.worker, 1, 1)[0]["id"], track_id(live))
        self.assertIsNotNone(self.store.track(track_id(live)))

    def test_missing_file_can_be_archived_again(self):
        self.store.remember({self.key: TRACK})
        self.store.record_file(self.key, "missing.flac")
        self.store.mark_archived(self.key, "gone")
        with patch.object(Path, "stat", side_effect=PermissionError):
            self.assertEqual(self.worker.resolve(self.key)["nav_id"], "gone")
        row = self.worker.resolve(self.key)
        self.assertEqual((row["status"], row["nav_id"], row["file"]), ("new", None, None))
        self.worker.enqueue(self.key)
        self.assertEqual(self.store.pending()["id"], self.key)

    def test_only_unique_path_repairs_failed_scan(self):
        self.store.remember({self.key: TRACK})
        self.store.record_file(self.key, "test.flac")
        self.store.mark_failed(self.key, "扫描失败")
        (self.root / "test.flac").touch()
        local = {"id": "native", "title": "测试", "artist": "歌手", "album": "专辑", "duration": 180}
        matching = dict(local, path="/music/test.flac")
        for rows in ([local], [matching, dict(matching, id="other")]):
            page = merge_songs(rows, [TRACK], self.worker, 0, 10)
            self.assertIn(self.key, [item["id"] for item in page])
            self.assertEqual(self.store.track(self.key)["status"], "failed")
        self.assertEqual(merge_songs([matching], [TRACK], self.worker, 0, 10), [matching])
        row = self.store.track(self.key)
        self.assertEqual((row["status"], row["nav_id"], row["error"]), ("done", "native", None))

    async def test_favorite_intent_survives_restart_without_credentials(self):
        self.store.remember({self.key: TRACK})
        self.store.mark_archived(self.key, "native")
        for username in ("admin", "listener"):
            self.store.set_pending_star(self.key, username, True)
        self.store.close()
        store = TrackStore(self.root)
        self.addCleanup(store.close)
        nav = AsyncMock()
        nav.admin.side_effect = [{"tokenInfo": {"username": "admin"}}, {"status": "ok"}]
        favorite = Favorites(store, nav)
        self.assertFalse(favorite.auth)
        async with favorite.lock:
            await favorite.sync()
        self.assertEqual([row["username"] for row in store.pending_stars()], ["listener"])
        nav.admin.assert_awaited_with("star", id="native")
        nav.checked.assert_not_awaited()
        # 另一账户重新认证后使用自己的凭据，不通过管理员 API。
        authenticator = {"u": "listener", "p": "fixture_only"}
        await favorite.context(authenticator)
        nav.checked.assert_awaited_with("star", {**authenticator, "id": "native"})
        self.assertFalse(store.pending_stars())
        self.assertFalse(favorite.auth)

    async def test_worker_failure_is_visible(self):
        with patch.object(self.store, "pending", side_effect=TypeError("unexpected")):
            task = asyncio.create_task(self.worker.run())
            with self.assertRaises(TypeError):
                await task
        with self.assertLogs("roamgate.app", "ERROR"):
            worker_finished(task, self.worker)
        self.assertTrue(self.worker.stopped)

    async def test_restart_and_scan_retry(self):
        self.store.remember({self.key: TRACK})
        self.store.enqueue(self.key)
        legacy = f"测试 [{self.key}].flac"
        self.store.record_file(self.key, legacy)
        (self.root / legacy).touch()
        self.store.close()
        store = TrackStore(self.root)
        self.addCleanup(store.close)
        nav = AsyncMock()
        nav.index.side_effect = [RuntimeError("扫描失败"), "native"]
        worker = Archiver(store, None, nav, self.root)
        worker.publish = AsyncMock()
        task = asyncio.create_task(worker.run())
        try:
            with self.assertLogs("roamgate.archive", "ERROR"):
                await asyncio.sleep(0)
            self.assertEqual(store.track(self.key)["status"], "failed")
            worker.enqueue(self.key)
            await asyncio.sleep(0)
            self.assertEqual(store.track(self.key)["nav_id"], "native")
            self.assertEqual(store.track(self.key)["file"], legacy)
            worker.publish.assert_not_called()
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_collision_does_not_claim_existing_file(self):
        self.store.remember({self.key: TRACK})
        worker = Archiver(self.store, None, None, self.root)
        source = self.root / "audio.flac"
        source.write_bytes(b"new")
        worker.download = AsyncMock(return_value=(source, False, "歌手"))
        target = self.root / "歌手 - 专辑" / "测试.flac"
        target.parent.mkdir()
        target.write_bytes(b"original")
        # 已有音频与同名歌词均不能被另一条归档覆盖或误用。
        alternate = target.parent / "测试 (2).mp3"
        alternate.write_bytes(b"another recording")
        sidecar = alternate.with_suffix(".lrc")
        sidecar.write_text("original lyrics", encoding="utf-8")
        worker.catalog = AsyncMock()
        worker.catalog.lyrics.return_value = "[00:00]新歌词"
        path = self.root / await worker.publish(self.key, TRACK)
        self.assertEqual(path.name, "测试 (3).flac")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(alternate.read_bytes(), b"another recording")
        self.assertEqual(sidecar.read_text(encoding="utf-8"), "original lyrics")
        self.assertEqual(path.with_suffix(".lrc").read_text(encoding="utf-8"), "[00:00]新歌词\n")
        self.assertEqual(self.store.track(self.key)["file"], path.relative_to(self.root).as_posix())

    async def test_failed_link_clears_pending_path(self):
        self.store.remember({self.key: TRACK})
        worker = Archiver(self.store, None, None, self.root)
        worker.download = AsyncMock(return_value=(self.root / "audio.flac", True, ""))
        with patch.object(Path, "hardlink_to", side_effect=PermissionError), self.assertRaises(PermissionError):
            await worker.publish(self.key, TRACK)
        self.assertIsNone(self.store.track(self.key)["file"])
