"""SQLite 持久化层：试灯单（rounds）与回填结果落库，重启可续。"""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_ROUNDS = 7
MAX_CUES = 5000          # 每张提示单最多 5000 条提示
MAX_BRIGHTNESS = 100     # 亮度整数上限


class CueLimitError(ValueError):
    """提示条数超过 MAX_CUES。"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    lights      TEXT NOT NULL,          -- JSON 数组，保留原始灯号类型
    channels    TEXT NOT NULL,          -- JSON 数组
    codewords   TEXT NOT NULL,          -- JSON 二维数组：与 channels 同序的码字
    total_rounds INTEGER NOT NULL,      -- 计划轮数（<= 7）
    status      TEXT NOT NULL,          -- open / unique / contradiction
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rounds (
    session_id  TEXT NOT NULL,
    round_no    INTEGER NOT NULL,       -- 1 起
    lit_channels TEXT NOT NULL,         -- JSON 数组：本轮点亮的通道
    result      TEXT,                   -- JSON 数组：回填亮起的灯号；NULL=未回填
    recorded_at TEXT,
    PRIMARY KEY (session_id, round_no),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
"""

# 提示单（cue sheet）相关表。设计要点：
# * 只存“稀疏设置” cue_entries：每条提示只为要改的灯存一行，其余灯靠
#   “同灯号、cue_no <= 当前条”的最近一行继承，开场前无记录即 0（全灭）。
# * 跳到第 N 条的全场亮度由一条 GROUP BY MAX(cue_no) 的索引查询算出，
#   不在应用层逐条回放；改早段提示只 upsert/delete 一行，绝不重写后续提示。
_CUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS cue_sheets (
    session_id  TEXT PRIMARY KEY,
    wiring      TEXT NOT NULL,          -- JSON [{"light": 灯号, "channel": 通道号}]，开通时核定接线快照
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS cues (
    session_id  TEXT NOT NULL,
    cue_no      INTEGER NOT NULL,       -- 1 起，按录入顺序连续分配
    title       TEXT,                   -- 提示名/备注（可选）
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (session_id, cue_no),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS cue_entries (
    session_id TEXT NOT NULL,
    cue_no     INTEGER NOT NULL,
    light_key  TEXT NOT NULL,           -- json.dumps(灯号)，保留 int/str 类型区别
    value      INTEGER NOT NULL CHECK (value BETWEEN 0 AND 100),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, cue_no, light_key),
    FOREIGN KEY (session_id, cue_no) REFERENCES cues(session_id, cue_no)
);

-- 按灯号取“截至某条提示的最近设置”的支撑索引（PK 以 cue_no 居中，补此索引后
-- 每盏灯一次索引倒序 Seek 即可，与相隔多少条提示无关）。
CREATE INDEX IF NOT EXISTS idx_cue_entries_light
    ON cue_entries (session_id, light_key, cue_no);

CREATE TABLE IF NOT EXISTS cue_locks (
    session_id TEXT NOT NULL,
    cue_no     INTEGER NOT NULL,
    snapshot   TEXT NOT NULL,           -- JSON [{channel, light, brightness}]：锁定时固定的整套出光
    locked_by  TEXT,                    -- 舞监/操作人标识（可选）
    locked_at  TEXT NOT NULL,
    PRIMARY KEY (session_id, cue_no),
    FOREIGN KEY (session_id, cue_no) REFERENCES cues(session_id, cue_no)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_session_id() -> str:
    return uuid.uuid4().hex[:12]


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """串行化写事务，保证并发取单/回填的原子性。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.executescript(_CUE_SCHEMA)
    conn.commit()


def scalar_key(value) -> str:
    """任意 JSON 标量（灯号/通道号可能是 int 或 str）的规范化键，保留类型区别。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def create_session(conn: sqlite3.Connection, *, lights: list, channels: list,
                   codewords: list, total_rounds: int) -> str:
    """codewords: 与 channels 同序的码字数组（每元素为 0/1 tuple）。"""
    if total_rounds > MAX_ROUNDS:
        raise ValueError(f"轮数 {total_rounds} 超过 {MAX_ROUNDS} 上限")
    if len(codewords) != len(channels):
        raise ValueError("码字数与通道数不一致")
    session_id = new_session_id()
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "INSERT INTO sessions (id, lights, channels, codewords, "
            "total_rounds, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
            (session_id, json.dumps(lights), json.dumps(channels),
             json.dumps(codewords), total_rounds, now, now),
        )
        for idx in range(total_rounds):
            lit = [ch for j, ch in enumerate(channels)
                   if codewords[j][idx] == 1]
            conn.execute(
                "INSERT INTO rounds (session_id, round_no, lit_channels, "
                "result, recorded_at) VALUES (?, ?, ?, NULL, NULL)",
                (session_id, idx + 1, json.dumps(lit)),
            )
    return session_id


def get_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


def list_rounds(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? ORDER BY round_no",
        (session_id,),
    ).fetchall()


def get_round(conn: sqlite3.Connection, session_id: str,
              round_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? AND round_no = ?",
        (session_id, round_no),
    ).fetchone()


def first_unfilled_round(conn: sqlite3.Connection,
                         session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rounds WHERE session_id = ? AND result IS NULL "
        "ORDER BY round_no LIMIT 1",
        (session_id,),
    ).fetchone()


def save_result(conn: sqlite3.Connection, session_id: str, round_no: int,
                lights_on: list) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE rounds SET result = ?, recorded_at = ? "
            "WHERE session_id = ? AND round_no = ?",
            (json.dumps(lights_on), utc_now(), session_id, round_no),
        )
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (utc_now(), session_id),
        )


