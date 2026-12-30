"""单进程归档。文件写完后才交给 Navidrome，重启时继续未完成的任务。"""
import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path

from aiohttp import ClientError

from .audio import EXTENSIONS, prepare
from .favorites import Favorites
from .lyrics import synced
from .navidrome import archived_id

MAX_AUDIO = 256 << 20
AUDIO_SUFFIXES = frozenset(EXTENSIONS.values())
log = logging.getLogger(__name__)


def segment(text):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)[:60].strip(" .") or "Unknown"


def archive_target(folder, title, suffix):
    # 不同格式的同名音频也会共用歌词主名，因此同样避让。单独保留的同名歌词沿用原逻辑。
    occupied = {p.stem.casefold() for p in folder.iterdir() if p.suffix.lower() in AUDIO_SUFFIXES}
    name = segment(title)
    candidate = name
    version = 1
    while candidate.casefold() in occupied:
        version += 1
        candidate = f"{name} ({version})"
    return folder / (candidate + suffix)


class Archiver:
    def __init__(self, store, catalog, nav, library):
        self.store = store
        self.catalog = catalog
        self.nav = nav
        self.library = library
        self.favorites = Favorites(store, nav)
        self.ready = asyncio.Event()
        self.stopped = False

    def resolve(self, key, local=()):
        """在访问在线 ID 时核对归档，避免定时遍历整个音乐库。"""
        row = self.store.track(key)
        if not row or not row["file"] or row["status"] == "queued":
            return row
        try:
            (self.library / row["file"]).stat()
        except FileNotFoundError:
            if row["status"] == "done" and self.library.is_dir():
                self.store.forget_archive(key)
                return self.store.track(key)
        except OSError:
            # 短暂的挂载或权限故障不能证明文件已删除。
            return row
        else:
            if row["status"] == "failed":
                nav_id = archived_id(local, row["file"])
                if nav_id:
                    self.store.mark_archived(key, nav_id)
                    log.info("已恢复归档映射 %s %s", key, row["file"])
                    return self.store.track(key)
        return row

    def enqueue(self, key):
        self.store.enqueue(key)
        self.ready.set()

    async def run(self):
        """先处理上次未完成的任务，空闲时等下一次收藏。"""
        async with self.favorites.lock:
            await self.favorites.sync()
        while True:
            row = self.store.pending()
            if row is None:
                self.ready.clear()
                await self.ready.wait()
                continue
            key = row["id"]
            try:
                track = json.loads(row["body"])
                relative = row["file"]
                if not relative or not (self.library / relative).is_file():
                    relative = await self.publish(key, track)
                nav_id = await self.nav.index(track, relative)
                async with self.favorites.lock:
                    self.store.mark_archived(key, nav_id)
                    await self.favorites.sync(key=key)
                log.info("归档完成 %s %s", key, relative)
            except (ClientError, OSError, ValueError, RuntimeError) as exc:
                reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                self.store.mark_failed(key, reason)
                log.error("归档失败 %s %s，重新点红心可重试", key, reason)

    async def download(self, track, raw):
        for quality in ("lossless", "high", "standard"):
            try:
                async with self.catalog.stream(track, quality) as res:
                    if res.status != 200:
                        raise ValueError(f"音源 HTTP {res.status}")
                    with raw.open("wb") as f:
                        async for data in res.content.iter_chunked(128 * 1024):
                            f.write(data)
                            if f.tell() > MAX_AUDIO:
                                raise ValueError("超过 256 MiB")
                return await prepare(raw, track)
            except ValueError as exc:
                if quality == "standard":
                    raise ValueError(f"{quality} {exc}") from exc
                log.warning("归档 %s/%s %s 校验失败：%s", track["source"], track["id"], quality, exc)

    async def publish(self, key, track):
        # 先读取音频标签，再确定专辑目录。临时目录留在归档库内以便创建硬链接。
        with tempfile.TemporaryDirectory(dir=self.library, prefix=".rg-") as tmp:
            audio, embedded, album_artist = await self.download(track, Path(tmp) / "audio.part")
            artist = album_artist or "Unknown Album Artist"
            album = track["album"] or "Unknown Album"
            folder = self.library / segment(f"{artist} - {album}")
            folder.mkdir(exist_ok=True)
            target = archive_target(folder, track["name"], audio.suffix)
            relative = target.relative_to(self.library).as_posix()
            lrc = target.with_suffix(".lrc")
            text = "" if embedded or lrc.exists() else await self.catalog.lyrics(track)
            # 预记路径以恢复中断的扫描。硬链接失败时不能把同名文件认作本次归档。
            self.store.record_file(key, relative)
            try:
                target.hardlink_to(audio)
            except OSError:
                self.store.record_file(key, None)
                raise
            # 歌词是可选附件。先写临时文件，和音频一起在扫描前发布，不覆盖已有歌词。
            if text and synced(text):
                try:
                    temp_lrc = Path(tmp) / "lyrics.lrc"
                    temp_lrc.write_text(text + "\n", encoding="utf-8", newline="\n")
                    lrc.hardlink_to(temp_lrc)
                except OSError as exc:
                    log.warning("歌词未写入 %s：%s", key, exc)
            return relative
