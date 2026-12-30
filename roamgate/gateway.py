"""处理单曲搜索和在线 ID，其余请求交给 Navidrome。"""
import json
import logging
import re
from xml.etree import ElementTree as ET

from aiohttp import ClientError, web
from multidict import MultiDict

from .catalog import same_recording, song
from .lyrics import parse

log = logging.getLogger(__name__)
NS = "http://subsonic.org/restapi"
ET.register_namespace("", NS)
ROOT = "subsonic-response"
REQUEST_HEADERS = ("Range", "If-Range", "If-None-Match", "If-Modified-Since", "User-Agent")
MEDIA_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges",
                 "Content-Disposition", "ETag", "Last-Modified", "Cache-Control", "Content-Encoding")


def attrs(data):
    return {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in data.items()}


def response(fmt, error=None, track=None, starred=None):
    root = {"status": "failed" if error else "ok", "version": "1.16.1"}
    if error:
        root["error"] = {"code": error[0], "message": error[1]}
    elif track:
        root["song"] = song(track)
        if starred:
            root["song"]["starred"] = starred
    if fmt == "json":
        return web.json_response({ROOT: root})
    node = ET.Element(ROOT, xmlns=NS, status=root["status"], version=root["version"])
    for key in ("error", "song"):
        if key in root:
            ET.SubElement(node, key, attrs(root[key]))
    return web.Response(body=ET.tostring(node, encoding="utf-8"), content_type="application/xml")


def lyric_response(fmt, method, track, text):
    root = {"status": "ok", "version": "1.16.1"}
    node = ET.Element(ROOT, xmlns=NS, **root)
    lyrics = parse(text)
    if method == "getLyrics":
        fields = {"artist": track["artist"], "title": track["name"]}
        value = text if lyrics else ""
        root["lyrics"] = {**fields, "value": value}
        ET.SubElement(node, "lyrics", fields).text = value
    else:
        entries = []
        listing = ET.SubElement(node, "lyricsList")
        if lyrics:
            lyrics.update(displayArtist=track["artist"], displayTitle=track["name"])
            entries.append(lyrics)
            if fmt == "xml":
                fields = attrs({k: v for k, v in lyrics.items() if k != "line"})
                entry = ET.SubElement(listing, "structuredLyrics", fields)
                for line in lyrics["line"]:
                    start = {"start": str(line["start"])} if "start" in line else {}
                    ET.SubElement(entry, "line", start).text = line["value"]
        root["lyricsList"] = {"structuredLyrics": entries}
    if fmt == "json":
        return web.json_response({ROOT: root})
    return web.Response(body=ET.tostring(node, encoding="utf-8"), content_type="application/xml")


async def relay(request, upstream):
    headers = {k: upstream.headers[k] for k in MEDIA_HEADERS if k in upstream.headers}
    out = web.StreamResponse(status=upstream.status, headers=headers)
    try:
        await out.prepare(request)
    except ConnectionError:
        return out
    if request.method != "HEAD":
        async for data in upstream.content.iter_chunked(65536):
            # 切歌或拖动进度可能关闭旧连接。只处理下游断连，让上游读取错误正常传播。
            try:
                await out.write(data)
            except ConnectionError:
                break
    return out


def online_search(method, params):
    # 空查询用于客户端整库同步，指定库的搜索也不混入在线歌曲。
    # 合并分页需要从第一页读取本地结果，大批量和深分页请求直接交给 Navidrome。
    return (method in ("search2", "search3") and params.get("f", "xml") in ("json", "xml")
            and params.get("query", "").strip(' "\t\r\n') and "musicFolderId" not in params
            and 0 < int(params.get("songCount", 20)) <= 500
            and 0 <= int(params.get("songOffset", 0)) <= 5000)