def set_status(conn: sqlite3.Connection, session_id: str, status: str) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now(), session_id),
        )


def append_round(conn: sqlite3.Connection, session_id: str,
                 lit_channels: list) -> int:
    """追加一轮加试单，返回新轮号（1 起）。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT total_rounds FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        next_no = row["total_rounds"] + 1
        if next_no > MAX_ROUNDS:
            raise ValueError(f"已达 {MAX_ROUNDS} 轮上限")
        conn.execute(
            "INSERT INTO rounds (session_id, round_no, lit_channels, "
            "result, recorded_at) VALUES (?, ?, ?, NULL, NULL)",
            (session_id, next_no, json.dumps(lit_channels)),
        )
        conn.execute(
            "UPDATE sessions SET total_rounds = ?, updated_at = ? WHERE id = ?",
            (next_no, utc_now(), session_id),
        )
    return next_no


# --------------------------------------------------------------------------- #
# 提示单（cue sheet）
# --------------------------------------------------------------------------- #
def get_cue_sheet(conn: sqlite3.Connection,
                  session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM cue_sheets WHERE session_id = ?", (session_id,)
    ).fetchone()


def create_cue_sheet(conn: sqlite3.Connection, session_id: str,
                     wiring_pairs: list[dict]) -> None:
    """开通提示单并固化“核定接线”快照（[{light, channel}, ...]）。"""
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "INSERT INTO cue_sheets (session_id, wiring, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (session_id, json.dumps(wiring_pairs, ensure_ascii=False), now, now),
        )


def list_cues(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM cues WHERE session_id = ? ORDER BY cue_no",
        (session_id,),
    ).fetchall()


def get_cue(conn: sqlite3.Connection, session_id: str,
            cue_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM cues WHERE session_id = ? AND cue_no = ?",
        (session_id, cue_no),
    ).fetchone()


def count_cues(conn: sqlite3.Connection, session_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM cues WHERE session_id = ?", (session_id,)
    ).fetchone()["n"]


def list_entries(conn: sqlite3.Connection, session_id: str,
                 cue_no: int | None = None) -> list[sqlite3.Row]:
    if cue_no is None:
        return conn.execute(
            "SELECT * FROM cue_entries WHERE session_id = ? "
            "ORDER BY cue_no, light_key",
            (session_id,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM cue_entries WHERE session_id = ? AND cue_no = ? "
        "ORDER BY light_key",
        (session_id, cue_no),
    ).fetchall()


def append_cue(conn: sqlite3.Connection, session_id: str,
               title: str | None, entries: list[tuple]) -> int:
    """按顺序追加下一条提示；entries 为 [(灯号, 0..100 整数), ...]。

    提示号由库内 MAX(cue_no)+1 在写事务中分配，连续且与录入顺序一致。
    """
    now = utc_now()
    with transaction(conn):
        row = conn.execute(
            "SELECT COALESCE(MAX(cue_no), 0) AS m, COUNT(*) AS n "
            "FROM cues WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row["n"] >= MAX_CUES:
            raise CueLimitError(f"提示单最多录入 {MAX_CUES} 条提示")
        cue_no = row["m"] + 1
        conn.execute(
            "INSERT INTO cues (session_id, cue_no, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, cue_no, title, now, now),
        )
        for light, value in entries:
            conn.execute(
                "INSERT INTO cue_entries (session_id, cue_no, light_key, value, "
                "updated_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, cue_no, scalar_key(light), int(value), now),
            )
        conn.execute(
            "UPDATE cue_sheets SET updated_at = ? WHERE session_id = ?",
            (now, session_id),
        )
    return cue_no


def upsert_entries(conn: sqlite3.Connection, session_id: str, cue_no: int,
                   entries: list[tuple]) -> None:
    """补录/更正：按 (提示, 灯) 主键 upsert 稀疏设置，不动任何其他提示。"""
    now = utc_now()
    with transaction(conn):
        for light, value in entries:
            conn.execute(
                "INSERT INTO cue_entries (session_id, cue_no, light_key, value, "
                "updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, cue_no, light_key) DO UPDATE SET "
                "value = excluded.value, updated_at = excluded.updated_at",
                (session_id, cue_no, scalar_key(light), int(value), now),
            )
        conn.execute(
            "UPDATE cues SET updated_at = ? WHERE session_id = ? AND cue_no = ?",
            (now, session_id, cue_no),
        )
        conn.execute(
            "UPDATE cue_sheets SET updated_at = ? WHERE session_id = ?",
            (now, session_id),
        )


def delete_entry(conn: sqlite3.Connection, session_id: str, cue_no: int,
                 light) -> int | None:
    """删去某盏灯在单条提示里的设置；返回被删亮度，原本不存在返回 None（幂等）。"""
    key = scalar_key(light)
    with transaction(conn):
        row = conn.execute(
            "SELECT value FROM cue_entries WHERE session_id = ? AND cue_no = ? "
            "AND light_key = ?",
            (session_id, cue_no, key),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "DELETE FROM cue_entries WHERE session_id = ? AND cue_no = ? "
            "AND light_key = ?",
            (session_id, cue_no, key),
        )
        conn.execute(
            "UPDATE cues SET updated_at = ? WHERE session_id = ? AND cue_no = ?",
            (utc_now(), session_id, cue_no),
        )
        return row["value"]


def latest_entry_values(conn: sqlite3.Connection, session_id: str,
                        cue_no: int) -> list[sqlite3.Row]:
    """跳到 cue_no 时，每盏灯“cue_no <= 当前条”的最近一次显式设置。

    一条 SQL 完成 greatest-n-per-group（走 idx_cue_entries_light 索引），
    不逐条回放提示；结果中没有的灯视为从未设置，亮度按开场前全灭 0 处理。
    """
    return conn.execute(
        """
        SELECT e.light_key AS light_key, e.value AS value
        FROM cue_entries AS e
        JOIN (
            SELECT light_key, MAX(cue_no) AS max_cue_no
            FROM cue_entries
            WHERE session_id = ? AND cue_no <= ?
            GROUP BY light_key
        ) AS latest
          ON latest.light_key = e.light_key
         AND latest.max_cue_no = e.cue_no
        WHERE e.session_id = ?
        """,
        (session_id, cue_no, session_id),
    ).fetchall()


def list_locks(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT cue_no FROM cue_locks WHERE session_id = ? ORDER BY cue_no",
        (session_id,),
    ).fetchall()


def get_cue_lock(conn: sqlite3.Connection, session_id: str,
                 cue_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM cue_locks WHERE session_id = ? AND cue_no = ?",
        (session_id, cue_no),
    ).fetchone()


def insert_cue_lock(conn: sqlite3.Connection, session_id: str, cue_no: int,
                    snapshot_json: str, locked_by: str | None) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO cue_locks (session_id, cue_no, snapshot, locked_by, "
            "locked_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, cue_no, snapshot_json, locked_by, utc_now()),
        )


def delete_cue_lock(conn: sqlite3.Connection, session_id: str,
                    cue_no: int) -> int:
    """解锁（幂等），返回删除的锁定行数。"""
    with transaction(conn):
        cur = conn.execute(
            "DELETE FROM cue_locks WHERE session_id = ? AND cue_no = ?",
            (session_id, cue_no),
        )
        return cur.rowcount
