"""连接配置、音源、Navidrome 和归档任务。"""
import asyncio
import logging
import os
from contextlib import closing, suppress
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, web

from .archive import Archiver
from .catalog import Catalog
from .gateway import Gateway
from .navidrome import Navidrome
from .state import TrackStore

log = logging.getLogger(__name__)


def worker_finished(task, archiver):
    if not task.cancelled():
        archiver.stopped = True
        log.error("归档任务意外退出，请检查错误并重启 RoamGate", exc_info=task.exception())


def create_app(env=None):
    config = os.environ if env is None else env
    for key in ("NAVIDROME_URL", "NAVIDROME_API_KEY", "GO_MUSIC_API_URL"):
        if not config.get(key, "").strip():
            raise ValueError(f"{key} must be configured")
    data = Path(config.get("DATA_DIR", "data")).resolve()
    library = Path(config.get("LIBRARY_DIR", "music")).resolve()
    if data.is_relative_to(library) or library.is_relative_to(data):
        raise ValueError("DATA_DIR and LIBRARY_DIR must not overlap")
    sources = [s.strip() for s in config.get("GO_MUSIC_SOURCES", "").split(",") if s.strip()]

    async def lifecycle(app):
        library.mkdir(parents=True, exist_ok=True)
        timeout = ClientTimeout(total=None, sock_connect=8, sock_read=120)
        with closing(TrackStore(data)) as store:
            async with ClientSession(timeout=timeout, cookie_jar=DummyCookieJar(),
                                     headers={"Accept-Encoding": "identity"}, auto_decompress=False) as http:
                nav = Navidrome(http, config["NAVIDROME_URL"].strip(), config["NAVIDROME_API_KEY"].strip())
                catalog = Catalog(http, config["GO_MUSIC_API_URL"].strip(), sources)
                archiver = Archiver(store, catalog, nav, library)
                app[GATEWAY] = Gateway(nav, catalog, archiver)
                worker = asyncio.create_task(archiver.run())
                worker.add_done_callback(lambda task: worker_finished(task, archiver))
                try:
                    yield
                finally:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker

    async def handle(request):
        return await request.app[GATEWAY].handle(request)

    app = web.Application()
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/rest/{method}", handle)
    app.router.add_post("/rest/{method}", handle)
    return app


GATEWAY = web.AppKey("gateway", Gateway)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Subsonic 客户端可能把凭据放进查询字符串。
    web.run_app(create_app(), host="0.0.0.0",
                port=int(os.getenv("PORT", "4534")), access_log=None, print=log.info)
