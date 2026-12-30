"""从 go-music-api 查询在线曲目，按来源和原始 ID 请求指定版本。"""
import hashlib
import json
import re
import unicodedata

from aiohttp import ClientError, ClientTimeout

RESTRICTED = ("is_vip", "is_invalid", "preview_only", "is_preview", "requires_vip",
              "only_vip_playable", "is_drm", "drm", "encrypted", "is_encrypted")
STREAM_IDS = ("content_id", "copyright_id", "song_id", "album_id", "hash", "album_audio_id", "audio_id")


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def title_key(value):
    # 同一版本的标注可能使用不同括号和间距。保留括号里的完整文字。
    text = norm(value)
    text = re.sub(r"\s*[(\[【]\s*", "(", text)
    return re.sub(r"\s*[)\]】]\s*", ")", text)


def same_recording(a, b):
    return (title_key(a["title"]) == title_key(b.get("title"))
            and all(norm(a.get(k)) == norm(b.get(k)) for k in ("artist", "album"))
            and abs(a["duration"] - int(b.get("duration") or 0)) <= 2)


def track_params(item):
    extra = item.get("extra") or {}
    if any(str(data.get(key, "")).strip().lower() in ("1", "true", "yes")
           for data in (item, extra) for key in RESTRICTED):
        return None
    fields = ("source", "id", "name", "artist", "album", "album_id")
    params = {k: str(item.get(k) or "").strip() for k in fields}
    if not all(params[k] for k in fields[:4]) or int(item.get("duration") or 0) <= 0:
        return None
    params["duration"] = int(item["duration"])
    for key in ("album_artist", "albumArtist", "albumartist"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            params["album_artist"] = value.strip()
            break
    ids = {k: str(extra[k]) for k in STREAM_IDS
           if k in extra and re.fullmatch(r"[\w-]{1,100}", str(extra[k]))}
    if ids:
        params["extra"] = json.dumps(ids)
    return params


def track_id(track):
    key = json.dumps([track["source"], track["id"]]).encode()
    return "rg_" + hashlib.sha256(key).hexdigest()[:24]


def song(track):
    return {
        "id": track_id(track), "title": track["name"], "artist": track["artist"],
        "album": track["album"], "duration": track["duration"],
        "isDir": False, "isVideo": False, "type": "music", "mediaType": "song",
    }


class Catalog:
    def __init__(self, http, base, sources):
        self.http = http
        self.url = base.rstrip("/") + "/api/v1/music"
        self.sources = sources

    async def search(self, query):
        params = {"q": query, "type": "song"}
        if self.sources:
            params["sources"] = self.sources
        async with self.http.get(self.url + "/search", params=params, timeout=ClientTimeout(total=5)) as res:
            res.raise_for_status()
            result = await res.json()
        if result.get("code") != 200:
            raise ValueError("目录查询失败")
        tracks = []
        for item in (result.get("data") or {}).get("songs") or []:
            try:
                track = track_params(item)
            except (ValueError, TypeError, AttributeError):
                continue
            if track and (not self.sources or track["source"] in self.sources):
                tracks.append(track)
        if self.sources:
            tracks.sort(key=lambda t: self.sources.index(t["source"]))
        return tracks

    async def lyrics(self, track):
        """歌词与音频使用同一来源和曲目 ID；音源缺词不影响播放或归档。"""
        try:
            async with self.http.get(self.url + "/lyric", params=track, allow_redirects=False,
                                     timeout=ClientTimeout(total=5)) as res:
                res.raise_for_status()
                result = await res.json(content_type=None)
            if isinstance(result, dict) and result.get("code") == 200:
                data = result.get("data")
                text = data.get("lyric") if isinstance(data, dict) else None
                if isinstance(text, str) and len(text) <= 262144:
                    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", "",
                                  text.removeprefix("\ufeff")).strip()
        except (ClientError, TimeoutError, ValueError):
            pass
        return ""

    def stream(self, track, quality, headers=None):
        timeout = ClientTimeout(total=None, sock_connect=10, sock_read=30)
        return self.http.get(self.url + "/stream", params={**track, "quality": quality},
                             headers=headers, allow_redirects=False, timeout=timeout)
