"""保存在线曲目和归档进度。每个数据目录只运行一个网关实例。"""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
 id TEXT PRIMARY KEY, body TEXT NOT NULL, status TEXT DEFAULT 'new',
 file TEXT, nav_id TEXT, error TEXT, seen INTEGER DEFAULT (unixepoch())
)
"""


class TrackStore:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "roamgate.db")
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute(SCHEMA)
            self.db.execute("""CREATE TABLE IF NOT EXISTS pending_stars (
                track_id TEXT NOT NULL, username TEXT NOT NULL,
                starred TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                PRIMARY KEY(track_id, username))""")
            self.db.execute("DELETE FROM tracks WHERE status='new' AND seen<unixepoch('-30 days')")

    def close(self):
        self.db.close()

    def track(self, key):
        return self.db.execute("SELECT * FROM tracks WHERE id=?", (key,)).fetchone()

    def lyric_track(self, artist, title):
        # 旧版 getLyrics 不传歌曲 ID，只接受唯一的、尚未归档的精确匹配。
        rows = self.db.execute(
            "SELECT body FROM tracks WHERE nav_id IS NULL AND json_extract(body,'$.artist')=? "
            "AND json_extract(body,'$.name')=? LIMIT 2", (artist, title),
        ).fetchall()
        return json.loads(rows[0]["body"]) if len(rows) == 1 else None

    def remember(self, tracks):
        # 同页只提交一次。已提交归档的版本不随后续搜索结果改变。
        with self.db:
            self.db.executemany(
                "INSERT INTO tracks(id,body) VALUES(?,?) ON CONFLICT(id) "
                "DO UPDATE SET seen=unixepoch(),body=excluded.body WHERE status='new'",
                ((key, json.dumps(track)) for key, track in tracks.items()),
            )

    def enqueue(self, key):
        with self.db:
            self.db.execute("UPDATE tracks SET status='queued',error=NULL "
                            "WHERE id=? AND status IN ('new','failed')", (key,))

    def pending_stars(self, username=None):
        where, args = (" WHERE username=?", (username,)) if username is not None else ("", ())
        return self.db.execute(
            "SELECT tracks.*,username,starred FROM pending_stars JOIN tracks ON tracks.id=track_id" + where,
            args,
        ).fetchall()

    def set_pending_star(self, key, username, enabled):
        with self.db:
            if enabled:
                self.db.execute("INSERT OR IGNORE INTO pending_stars(track_id,username) VALUES(?,?)",
                                (key, username))
            else:
                self.db.execute("DELETE FROM pending_stars WHERE track_id=? AND username=?", (key, username))

    def pending(self):
        return self.db.execute("SELECT * FROM tracks WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()

    def record_file(self, key, relative):
        with self.db:
            self.db.execute("UPDATE tracks SET file=? WHERE id=?", (relative, key))

    def mark_archived(self, key, nav_id):
        with self.db:
            self.db.execute("UPDATE tracks SET status='done',nav_id=?,error=NULL WHERE id=?", (nav_id, key))

    def forget_archive(self, key):
        with self.db:
            self.db.execute("UPDATE tracks SET status='new',file=NULL,nav_id=NULL,error=NULL,seen=unixepoch() "
                            "WHERE id=? AND status='done'", (key,))

    def mark_failed(self, key, reason):
        with self.db:
            self.db.execute("UPDATE tracks SET status='failed',error=? WHERE id=?", (reason, key))
