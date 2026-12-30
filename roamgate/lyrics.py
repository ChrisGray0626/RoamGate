"""解析逐行 LRC，供在线歌词和归档共用。时间单位为毫秒。"""
import re

STAMP = re.compile(r"\[(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?\]")
OFFSET = re.compile(r"\[offset:\s*([+-]?\d{1,8})\]", re.IGNORECASE)
PLACEHOLDERS = {"暂无歌词", "暂无歌词信息", "纯音乐，请欣赏", "纯音乐，请欣赏。", "纯音乐，请欣赏！", "纯音乐，请欣赏!"}


def parse(text):
    """同一行可能对应多个时间点。无时间戳的正文仅用于在线显示。"""
    timed, plain = [], []
    offset = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = OFFSET.fullmatch(line)
        if match:
            offset = int(match[1])
            continue
        starts = []
        while stamp := STAMP.match(line):
            minutes, seconds, fraction = stamp.groups()
            starts.append((int(minutes) * 60 + int(seconds)) * 1000 + int((fraction or "").ljust(3, "0")))
            line = line[stamp.end():].lstrip()
        if not line or line in PLACEHOLDERS:
            continue
        if starts:
            timed.extend({"start": start, "value": line} for start in starts)
        elif not re.match(r"^\[[a-zA-Z]+:", line):
            plain.append({"value": line})
    if not timed and not plain:
        return None
    result = {"lang": "und", "synced": bool(timed),
              "line": sorted(timed, key=lambda row: row["start"]) if timed else plain}
    if timed and offset:
        result["offset"] = offset
    return result


def synced(text):
    lyrics = parse(text)
    return bool(lyrics and lyrics["synced"])