def merge_songs(local, tracks, archiver, offset, count):
    """同一录音优先本地。每两首本地曲目穿插一首在线曲目，合并后再分页。"""
    online = []
    candidates = {}
    local_ids = {row["id"] for row in local}
    for track in tracks:
        item = song(track)
        key = item["id"]
        if key in candidates:
            continue
        saved = archiver.resolve(key, local)
        if saved and saved["nav_id"] in local_ids:
            continue
        # 文件已发布但路径尚未核实，保留在线红心供用户重试扫描。
        retry = saved and saved["status"] == "failed" and saved["file"]
        if not retry and any(same_recording(item, row) for row in local + online):
            continue
        candidates[key] = track
        online.append(item)
        if len(online) == offset + count:
            break

    merged = []
    for i in range(max((len(local) + 1) // 2, len(online))):
        merged.extend(local[2 * i:2 * i + 2])
        merged.extend(online[i:i + 1])
    page = merged[offset:offset + count]
    archiver.store.remember({row["id"]: candidates[row["id"]] for row in page if row["id"] in candidates})
    return page


class Gateway:
    def __init__(self, nav, catalog, archiver):
        self.nav = nav
        self.catalog = catalog
        self.archiver = archiver
        self.favorites = archiver.favorites

    async def handle(self, request):
        method = request.match_info["method"].removesuffix(".view")
        if not re.fullmatch("[A-Za-z0-9]+", method):
            raise web.HTTPNotFound()
        params = MultiDict(request.query)
        if request.method == "POST":
            params.extend(await request.post())
        headers = {k: request.headers[k] for k in REQUEST_HEADERS if k in request.headers}
        fmt = params.get("f", "xml")
        try:
            user = None
            if method in ("getStarred", "getStarred2", "getSong", "search2", "search3"):
                user = await self.favorites.context(params)
            if online_search(method, params):
                return await self.search(method, params, fmt, user)
            if user and method in ("getStarred", "getStarred2") and fmt in ("json", "xml"):
                async with self.favorites.lock:
                    return await self.starred(method, params, fmt, user)
            ids = params.getall("id", [])
            if any(key.startswith("rg_") for key in ids):
                if len(ids) != 1:
                    return response(fmt, (0, "在线歌曲仅支持单曲操作"))
                if method == "getSong":
                    async with self.favorites.lock:
                        return await self.online(request, method, params, headers, fmt, user)
                return await self.online(request, method, params, headers, fmt, user)
            if (method == "getLyrics" and not ids and fmt in ("json", "xml")
                    and params.get("artist") and params.get("title")):
                return await self.legacy_lyrics(params, fmt)
            if method == "unstar" and ids and self.archiver.store.pending_stars():
                try:
                    name, creds = await self.favorites.identity(params)
                except (ClientError, TimeoutError, RuntimeError, ValueError):
                    return await self.forward(request, method, params, headers)
                async with self.favorites.lock:
                    for row in self.archiver.store.pending_stars(name):
                        if row["nav_id"] in ids:
                            self.archiver.store.set_pending_star(row["id"], name, False)
                    self.favorites.prune(name)
                    return await self.forward(request, method, params, headers)
            return await self.forward(request, method, params, headers)
        except (ClientError, TimeoutError):
            raise web.HTTPBadGateway(text="上游服务不可用") from None
        except (ValueError, ET.ParseError):
            return response(fmt, (0, "参数或上游响应格式错误"))

    async def forward(self, request, method, params, headers):
        async with self.nav.call(method, params, headers) as res:
            return await relay(request, res)

    async def legacy_lyrics(self, params, fmt):
        # 先由 Navidrome 认证并查本地歌词。仅在成功但缺词时回退到在线目录。
        async with self.nav.call("getLyrics", params) as res:
            raw = await res.read()
            original = web.Response(body=raw, status=res.status, content_type=res.content_type)
            if res.status != 200:
                return original
        if fmt == "json":
            root = json.loads(raw)[ROOT]
            value = (root.get("lyrics") or {}).get("value")
        else:
            root = ET.fromstring(raw)
            value = root.findtext("{*}lyrics")
        if root.get("status") != "ok" or (value or "").strip():
            return original
        track = self.archiver.store.lyric_track(params["artist"], params["title"])
        if not track:
            return original
        return lyric_response(fmt, "getLyrics", track, await self.catalog.lyrics(track))

    async def starred(self, method, params, fmt, user):
        async with self.nav.call(method, params) as res:
            raw = await res.read()
            original = web.Response(body=raw, status=res.status, content_type=res.content_type)
            if res.status != 200:
                return original
        name = "starred2" if method == "getStarred2" else "starred"
        pending = [dict(song(json.loads(row["body"])), starred=row["starred"])
                   for row in self.archiver.store.pending_stars(user) if not row["nav_id"]]
        if not pending:
            return original
        if fmt == "json":
            document = json.loads(raw)
            root = document[ROOT]
            if root["status"] != "ok":
                return original
            listing = root.setdefault(name, {})
            songs = listing["song"] = listing.get("song") or []
            present = {item["id"] for item in songs}
            songs.extend(item for item in pending if item["id"] not in present)
            return web.json_response(document)
        document = ET.fromstring(raw)
        if document.get("status") != "ok":
            return original
        listing = document.find("{*}" + name)
        if listing is None:
            listing = ET.SubElement(document, "{" + NS + "}" + name)
        present = {node.get("id") for node in listing.findall("{*}song")}
        for item in pending:
            if item["id"] not in present:
                ET.SubElement(listing, "{" + NS + "}song", attrs(item))
        return web.Response(body=ET.tostring(document, encoding="utf-8"), content_type="application/xml")

    async def online(self, request, method, params, headers, fmt, user=None):
        # 在线请求不会自然经过 Navidrome，先用客户端本人的凭据验证身份。
        async with self.nav.call("ping", params) as check:
            raw = await check.read()
            if check.status != 200:
                return web.Response(body=raw, status=check.status, content_type=check.content_type)
            status = json.loads(raw)[ROOT]["status"] if fmt == "json" else ET.fromstring(raw).get("status")
            if status != "ok":
                return web.Response(body=raw, content_type=check.content_type)

        key = params["id"]
        row = self.archiver.resolve(key)
        if not row:
            return response(fmt, (70, "在线条目已过期，请重新搜索"))
        if method in ("star", "unstar"):
            try:
                name, creds = await self.favorites.identity(params, authenticated=True)
            except (ClientError, TimeoutError, RuntimeError, ValueError):
                return response(fmt, (0, "无法确认收藏账户"))
            async with self.favorites.lock:
                row = self.archiver.resolve(key)
                if row["nav_id"]:
                    # 归档后的旧在线 ID 仍保留真正的收藏与取消能力。
                    params["id"] = row["nav_id"]
                    self.archiver.store.set_pending_star(key, name, False)
                    self.favorites.prune(name)
                    return await self.forward(request, method, params, headers)
                if method == "star" and self.archiver.stopped:
                    return response(fmt, (0, "归档任务已停止，请重启 RoamGate"))
                self.archiver.store.set_pending_star(key, name, method == "star")
                if method == "star":
                    self.favorites.auth[name] = creds
                    self.archiver.enqueue(key)
                self.favorites.prune(name)
                return response(fmt)
        if row["nav_id"]:
            params["id"] = row["nav_id"]
            if method == "getLyrics":
                track = json.loads(row["body"])
                params.update(artist=track["artist"], title=track["name"])
            return await self.forward(request, method, params, headers)

        track = json.loads(row["body"])
        if method == "getSong":
            starred = next((item["starred"] for item in self.archiver.store.pending_stars(user)
                            if item["id"] == key), None) if user else None
            return response(fmt, track=track, starred=starred)
        if method in ("getLyricsBySongId", "getLyrics"):
            return lyric_response(fmt, method, track, await self.catalog.lyrics(track))
        if method == "stream":
            async with self.catalog.stream(track, "high", headers) as res:
                if res.status != 416 and (res.status not in (200, 206)
                                          or res.content_type.startswith(("text/", "application/json"))):
                    raise web.HTTPBadGateway(text="音源暂不可用")
                return await relay(request, res)
        if method == "scrobble":
            return response(fmt)
        return response(fmt, (70, "请先归档并从本地库操作"))

    async def search(self, method, params, fmt, user=None):
        query = params["query"].strip()
        count = int(params.get("songCount", 20))
        offset = int(params.get("songOffset", 0))
        # 多看一部分本地结果，避免把下一页已有的录音提前显示为在线版。
        params["songCount"] = str(max(100, offset + count))
        params["songOffset"] = "0"
        async with self.nav.call(method, params) as res:
            raw = await res.read()
            original = web.Response(body=raw, status=res.status, content_type=res.content_type)
            if res.status != 200:
                return original

        name = "searchResult" + method[-1]
        if fmt == "json":
            document = json.loads(raw)
            root = document[ROOT]
            if root.get("status") != "ok" or name not in root:
                return original
            result = root[name]
            rows = result.get("song") or []
        else:
            document = ET.fromstring(raw)
            result = document.find("{*}" + name)
            if document.get("status") != "ok" or result is None:
                return original
            nodes = result.findall("{*}song")
            rows = [node.attrib for node in nodes]

        try:
            tracks = await self.catalog.search(query)
        except (TimeoutError, ClientError, ValueError, AttributeError):
            log.warning("在线查询不可用，保留本地结果")
            tracks = []
        page = merge_songs(rows, tracks, self.archiver, offset, count)
        if user:
            pending = {row["id"]: row["starred"] for row in self.archiver.store.pending_stars(user)}
            for item in page:
                if item["id"] in pending:
                    item["starred"] = pending[item["id"]]
        if fmt == "json":
            result["song"] = page
            return web.json_response(document)

        # 本地节点可能包含多艺术家等子元素，重排时保留原节点。
        by_id = {node.get("id"): node for node in nodes}
        for node in nodes:
            result.remove(node)
        for row in page:
            if row["id"] in by_id:
                result.append(by_id[row["id"]])
            else:
                ET.SubElement(result, "song", attrs(row))
        return web.Response(body=ET.tostring(document, encoding="utf-8"), content_type="application/xml")
