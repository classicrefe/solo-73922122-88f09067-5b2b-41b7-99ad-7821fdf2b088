"""提示单（cue sheet）API。

适用任务：试灯已收口、接法唯一（``sessions.status == 'unique'``）。开通提示单时
把推断出的“灯 → 通道”核定接线快照固化到 ``cue_sheets.wiring``，之后查询一律按
这份接线把灯亮度折算到通道。

语义要点（与需求逐条对应）
--------------------------
* 提示按顺序录入，每张单最多 ``db.MAX_CUES``（5000）条，提示号连续。
* 每条提示只存“要改的灯”的 0~100 整数亮度（稀疏 ``cue_entries``）；其余灯取
  ``cue_no <= 当前条`` 的最近一次显式设置，从无设置则为 0（开场前全灭）。
* 单条提示内的灯设置可补录（upsert）、更正（upsert 新值）、删去（delete 行，
  删后恢复沿用更早设置）。
* ``GET .../cues/{no}/brightness`` 一跳即得全场各通道亮度；实现是一条
  GROUP BY MAX(cue_no) 的索引查询，不改写、不回放其余提示。
* ``POST .../cues/{no}/lock`` 要求舞监提交刚查到的整套亮度；服务端在同一写事务
  内重算并逐通道比对，不一致返回 409 且不写任何状态（保留原锁定状态）。
* 锁定只把**这一条**的出光固定为快照：锁定期间查询的 ``channels`` 是锁定值，
  同时给出当前提示单重算的 ``sheet_channels`` 与 ``drift``（早段改动导致锁定
  预览过期）。继承链始终只由稀疏设置决定，锁定不参与后续提示的继承。
* ``POST .../cues/{no}/unlock`` 删除锁定，该条立即恢复按当前提示单出光（幂等）。
* 所有状态在同一 SQLite 库（Compose 命名卷），重启后可查。
"""

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response

from . import db
from .schemas import (
    BrightnessOut,
    ChannelLevel,
    CueCreateRequest,
    CueEntriesUpsertRequest,
    CueEntryDeleteRequest,
    CueOut,
    CueListOut,
    CueSheetOut,
    EntryDeleteOut,
    EntryOut,
    LockInfoOut,
    LockRequest,
    WiringPair,
)
from .solver import infer_candidates

router = APIRouter(prefix="/sessions/{session_id}", tags=["提示单 Cue Sheet"])


# --------------------------------------------------------------------------- #
# 连接与任务/接线上下文
# --------------------------------------------------------------------------- #
def _get_conn() -> sqlite3.Connection:
    """复用 main 中惰性初始化的全局连接（延迟导入避免与 main 形成环）。"""
    from .main import get_conn

    return get_conn()


def _task_from_row(row: sqlite3.Row) -> dict:
    channels = json.loads(row["channels"])
    lights = json.loads(row["lights"])
    return {
        "id": row["id"],
        "lights": lights,
        "channels": channels,
        "status": row["status"],
    }


def _load_task_basic(conn: sqlite3.Connection, session_id: str):
    """仅取任务行（灯号/通道/状态），不做排列推断——提示单热路径不需要。"""
    row = db.get_session(conn, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="试灯任务不存在")
    return row, _task_from_row(row)


def _infer_candidates(conn: sqlite3.Connection, task: dict,
                       session_row: sqlite3.Row) -> list[dict]:
    """按已回填试灯记录重算候选接法（仅开通提示单的门槛校验使用）。"""
    codewords = dict(zip(task["channels"], json.loads(session_row["codewords"])))
    recorded = []
    for r in db.list_rounds(conn, task["id"]):
        if r["result"] is not None:
            recorded.append(
                (r["round_no"] - 1, frozenset(json.loads(r["result"])))
            )
    return infer_candidates(task["lights"], task["channels"], codewords, recorded)


