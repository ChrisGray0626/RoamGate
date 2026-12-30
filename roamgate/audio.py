"""校验音频完整性，按所选目录条目写入歌名和艺人。"""
import asyncio
import json

from .lyrics import synced

INPUTS = ("-protocol_whitelist", "file", "-format_whitelist", "flac,mp3,mov,ogg,wav,aac")
EXTENSIONS = {"flac": ".flac", "mp3": ".mp3", "aac": ".m4a", "alac": ".m4a",
              "vorbis": ".ogg", "opus": ".opus", "pcm_s16le": ".wav"}


async def command(*args):
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(120):
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise ValueError(f"{args[0]} 校验失败")
    return output


async def prepare(raw, track):
    output = await command("ffprobe", "-v", "error", *INPUTS, "-select_streams", "a:0",
                           "-show_format", "-show_streams", "-of", "json", str(raw))
    info = json.loads(output)
    try:
        fmt = info["format"]
        audio = info["streams"][0]
        duration = float(fmt["duration"])
        ext = EXTENSIONS.get(audio["codec_name"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError("无法读取音轨或时长") from exc
    if abs(duration - track["duration"]) > 3:
        raise ValueError(f"时长不符，目录 {track['duration']} 秒，文件 {duration:.1f} 秒")
    if not ext:
        raise ValueError("不支持的音频格式")
    tags = {k.lower(): v for group in (fmt, audio) for k, v in group.get("tags", {}).items()}
    # 播放和归档共用来源 ID。各音质的内嵌署名可能不同，统一为搜索时的写法。
    flag = "-metadata:s:a:0" if ext in (".ogg", ".opus") else "-metadata"
    flags = [flag, f"title={track['name']}", flag, f"artist={track['artist']}"]
    # 明确的专辑艺人优先；缺失时以曲目艺人为回退，并写入新归档标签。
    album_artist = next((tags[key].strip() for key in ("album_artist", "albumartist", "album artist")
                         if tags.get(key, "").strip()), "")
    if not album_artist:
        album_artist = (track.get("album_artist") or track.get("artist") or "").strip()
        if album_artist:
            flags.extend([flag, f"album_artist={album_artist}"])
    if track["album"] and not tags.get("album", "").strip():
        flags.extend([flag, f"album={track['album']}"])
    # 第一路复制音轨，第二路完整解码，损坏的文件不发布。
    target = raw.with_suffix(ext)
    await command("ffmpeg", "-nostdin", "-v", "error", "-xerror", *INPUTS, "-i", str(raw),
                  "-map", "0:a:0", "-c:a", "copy", *flags, "-y", str(target),
                  "-map", "0:a:0", "-f", "null", "-")
    embedded = any(synced(value) for key, value in tags.items()
                   if key.startswith(("lyrics", "syncedlyrics", "unsyncedlyrics")))
    return target, embedded, album_artist
