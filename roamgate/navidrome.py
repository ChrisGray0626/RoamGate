"""转发客户端请求，使用独立的播放器密钥扫描并确认入库。"""
import asyncio


def archived_id(songs, relative):
    """两个库可能有同名文件，只认唯一匹配归档路径的 ID。"""
    matches = {song["id"] for song in songs if song.get("id")
               and song.get("path", "").replace("\\", "/").endswith("/" + relative)}
    return matches.pop() if len(matches) == 1 else None


class Navidrome:
    def __init__(self, http, url, api_key):
        self.http = http
        self.url = url.rstrip("/") + "/rest/"
        self.api_key = api_key

    def call(self, method, params, headers=None):
        return self.http.post(self.url + method + ".view", data=params, headers=headers, allow_redirects=False)

    async def admin(self, method, **params):
        params.update(apiKey=self.api_key, v="1.16.1", c="roamgate")
        return await self.checked(method, params)

    async def checked(self, method, params):
        params = {**params, "f": "json"}
        async with self.call(method, params) as res:
            res.raise_for_status()
            body = await res.json(content_type=None)
        root = body.get("subsonic-response") if isinstance(body, dict) else None
        if not isinstance(root, dict) or root.get("status") != "ok":
            raise RuntimeError(f"Navidrome {method} 调用失败")
        return root

    async def wait_idle(self):
        while True:
            status = (await self.admin("getScanStatus")).get("scanStatus", {})
            if "scanning" not in status:
                raise RuntimeError("Navidrome 未返回扫描状态")
            if not status["scanning"]:
                return
            await asyncio.sleep(1)

    async def index(self, track, relative):
        """等已有扫描结束后再触发扫描，按归档相对路径确认唯一的曲目 ID。"""
        async with asyncio.timeout(300):
            await self.wait_idle()
            await self.admin("startScan")
            await self.wait_idle()
            result = await self.admin("search3", query=track["name"], songCount=500,
                                      artistCount=0, albumCount=0)
            nav_id = archived_id(result.get("searchResult3", {}).get("song") or [], relative)
        if not nav_id:
            raise RuntimeError("扫描后无法唯一确认归档路径，请检查挂载和 Report Real Path")
        return nav_id