def _load_sheet_ctx(conn: sqlite3.Connection, session_id: str):
    """加载任务 + 已开通的提示单及其核定接线快照；未开通 -> 404。

    提示单开通后以固化的 wiring 快照为准，跳查/改单/锁定都不再跑排列枚举，
    热路径只剩主键查询与一条索引聚合。
    """
    _, task = _load_task_basic(conn, session_id)
    sheet = db.get_cue_sheet(conn, session_id)
    if sheet is None:
        raise HTTPException(
            status_code=404,
            detail={
                "message": "提示单尚未开通：试灯收口、接线唯一后，先 "
                           "POST /sessions/{session_id}/cue-sheet",
                "task_status": task["status"],
            },
        )
    wiring = json.loads(sheet["wiring"])
    return task, sheet, wiring


def _channel_order(task: dict, wiring: list[dict]) -> list[tuple[Any, Any]]:
    """按任务登记的通道顺序返回 [(channel, light)]（接线为灯→通道双射快照）。"""
    ch_to_light = {db.scalar_key(p["channel"]): p["light"] for p in wiring}
    return [(ch, ch_to_light.get(db.scalar_key(ch))) for ch in task["channels"]]


# --------------------------------------------------------------------------- #
# 序列化与亮度计算
# --------------------------------------------------------------------------- #
def _entry_outs(entry_rows: list[sqlite3.Row], wiring: list[dict]) -> list[EntryOut]:
    order = {db.scalar_key(p["light"]): i for i, p in enumerate(wiring)}
    rows = sorted(
        entry_rows, key=lambda r: order.get(r["light_key"], len(order) + 1)
    )
    return [EntryOut(light=json.loads(r["light_key"]), value=r["value"]) for r in rows]


def _cue_out(session_id: str, cue_row: sqlite3.Row,
             entry_rows: list[sqlite3.Row], wiring: list[dict]) -> CueOut:
    return CueOut(
        session_id=session_id,
        cue_no=cue_row["cue_no"],
        title=cue_row["title"],
        entries=_entry_outs(entry_rows, wiring),
        created_at=cue_row["created_at"],
        updated_at=cue_row["updated_at"],
    )


def _locked_cue_nos(conn: sqlite3.Connection, session_id: str) -> list[int]:
    return [r["cue_no"] for r in db.list_locks(conn, session_id)]


def _sheet_out(conn: sqlite3.Connection, task: dict, sheet_row: sqlite3.Row | None,
               wiring: list[dict]) -> CueSheetOut:
    return CueSheetOut(
        session_id=task["id"],
        task_status=task["status"],
        wiring=[WiringPair(light=p["light"], channel=p["channel"]) for p in wiring],
        cue_count=db.count_cues(conn, task["id"]),
        max_cues=db.MAX_CUES,
        locked_cue_nos=_locked_cue_nos(conn, task["id"]),
        created_at=sheet_row["created_at"] if sheet_row is not None else None,
        updated_at=sheet_row["updated_at"] if sheet_row is not None else None,
    )


def _sheet_channel_levels(conn: sqlite3.Connection, cue_no: int,
                          task: dict, wiring: list[dict]) -> list[ChannelLevel]:
    """按当前提示单稀疏设置 + 继承规则，计算某条提示的全场通道亮度。"""
    latest = {r["light_key"]: r["value"]
              for r in db.latest_entry_values(conn, task["id"], cue_no)}
    levels: list[ChannelLevel] = []
    for channel, light in _channel_order(task, wiring):
        brightness = latest.get(db.scalar_key(light), 0) if light is not None else 0
        levels.append(ChannelLevel(channel=channel, light=light,
                                    brightness=brightness))
    return levels


