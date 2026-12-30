"""按客户端账户保留红心；SQLite 只保存意图，不保存认证凭据。"""
import asyncio
import logging

from aiohttp import ClientError

log = logging.getLogger(__name__)
AUTH = ("u", "p", "t", "s", "apiKey", "v", "c")


class Favorites:
    def __init__(self, store, nav):
        self.store = store
        self.nav = nav
        self.lock = asyncio.Lock()
        self.auth = {}
        self.admin_user = None

    @staticmethod
    def credentials(params):
        return {k: params[k] for k in AUTH if k in params}

    async def identity(self, params, authenticated=False):
        creds = self.credentials(params)
        if "apiKey" in creds:
            result = await self.nav.checked("tokenInfo", creds)
            user = result.get("tokenInfo", {}).get("username")
        else:
            if not authenticated:
                await self.nav.checked("ping", creds)
            user = creds.get("u")
        if not user:
            raise RuntimeError("无法确认收藏账户")
        return user, creds

    def prune(self, user):
        if not self.store.pending_stars(user):
            self.auth.pop(user, None)

    async def sync(self, user=None, key=None):
        # 调用者持有 lock，确保取消红心不会与延迟收藏交叉执行。
        for row in self.store.pending_stars(user):
            if not row["nav_id"] or (key is not None and row["id"] != key):
                continue
            name = row["username"]
            try:
                creds = self.auth.get(name)
                if creds is None:
                    if self.admin_user is None:
                        result = await self.nav.admin("tokenInfo")
                        self.admin_user = result.get("tokenInfo", {}).get("username")
                    if name != self.admin_user:
                        continue  # 重启后等待该用户再次通过认证。
                    await self.nav.admin("star", id=row["nav_id"])
                else:
                    await self.nav.checked("star", {**creds, "id": row["nav_id"]})
            except (ClientError, TimeoutError, RuntimeError, ValueError):
                log.warning("归档已完成，收藏待同步 %s", row["id"])
                continue
            self.store.set_pending_star(row["id"], name, False)
            self.prune(name)

    async def context(self, params):
        """有待收藏时才验证客户端；先补同步，再转发读取请求。"""
        if not self.store.pending_stars():
            return None
        try:
            user, creds = await self.identity(params)
        except (ClientError, TimeoutError, RuntimeError, ValueError):
            return None
        async with self.lock:
            if self.store.pending_stars(user):
                self.auth[user] = creds
                await self.sync(user)
            self.prune(user)
        return user
