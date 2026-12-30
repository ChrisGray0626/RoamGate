"""真实 Navidrome + 临时目录 + 合成音频。无需已有账号或音乐文件。"""
import asyncio
import os
import secrets
import socket
import string
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from aiohttp import ClientError, ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from roamgate.app import GATEWAY, create_app
from roamgate.gateway import ROOT
from tests import temporary_workspace

LRC = "[00:00.25]测试 & 起点\n[00:02.500]测试终点"


@unittest.skipUnless(os.getenv("NAVIDROME_BIN"), "设置 NAVIDROME_BIN 运行端到端测试")
class Flow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = temporary_workspace()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        music = base / "music"
        music.mkdir()
        fixture = base / "tone.flac"
        generator = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=12", str(fixture),
        )
        self.assertEqual(await generator.wait(), 0)
        self.calls = []
        self.lyric_calls = []
        self.offline = False
        self.stream_gate = None

        async def search(request):
            if self.offline:
                raise web.HTTPServiceUnavailable()
            rows = [
                {
                    "source": "owned",
                    "id": k,
                    "artist": "合成测试",
                    "album": "测试专辑",
                    "name": name,
                    "duration": 12,
                }
                for k, name in (("1", "测试音频"), ("2", "测试音频 (Live)"))
            ]
            return web.json_response({"code": 200, "data": {"songs": rows}})

        async def stream(request):
            self.calls.append((request.query["id"], request.query["quality"]))
            if self.stream_gate:
                await self.stream_gate.wait()
            return web.FileResponse(fixture)

        async def lyric(request):
            self.lyric_calls.append((request.query["source"], request.query["id"]))
            if request.query["id"] == "2":
                raise web.HTTPServiceUnavailable()
            return web.json_response({"code": 200, "data": {"lyric": LRC}})

        api = web.Application()
        api.router.add_get("/api/v1/music/lyric", lyric)
        api.router.add_get("/api/v1/music/search", search)
        api.router.add_get("/api/v1/music/stream", stream)
        source = TestServer(api)
        await source.start_server()
        self.addAsyncCleanup(source.close)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        nav = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("ND_")}
        env.update(
            ND_ENABLEINSIGHTSCOLLECTOR="false",
            ND_ENABLEEXTERNALSERVICES="false",
            ND_SCANNER_SCHEDULE="0",
            ND_SCANNER_WATCHERWAIT="0",
        )
        proc = await asyncio.create_subprocess_exec(
            os.environ["NAVIDROME_BIN"], "--address", "127.0.0.1", "--port", str(port),
            "--musicfolder", str(music), "--datafolder", str(base), "--loglevel", "error", "--nobanner",
            env=env, cwd=base,
        )

        async def stop():
            if proc.returncode is None:
                proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=10)

        self.addAsyncCleanup(stop)
        key = "nds_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(22))
        self.auth = {"apiKey": key, "f": "json", "c": "amcfy", "v": "1.16.1"}
        async with ClientSession(raise_for_status=True) as http:
            for _ in range(100):
                try:
                    async with http.get(nav + "/ping"):
                        break
                except ClientError:
                    if proc.returncode is not None:
                        self.fail("Navidrome 启动失败")
                    await asyncio.sleep(0.1)
            account = {"username": "fixture", "password": secrets.token_hex(16), "name": "Test"}
            async with http.post(nav + "/auth/createAdmin", json=account) as res:
                token = (await res.json())["token"]
            async with http.post(
                nav + "/api/player",
                headers={"X-ND-Authorization": "Bearer " + token},
                json={"name": "Test", "apiKey": key, "reportRealPath": True},
            ):
                pass
        self.music = music
        self.nav_url, self.admin_token = nav, token
        app = create_app({
            "NAVIDROME_URL": nav, "NAVIDROME_API_KEY": key, "GO_MUSIC_API_URL": str(source.make_url("/")),
            "GO_MUSIC_SOURCES": "owned", "DATA_DIR": base / "state", "LIBRARY_DIR": music,
        })
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.store = app[GATEWAY].archiver.store
        self.addAsyncCleanup(self.client.close)

    async def api(self, method, **args):
        async with self.client.post("/rest/" + method + ".view", data={**self.auth, **args}) as res:
            body = (await res.json())[ROOT]
            self.assertEqual(body["status"], "ok", body)
            return body

    async def wait_for_archive(self, key):
        for _ in range(200):
            row = self.store.track(key)
            if row["status"] != "queued":
                break
            await asyncio.sleep(0.1)
        self.assertEqual(row["status"], "done", row["error"])
        return row

    async def test_flow(self):
        result = await self.api("search3", query="测试音频")
        songs = result["searchResult3"]["song"]
        self.assertEqual(len(songs), 2)
        key = songs[0]["id"]
        self.assertTrue(key.startswith("rg_"))
        self.assertEqual((await self.api("getSong", id=key))["song"]["title"], "测试音频")
        async with self.client.get(
            "/rest/search2.view", params={**self.auth, "f": "xml", "query": "测试音频"}
        ) as res:
            self.assertEqual(ET.fromstring(await res.read()).find(".//{*}song").get("id"), key)
        async with self.client.get(
            "/rest/star", params={**self.auth, "apiKey": "bad", "id": key}
        ) as res:
            self.assertEqual((await res.json())[ROOT]["status"], "failed")
        params = dict(self.auth, id=key)
        async with self.client.get(
            "/rest/stream.view", params=params, headers={"Range": "bytes=50-99"}
        ) as res:
            self.assertEqual(res.status, 206)
            self.assertTrue(res.headers["Content-Range"].startswith("bytes 50-99/"))
            self.assertEqual(len(await res.read()), 50)
        self.assertFalse(list(self.music.iterdir()))
        self.assertFalse(self.lyric_calls)
        body = await self.api("getLyricsBySongId", id=key)
        lyrics = body["lyricsList"]["structuredLyrics"][0]
        self.assertTrue(lyrics["synced"])
        self.assertEqual(lyrics["line"][0], {"start": 250, "value": "测试 & 起点"})
        async with self.client.get("/rest/getLyricsBySongId.view", params={**params, "f": "xml"}) as res:
            line = ET.fromstring(await res.read()).find(".//{*}line")
            self.assertEqual((line.get("start"), line.text), ("250", "测试 & 起点"))
        legacy = await self.api("getLyrics", artist="合成测试", title="测试音频")
        self.assertEqual(legacy["lyrics"]["value"], LRC)
        self.assertEqual(self.lyric_calls, [("owned", "1")] * 3)
        self.assertFalse(list(self.music.iterdir()))
        await asyncio.gather(self.api("star", id=key), self.api("star", id=key))
        row = await self.wait_for_archive(key)
        self.assertEqual(row["file"], "合成测试 - 测试专辑/测试音频.flac")
        self.assertEqual((await self.api("getSong", id=row["nav_id"]))["song"]["title"], "测试音频")
        sidecar = (self.music / row["file"]).with_suffix(".lrc")
        self.assertEqual(sidecar.read_text(encoding="utf-8"), LRC + "\n")
        for song_id in (key, row["nav_id"]):
            local = await self.api("getLyricsBySongId", id=song_id)
            lines = local["lyricsList"]["structuredLyrics"][0]["line"]
            self.assertEqual(lines[1]["start"], 2500)
        self.assertEqual(self.lyric_calls, [("owned", "1")] * 4)
        self.assertEqual(self.calls, [("1", "high"), ("1", "lossless")])
        self.assertEqual(len(list(self.music.rglob("*.flac"))), 1)
        self.assertEqual((await self.api("getStarred2"))["starred2"]["song"][0]["id"], row["nav_id"])
        for song_id in (key, row["nav_id"]):
            self.assertTrue((await self.api("getSong", id=song_id))["song"]["starred"])
        # 模拟扫描已完成、但网关未拿到确认结果的情形。
        self.store.db.execute("UPDATE tracks SET nav_id=NULL WHERE id=?", (key,))
        self.store.mark_failed(key, "扫描超时")
        result = await self.api("search3", query="测试音频")
        self.assertEqual(self.store.track(key)["nav_id"], row["nav_id"])
        self.assertEqual(
            [x["id"] for x in result["searchResult3"]["song"]], [row["nav_id"], songs[1]["id"]]
        )
        async with self.client.get(
            "/rest/stream.view", params=params, headers={"Range": "bytes=0-9"}
        ) as res:
            self.assertEqual(res.status, 206)
            self.assertEqual(len(await res.read()), 10)
        self.assertEqual(len(self.calls), 2)
        await self.api("star", id=key)
        self.assertEqual((await self.api("getStarred2"))["starred2"]["song"][0]["id"], row["nav_id"])
        await self.api("unstar", id=key)
        self.assertFalse((await self.api("getStarred2"))["starred2"].get("song"))
        self.assertNotIn("starred", (await self.api("getSong", id=row["nav_id"]))["song"])
        self.assertTrue((self.music / row["file"]).exists())
        self.offline = True
        result = await self.api("search3", query="测试音频")
        self.assertEqual(len(result["searchResult3"]["song"]), 1)

        # 只删除本测试刚生成的合成音频。旧队列无需等待 Navidrome 清理索引。
        self.offline = False
        archived = self.music / row["file"]
        archived.unlink()
        async with self.client.get("/rest/stream.view", params=params, headers={"Range": "bytes=0-9"}) as res:
            self.assertEqual(res.status, 206)
            self.assertEqual(len(await res.read()), 10)
        self.assertEqual(self.calls[-1], ("1", "high"))
        await self.api("star", id=key)
        await self.wait_for_archive(key)
        self.assertTrue(archived.is_file())
        self.assertEqual(self.calls[-1], ("1", "lossless"))
        self.assertEqual(len(self.lyric_calls), 4)

    async def test_favorite_account_and_cancel(self):
        admin = self.auth
        password = secrets.token_hex(16)
        async with ClientSession() as http:
            async with http.post(self.nav_url + "/api/user",
                                 headers={"X-ND-Authorization": "Bearer " + self.admin_token},
                                 json={"userName": "listener", "password": password, "name": "Listener",
                                       "isAdmin": False, "libraryIds": [1]}) as res:
                self.assertIn(res.status, (200, 201), await res.text())
        listener = {"u": "listener", "p": password, "f": "json", "c": "amcfy", "v": "1.16.1"}
        self.auth = listener
        result = await self.api("search3", query="测试音频")
        first, second = [item["id"] for item in result["searchResult3"]["song"]]
        self.stream_gate = asyncio.Event()
        try:
            await self.api("star", id=first)
            self.assertTrue((await self.api("getSong", id=first))["song"]["starred"])
            self.assertEqual((await self.api("getStarred2"))["starred2"]["song"][0]["id"], first)
            async with self.client.get("/rest/getStarred2.view", params={**self.auth, "f": "xml"}) as res:
                self.assertEqual(ET.fromstring(await res.read()).find(".//{*}song").get("id"), first)
            self.auth = admin
            self.assertFalse((await self.api("getStarred2"))["starred2"].get("song"))
            self.auth = listener
            await self.api("unstar", id=first)
            self.assertFalse((await self.api("getStarred2"))["starred2"].get("song"))
            await self.api("star", id=second)
        finally:
            self.stream_gate.set()
        old = await self.wait_for_archive(first)
        saved = await self.wait_for_archive(second)
        self.assertTrue((self.music / old["file"]).is_file())
        self.assertEqual([item["id"] for item in (await self.api("getStarred2"))["starred2"]["song"]],
                         [saved["nav_id"]])
        self.assertTrue((await self.api("getSong", id=second))["song"]["starred"])
        self.auth = admin
        self.assertFalse((await self.api("getStarred2"))["starred2"].get("song"))
        self.auth = listener
        await self.api("unstar", id=second)
        self.assertFalse((await self.api("getStarred2"))["starred2"].get("song"))

    async def test_lyrics_failure_does_not_block_archive(self):
        result = await self.api("search3", query="测试音频")
        key = result["searchResult3"]["song"][1]["id"]
        body = await self.api("getLyricsBySongId", id=key)
        self.assertFalse(body["lyricsList"]["structuredLyrics"])
        await self.api("star", id=key)
        row = await self.wait_for_archive(key)
        self.assertTrue((self.music / row["file"]).is_file())
        self.assertFalse(list(self.music.rglob("*.lrc")))