def _brightness_out(conn: sqlite3.Connection, cue_row: sqlite3.Row,
                    task: dict, wiring: list[dict]) -> BrightnessOut:
    cue_no = cue_row["cue_no"]
    sheet_levels = _sheet_channel_levels(conn, cue_no, task, wiring)
    sheet_map = {db.scalar_key(lv.light): lv.brightness for lv in sheet_levels}

    lock_row = db.get_cue_lock(conn, task["id"], cue_no)
    if lock_row is None:
        return BrightnessOut(
            session_id=task["id"], cue_no=cue_no, title=cue_row["title"],
            source="sheet", locked=False, drift=False,
            channels=sheet_levels,
            by_channel={str(lv.channel): lv.brightness for lv in sheet_levels},
            sheet_channels=sheet_levels, lock=None,
        )

    snapshot = json.loads(lock_row["snapshot"])
    locked_levels = [
        ChannelLevel(channel=p["channel"], light=p.get("light"),
                     brightness=p["brightness"])
        for p in snapshot
    ]
    # 过期判定：锁定快照 vs 当前提示单重算（早段补改会沿继承链传导到这里）
    drift = (
        len(locked_levels) != len(sheet_levels)
        or any(sheet_map.get(db.scalar_key(p["light"]), 0) != p["brightness"]
               for p in snapshot)
    )
    lock_info = LockInfoOut(
        cue_no=cue_no, locked_at=lock_row["locked_at"],
        locked_by=lock_row["locked_by"], snapshot=locked_levels,
    )
    return BrightnessOut(
        session_id=task["id"], cue_no=cue_no, title=cue_row["title"],
        source="locked", locked=True, drift=drift,
        channels=locked_levels,
        by_channel={str(lv.channel): lv.brightness for lv in locked_levels},
        sheet_channels=sheet_levels, lock=lock_info,
    )


def _validate_entry_inputs(entries, wiring_lights: list) -> None:
    """校验一批灯设置：灯必须在核定接线内、同批灯号不得重复（取值范围由 Pydantic 保证）。"""
    known = {db.scalar_key(lt): lt for lt in wiring_lights}
    seen: set[str] = set()
    for e in entries:
        key = db.scalar_key(e.light)
        if key not in known:
            raise HTTPException(
                status_code=422,
                detail=f"灯号 {e.light!r} 不在核定接线内；本单灯号：{wiring_lights}",
            )
        if key in seen:
            raise HTTPException(
                status_code=422,
                detail=f"同一条提示里灯号 {e.light!r} 的设置重复",
            )
        seen.add(key)


# --------------------------------------------------------------------------- #
# 提示单开通 / 查询
# --------------------------------------------------------------------------- #
@router.post("/cue-sheet", response_model=CueSheetOut, status_code=201,
             summary="开通提示单（仅接线唯一的任务；重复开通返回原单，不覆盖核定接线）")
def open_cue_sheet(session_id: str, response: Response,
                   conn: sqlite3.Connection = Depends(_get_conn)):
    row, task = _load_task_basic(conn, session_id)
    existing = db.get_cue_sheet(conn, session_id)
    if existing is not None:
        response.status_code = 200  # 幂等：已开通则返回现有提示单
        return _sheet_out(conn, task, existing, json.loads(existing["wiring"]))

    candidates = _infer_candidates(conn, task, row)
    if len(candidates) != 1:
        hint = {
            "contradiction": "试灯记录互相矛盾，没有相容的核定接线",
            "open": "试灯尚未收口，接线仍不唯一",
        }.get(task["status"], "接线尚未唯一")
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"不能开通提示单：{hint}（当前候选接法 {len(candidates)} 个）",
                "task_status": task["status"],
                "candidate_count": len(candidates),
                "hint": "先按试灯流程回填并使 GET /sessions/{id} 的 status=unique",
            },
        )

    mapping = candidates[0]
    wiring = [{"light": lt, "channel": mapping[lt]} for lt in task["lights"]]
    db.create_cue_sheet(conn, session_id, wiring)
    sheet = db.get_cue_sheet(conn, session_id)
    return _sheet_out(conn, task, sheet, wiring)


@router.get("/cue-sheet", response_model=CueSheetOut,
            summary="查看提示单元信息、核定接线与已锁定提示号")
def get_cue_sheet(session_id: str,
                  conn: sqlite3.Connection = Depends(_get_conn)):
    task, sheet, wiring = _load_sheet_ctx(conn, session_id)
    return _sheet_out(conn, task, sheet, wiring)


@router.post("/cues", response_model=CueOut, status_code=201,
             summary="按顺序追加一条提示（最多 5000 条；entries 为稀疏灯设置）")
def create_cue(session_id: str, payload: CueCreateRequest,
               conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    wiring_lights = [p["light"] for p in wiring]
    _validate_entry_inputs(payload.entries, wiring_lights)
    if db.count_cues(conn, session_id) >= db.MAX_CUES:
        raise HTTPException(
            status_code=409,
            detail=f"提示单最多录入 {db.MAX_CUES} 条提示，已达上限",
        )
    try:
        cue_no = db.append_cue(
            conn, session_id, payload.title,
            [(e.light, e.value) for e in payload.entries],
        )
    except db.CueLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    cue_row = db.get_cue(conn, session_id, cue_no)
    return _cue_out(session_id, cue_row,
                     db.list_entries(conn, session_id, cue_no), wiring)


@router.get("/cues", response_model=CueListOut,
            summary="列出全部提示及其稀疏设置（按提示号顺序）")
def list_cues(session_id: str,
              conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_rows = db.list_cues(conn, session_id)
    entries_by_cue: dict[int, list[sqlite3.Row]] = {}
    for r in db.list_entries(conn, session_id):
        entries_by_cue.setdefault(r["cue_no"], []).append(r)
    cues = [
        _cue_out(session_id, c, entries_by_cue.get(c["cue_no"], []), wiring)
        for c in cue_rows
    ]
    return CueListOut(
        session_id=session_id, cue_count=len(cues), max_cues=db.MAX_CUES,
        wiring=[WiringPair(light=p["light"], channel=p["channel"]) for p in wiring],
        cues=cues,
    )


@router.get("/cues/{cue_no}", response_model=CueOut,
            summary="查单条提示的标题与显式灯设置")
def get_cue(session_id: str, cue_no: int,
            conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    return _cue_out(session_id, cue_row,
                    db.list_entries(conn, session_id, cue_no), wiring)


@router.get("/cues/{cue_no}/brightness", response_model=BrightnessOut,
            summary="跳到任一条提示，按核定接线查全场各通道亮度")
def get_brightness(session_id: str, cue_no: int,
                   conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    return _brightness_out(conn, cue_row, task, wiring)


# --------------------------------------------------------------------------- #
# 单条提示内的灯设置：补录 / 更正 / 删除
# --------------------------------------------------------------------------- #
@router.put("/cues/{cue_no}/entries", response_model=CueOut,
            summary="补录或更正某条提示里若干灯的亮度（按灯 upsert）")
def upsert_cue_entries(session_id: str, cue_no: int,
                       payload: CueEntriesUpsertRequest,
                       conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    wiring_lights = [p["light"] for p in wiring]
    _validate_entry_inputs(payload.entries, wiring_lights)
    db.upsert_entries(
        conn, session_id, cue_no,
        [(e.light, e.value) for e in payload.entries],
    )
    cue_row = db.get_cue(conn, session_id, cue_no)
    return _cue_out(session_id, cue_row,
                    db.list_entries(conn, session_id, cue_no), wiring)


@router.delete("/cues/{cue_no}/entries/{light}", response_model=EntryDeleteOut,
               summary="删去某盏灯在单条提示里的设置（路径按灯号字符串匹配）")
def delete_cue_entry_by_path(session_id: str, cue_no: int, light: str,
                             conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    matches = [p["light"] for p in wiring if str(p["light"]) == light]
    if not matches:
        raise HTTPException(
            status_code=422,
            detail=f"灯号 {light!r} 不在核定接线内；本单灯号：{[p['light'] for p in wiring]}",
        )
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"路径灯号 {light!r} 同时匹配多个登记灯号（如整数 1 与字符串 \"1\"）；"
                           "请改用 DELETE .../entries 请求体按原始灯号删除",
                "matched_lights": matches,
            },
        )
    removed = db.delete_entry(conn, session_id, cue_no, matches[0])
    return EntryDeleteOut(session_id=session_id, cue_no=cue_no,
                          light=matches[0], removed_value=removed)


@router.delete("/cues/{cue_no}/entries", response_model=EntryDeleteOut,
               summary="删去某盏灯在单条提示里的设置（请求体携带原始类型灯号）")
def delete_cue_entry_by_body(session_id: str, cue_no: int,
                             payload: CueEntryDeleteRequest,
                             conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    known = {db.scalar_key(p["light"]): p["light"] for p in wiring}
    target = known.get(db.scalar_key(payload.light))
    if target is None:
        raise HTTPException(
            status_code=422,
            detail=f"灯号 {payload.light!r} 不在核定接线内；本单灯号：{[p['light'] for p in wiring]}",
        )
    removed = db.delete_entry(conn, session_id, cue_no, target)
    return EntryDeleteOut(session_id=session_id, cue_no=cue_no,
                          light=target, removed_value=removed)


# --------------------------------------------------------------------------- #
# 锁定 / 解锁
# --------------------------------------------------------------------------- #
def _normalize_lock_levels(payload: LockRequest, task: dict,
                           wiring: list[dict]) -> list[ChannelLevel]:
    """把提交的整套亮度归一化为按任务通道顺序排列的 ChannelLevel。

    形状/取值非法 -> 422；通道不全/多余 -> 422；值与当前是否一致由锁定事务比对。
    """
    raw = payload.brightness
    pairs: list[tuple[Any, int]] = []

    if isinstance(raw, dict):
        for key, value in raw.items():
            # type(v) is int 显式拒绝 bool / float（含 40.0）/ 字符串
            if type(value) is not int or not (0 <= value <= db.MAX_BRIGHTNESS):
                raise HTTPException(
                    status_code=422,
                    detail=f"通道键 {key!r} 的亮度必须是 0~100 的整数，收到 {value!r}",
                )
            matches = [ch for ch in task["channels"] if str(ch) == key]
            if len(matches) != 1:
                raise HTTPException(
                    status_code=422,
                    detail=f"亮度表通道 {key!r} 无法唯一匹配核定接线通道；"
                           "若通道号存在 int/str 同形歧义，请改用数组形式",
                )
            pairs.append((matches[0], value))
    else:
        for item in raw:
            if not isinstance(item, dict) or "channel" not in item \
                    or "brightness" not in item:
                raise HTTPException(
                    status_code=422,
                    detail="数组形式每项必须是 {\"channel\": 通道号, \"brightness\": 0~100 整数}",
                )
            channel = item["channel"]
            value = item["brightness"]
            if type(value) is not int or not (0 <= value <= db.MAX_BRIGHTNESS):
                raise HTTPException(
                    status_code=422,
                    detail=f"通道 {channel!r} 的亮度必须是 0~100 的整数，收到 {value!r}",
                )
            if channel not in task["channels"]:
                raise HTTPException(
                    status_code=422,
                    detail=f"提交了核定接线外的通道 {channel!r}",
                )
            pairs.append((channel, value))

    expected_keys = {db.scalar_key(ch) for ch in task["channels"]}
    got_keys = [db.scalar_key(ch) for ch, _ in pairs]
    if len(pairs) != len(expected_keys) or set(got_keys) != expected_keys \
            or len(set(got_keys)) != len(got_keys):
        missing = [ch for ch in task["channels"]
                   if db.scalar_key(ch) not in set(got_keys)]
        extra = [ch for ch, _ in pairs if db.scalar_key(ch) not in expected_keys]
        raise HTTPException(
            status_code=422,
            detail=f"锁定必须提交全场全部 {len(expected_keys)} 个通道的整套亮度；"
                   f"缺失通道 {missing}，多余通道 {extra}",
        )

    value_by_key = {db.scalar_key(ch): v for ch, v in pairs}
    ch_to_light = {db.scalar_key(p["channel"]): p["light"] for p in wiring}
    return [
        ChannelLevel(
            channel=ch,
            light=ch_to_light.get(db.scalar_key(ch)),
            brightness=value_by_key[db.scalar_key(ch)],
        )
        for ch in task["channels"]
    ]


class _LockMismatch(Exception):
    """提交快照与服务端当前提示单亮度不一致（携带双方整套值用于 409 响应）。"""

    def __init__(self, expected: list[ChannelLevel], submitted: list[ChannelLevel]):
        self.expected = expected
        self.submitted = submitted


@router.post("/cues/{cue_no}/lock", response_model=BrightnessOut,
             summary="舞监提交刚查到的整套亮度锁定该提示；对不上 409 退回且保留原状态")
def lock_cue(session_id: str, cue_no: int, payload: LockRequest,
             conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )

    submitted_levels = _normalize_lock_levels(payload, task, wiring)

    existing = db.get_cue_lock(conn, session_id, cue_no)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "该提示已锁定，原锁定状态保留；如需按当前提示单出光请先解锁",
                "cue_no": cue_no,
                "locked_at": existing["locked_at"],
                "lock": json.loads(existing["snapshot"]),
            },
        )

    # 比较与落锁放在同一个 IMMEDIATE 写事务里：即使查询后有人改单，也会以
    # 事务内重算值为准做 CAS，失败则整体回滚、不写锁定。
    try:
        with db.transaction(conn) as txn:
            sheet_levels = _sheet_channel_levels(txn, cue_no, task, wiring)
            expected_map = {db.scalar_key(lv.channel): lv.brightness
                            for lv in sheet_levels}
            submitted_map = {db.scalar_key(lv.channel): lv.brightness
                              for lv in submitted_levels}
            if expected_map != submitted_map:
                raise _LockMismatch(sheet_levels, submitted_levels)
            snapshot = [lv.model_dump() for lv in sheet_levels]
            txn.execute(
                "INSERT INTO cue_locks (session_id, cue_no, snapshot, locked_by, "
                "locked_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, cue_no, json.dumps(snapshot, ensure_ascii=False),
                 payload.locked_by, db.utc_now()),
            )
    except _LockMismatch as mismatch:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "锁定退回：提交的整套亮度与该提示当前查询值不一致"
                            "（预览可能已过期，或提示单刚被改动）；未写入锁定，原状态保留",
                "cue_no": cue_no,
                "expected": [lv.model_dump() for lv in mismatch.expected],
                "submitted": [lv.model_dump() for lv in mismatch.submitted],
            },
        ) from mismatch

    cue_row = db.get_cue(conn, session_id, cue_no)
    return _brightness_out(conn, cue_row, task, wiring)


@router.post("/cues/{cue_no}/unlock", response_model=BrightnessOut,
             summary="解锁该提示：立即恢复按当前提示单继承出光（幂等）")
def unlock_cue(session_id: str, cue_no: int,
               conn: sqlite3.Connection = Depends(_get_conn)):
    task, _, wiring = _load_sheet_ctx(conn, session_id)
    cue_row = db.get_cue(conn, session_id, cue_no)
    if cue_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"提示 {cue_no} 不存在（本单共 {db.count_cues(conn, session_id)} 条）",
        )
    db.delete_cue_lock(conn, session_id, cue_no)
    cue_row = db.get_cue(conn, session_id, cue_no)
    return _brightness_out(conn, cue_row, task, wiring)
