"""提示单（cue sheet）交付前自测（可直接 `python tests/cue_selftest.py`，无需 pytest）。

覆盖需求要点：
  1. 开通门槛：任务不存在 404；试灯未收口/接线不唯一 409；已开通重复 POST 幂等返回原单。
  2. 稀疏录入与继承：每条只填要改的灯；其余沿用最近设置；开场前从未设置的灯为 0。
  3. 跳查：GET .../brightness 按核定接线给出全场各通道亮度；不存在的提示 404。
  4. 单条提示内灯设置的补录 / 更正 / 删除（删除后恢复继承；重复删除幂等）。
  5. 入参校验：亮度非 0~100 整数（101/-1/1.5/"40"/true）、未知灯、同批重复灯 422。
  6. 锁定 CAS：提交整套亮度匹配 -> 200 锁定；过期/改动后提交旧快照 -> 409 退回且状态不变；
     已锁定再锁 -> 409；支持 map 与数组两种提交形式。
  7.  headline 场景：先锁定第 3 条，再改早段第 1 条 -> 锁定出光保持旧值、drift=true、
     sheet_channels 为新值；后续第 4 条仍按提示单继承；解锁后立即按当前提示单出光。
  8. 重启（SQLite 重连）后提示单、接线、锁定状态都在，解锁仍可用。
  9. 5000 条上限（第 5001 条 409）与上千条跨度下的跳查/改单性能与正确性（SQL 聚合，无回放）。
 10. /docs 与 /openapi.json 包含新接口。
"""

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp(prefix="cue-selftest-")
os.environ["LIGHTTEST_DB"] = os.path.join(_TMP, "cue-test.db")

from starlette.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app import main as app_module  # noqa: E402
from app.main import app  # noqa: E402

app_module.DB_PATH = os.environ["LIGHTTEST_DB"]


class CueTestBase(unittest.TestCase):
    def setUp(self):
        self._cm = TestClient(app)
        self.c = self._cm.__enter__()

    def tearDown(self):
        self._cm.__exit__(None, None, None)

    # -- 辅助 --------------------------------------------------------------- #
    def make_unique_session(self, n=4, lights=None, channels=None, mapping=None):
        lights = lights or [f"L{i}" for i in range(1, n + 1)]
        channels = channels or list(range(101, 101 + n))
        if mapping is None:
            mapping = {lt: ch for lt, ch in zip(lights, channels)}
        r = self.c.post("/sessions",
                        json={"lights": lights, "channels": channels})
        self.assertEqual(r.status_code, 201, r.text)
        sid = r.json()["session_id"]
        total = self.c.get(f"/sessions/{sid}").json()["total_rounds"]
        for round_no in range(1, total + 1):
            t = self.c.post(f"/sessions/{sid}/ticket")
            if t.status_code == 409:
                break
            self.assertEqual(t.status_code, 200, t.text)
            lit = set(t.json()["lit_channels"])
            lights_on = [lt for lt in lights if mapping[lt] in lit]
            rr = self.c.post(
                f"/sessions/{sid}/rounds/{round_no}/result",
                json={"lights_on": lights_on},
            )
            self.assertEqual(rr.status_code, 200, rr.text)
        final = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(final["status"], "unique", final)
        # 注意：SessionOut.mapping 是 JSON 对象，int 键经 JSON 往返后变为字符串键；
        # 提示单的核定接线用 [{"light", "channel"}] 数组保存，类型不丢失。
        mapping_json = {str(k): v for k, v in final["mapping"].items()}
        expected_json = {str(k): v for k, v in mapping.items()}
        self.assertEqual(mapping_json, expected_json, final)
        return sid, lights, channels, mapping

    def open_sheet(self, sid):
        r = self.c.post(f"/sessions/{sid}/cue-sheet")
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def add_cue(self, sid, entries, title=None):
        body = {"entries": [{"light": lt, "value": v} for lt, v in entries]}
        if title is not None:
            body["title"] = title
        r = self.c.post(f"/sessions/{sid}/cues", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def brightness(self, sid, cue_no):
        r = self.c.get(f"/sessions/{sid}/cues/{cue_no}/brightness")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def by_ch(self, bright):
        return {int(k) if k.lstrip("-").isdigit() else k: v
                for k, v in bright["by_channel"].items()}


class GateAndInheritanceTests(CueTestBase):
    def test_01_sheet_gate_and_404(self):
        # 全新任务：一轮都没试，候选 = n!，接线不唯一 -> 不能开提示单
        r = self.c.post("/sessions",
                        json={"lights": ["A", "B", "C"], "channels": [1, 2, 3]})
        sid_open = r.json()["session_id"]
        r = self.c.post(f"/sessions/{sid_open}/cue-sheet")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("候选接法", r.json()["detail"]["message"])
        # 未开通的提示单 GET -> 404
        self.assertEqual(
            self.c.get(f"/sessions/{sid_open}/cue-sheet").status_code, 404)
        # 不存在的任务 -> 404
        self.assertEqual(
            self.c.post("/sessions/nope/cue-sheet").status_code, 404)
        self.assertEqual(
            self.c.get("/sessions/nope/cues/1/brightness").status_code, 404)

        # 唯一接线任务开通成功；重复 POST 幂等返回 200 且不重置
        sid, lights, channels, mapping = self.make_unique_session(4)
        sheet = self.open_sheet(sid)
        self.assertEqual(sheet["task_status"], "unique")
        self.assertEqual(
            sheet["wiring"],
            [{"light": lt, "channel": mapping[lt]} for lt in lights])
        self.add_cue(sid, [("L1", 10)])
        r2 = self.c.post(f"/sessions/{sid}/cue-sheet")
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["cue_count"], 1)
        self.assertEqual(r2.json()["wiring"], sheet["wiring"])
        # 提示号越界 -> 404
        self.assertEqual(
            self.c.get(f"/sessions/{sid}/cues/99/brightness").status_code, 404)
        self.assertEqual(
            self.c.put(f"/sessions/{sid}/cues/99/entries",
                       json={"entries": [{"light": "L1", "value": 1}]}).status_code,
            404)

    def test_02_sparse_inheritance_and_channel_query(self):
        sid, lights, channels, mapping = self.make_unique_session(4)
        self.open_sheet(sid)
        self.add_cue(sid, [("L1", 10), ("L2", 20)], title="开场")
        self.add_cue(sid, [("L1", 50)])
        self.add_cue(sid, [])  # 空提示：全部沿用上一条
        self.assertEqual(self.c.get(f"/sessions/{sid}/cues").json()["cue_count"], 3)

        b1 = self.brightness(sid, 1)
        self.assertEqual(b1["source"], "sheet")
        self.assertFalse(b1["locked"])
        # 按核定接线落到通道 101..104；未设置的 L3/L4 开场前全灭 0
        self.assertEqual(self.by_ch(b1), {101: 10, 102: 20, 103: 0, 104: 0})
        self.assertEqual([(x["channel"], x["light"]) for x in b1["channels"]],
                         [(101, "L1"), (102, "L2"), (103, "L3"), (104, "L4")])

        b2 = self.brightness(sid, 2)
        self.assertEqual(self.by_ch(b2), {101: 50, 102: 20, 103: 0, 104: 0})

        b3 = self.brightness(sid, 3)
        self.assertEqual(self.by_ch(b3), {101: 50, 102: 20, 103: 0, 104: 0})
        # 未锁定时 sheet_channels 与 channels 一致、无漂移
        self.assertEqual([x["brightness"] for x in b3["sheet_channels"]],
                         [x["brightness"] for x in b3["channels"]])
        self.assertFalse(b3["drift"])

        # 单条提示详情含稀疏设置（按接线灯序）
        cue1 = self.c.get(f"/sessions/{sid}/cues/1").json()
        self.assertEqual(cue1["title"], "开场")
        self.assertEqual(cue1["entries"],
                         [{"light": "L1", "value": 10}, {"light": "L2", "value": 20}])

    def test_03_entry_add_correct_delete_and_validation(self):
        sid, _, _, _ = self.make_unique_session(4)
        self.open_sheet(sid)
        self.add_cue(sid, [("L1", 10)])

        # 补录 L2
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L2", "value": 30}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([(e["light"], e["value"]) for e in r.json()["entries"]],
                         [("L1", 10), ("L2", 30)])
        # 更正 L1
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L1", "value": 77}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            self.by_ch(self.brightness(sid, 1)),
            {101: 77, 102: 30, 103: 0, 104: 0})

        # 删去 L2 的设置 -> 该灯在本 cue 不再有显式值，回到“从未设置”的 0
        r = self.c.delete(f"/sessions/{sid}/cues/1/entries/L2")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["removed_value"], 30)
        self.assertEqual(
            self.by_ch(self.brightness(sid, 1)),
            {101: 77, 102: 0, 103: 0, 104: 0})
        # 重复删除幂等
        r = self.c.delete(f"/sessions/{sid}/cues/1/entries/L2")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["removed_value"])
        # 删除未登记灯 -> 422
        self.assertEqual(
            self.c.delete(f"/sessions/{sid}/cues/1/entries/LX").status_code, 422)

        # 取值/形状校验
        bad_values = [101, -1, 1.5, 1.0, "40", True]
        for bad in bad_values:
            r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                           json={"entries": [{"light": "L1", "value": bad}]})
            self.assertEqual(r.status_code, 422,
                             f"亮度 {bad!r} 应被拒绝，实际 {r.status_code}")
        # 未知灯 / 同批重复灯
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "LX", "value": 1}]})
        self.assertEqual(r.status_code, 422)
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L1", "value": 1},
                                         {"light": "L1", "value": 2}]})
        self.assertEqual(r.status_code, 422)
        r = self.c.post(f"/sessions/{sid}/cues",
                        json={"entries": [{"light": "L1", "value": 1},
                                          {"light": "L1", "value": 2}]})
        self.assertEqual(r.status_code, 422)

    def test_04_typed_int_lights_and_string_channels(self):
        # 灯号为 int、通道号为 str：类型必须在录入/查询/删除/锁定中保持
        sid, lights, channels, mapping = self.make_unique_session(
            n=2, lights=[1, 2], channels=["a", "b"], mapping={1: "a", 2: "b"})
        sheet = self.open_sheet(sid)
        self.assertEqual(sheet["wiring"],
                         [{"light": 1, "channel": "a"}, {"light": 2, "channel": "b"}])
        self.add_cue(sid, [(1, 40), (2, 60)])
        b = self.brightness(sid, 1)
        self.assertEqual(
            [(x["channel"], x["light"], x["brightness"]) for x in b["channels"]],
            [("a", 1, 40), ("b", 2, 60)])
        self.assertEqual(b["by_channel"], {"a": 40, "b": 60})

        # 路径按字符串 token 解析到 int 灯号
        r = self.c.delete(f"/sessions/{sid}/cues/1/entries/1")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["light"], 1)
        self.assertEqual(r.json()["removed_value"], 40)
        # 请求体按原始类型删除（TestClient.delete 不透传 body，用 request）
        r = self.c.request("DELETE",
                            f"/sessions/{sid}/cues/1/entries",
                            json={"light": 2})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["removed_value"], 60)
        self.assertEqual(self.by_ch(self.brightness(sid, 1)), {"a": 0, "b": 0})
        # 字符串通道键的整套锁定也成立
        r = self.c.post(f"/sessions/{sid}/cues/1/lock",
                        json={"brightness": {"a": 0, "b": 0}, "locked_by": "SM"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["locked"])


class LockAndDriftTests(CueTestBase):
    def _chain(self):
        sid, _, _, _ = self.make_unique_session(4)
        self.open_sheet(sid)
        self.add_cue(sid, [("L1", 10), ("L2", 20)])   # cue1 早段
        self.add_cue(sid, [("L1", 50)])                # cue2
        self.add_cue(sid, [])                          # cue3 继承 cue2
        return sid

    def test_05_lock_mismatch_rejected_and_state_kept(self):
        sid = self._chain()
        stale = self.brightness(sid, 2)["by_channel"]  # 改动前的整套预览
        # 改早段 cue1 的 L2：20 -> 5，cue2 继承值随之变化
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L2", "value": 5}]})
        self.assertEqual(r.status_code, 200, r.text)

        # 舞监拿着“刚查到的旧整套”去锁 cue2 -> 409 退回
        r = self.c.post(f"/sessions/{sid}/cues/2/lock",
                        json={"brightness": stale, "locked_by": "SM-1"})
        self.assertEqual(r.status_code, 409, r.text)
        detail = r.json()["detail"]
        self.assertIn("不一致", detail["message"])
        exp = {x["channel"]: x["brightness"] for x in detail["expected"]}
        sub = {x["channel"]: x["brightness"] for x in detail["submitted"]}
        self.assertEqual(exp[102], 5)       # 服务端当前值已传导
        self.assertEqual(sub[102], 20)      # 提交的是旧预览
        # 原状态保留：cue2 仍未锁定
        b = self.brightness(sid, 2)
        self.assertFalse(b["locked"])
        self.assertEqual(b["source"], "sheet")

        # 用最新预览（数组形式）锁定 -> 成功
        fresh = self.brightness(sid, 2)
        levels = [{"channel": x["channel"], "brightness": x["brightness"]}
                  for x in fresh["channels"]]
        r = self.c.post(f"/sessions/{sid}/cues/2/lock",
                        json={"brightness": levels, "locked_by": "SM-1"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["locked"])
        self.assertEqual(body["source"], "locked")
        self.assertFalse(body["drift"])
        self.assertEqual(body["lock"]["locked_by"], "SM-1")

        # 已锁定再锁 -> 409，原锁定保留
        r = self.c.post(f"/sessions/{sid}/cues/2/lock",
                        json={"brightness": fresh["by_channel"]})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("已锁定", r.json()["detail"]["message"])
        b = self.brightness(sid, 2)
        self.assertTrue(b["locked"])
        self.assertEqual(
            {x["channel"]: x["brightness"] for x in b["lock"]["snapshot"]}[102], 5)

        # 缺通道 / 多通道 / 越界值 -> 422
        r = self.c.post(f"/sessions/{sid}/cues/1/lock",
                        json={"brightness": {"101": 1, "102": 2}})
        self.assertEqual(r.status_code, 422)
        r = self.c.post(f"/sessions/{sid}/cues/1/lock",
                        json={"brightness": {"101": 1, "102": 2, "103": 0,
                                             "104": 0, "999": 0}})
        self.assertEqual(r.status_code, 422)
        r = self.c.post(f"/sessions/{sid}/cues/1/lock",
                        json={"brightness": {"101": 101, "102": 2, "103": 0,
                                             "104": 0}})
        self.assertEqual(r.status_code, 422)

    def test_06_lock_then_edit_early_stale_preview_and_unlock(self):
        """交付要求的 headline：锁定后改早段提示 -> 过期预览；解锁 -> 跟随当前单。"""
        sid = self._chain()
        old_map = {"101": 50, "102": 20, "103": 0, "104": 0}
        b3 = self.brightness(sid, 3)
        self.assertEqual(b3["by_channel"], old_map)

        # 1) 舞监提交刚查到的整套亮度锁定 cue3
        r = self.c.post(f"/sessions/{sid}/cues/3/lock",
                        json={"brightness": b3["by_channel"], "locked_by": "SM"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["locked"])

        # 2) 灯光师改早段 cue1：更正 L2 20->5，并补录 L3=9
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L2", "value": 5},
                                         {"light": "L3", "value": 9}]})
        self.assertEqual(r.status_code, 200, r.text)

        # 3) 跳回 cue3：锁定出光仍固定为旧整套（102 仍是 20），
        #    但提示单重算值已变（drift=True，即锁定预览已过期）
        b = self.brightness(sid, 3)
        self.assertEqual(b["source"], "locked")
        self.assertTrue(b["locked"])
        self.assertTrue(b["drift"], "早段改动后应标记 drift")
        self.assertEqual(b["by_channel"], old_map, "锁定只固定本条出光，不应被改单影响")
        sheet_map = {str(x["channel"]): x["brightness"] for x in b["sheet_channels"]}
        self.assertEqual(sheet_map, {"101": 50, "102": 5, "103": 9, "104": 0})
        self.assertEqual(
            {x["channel"]: x["brightness"] for x in b["lock"]["snapshot"]}[102], 20)

        # 4) 后续 cue4 仍按提示单继承（不受 cue3 锁定快照影响）
        self.add_cue(sid, [("L4", 7)])
        b4 = self.brightness(sid, 4)
        self.assertEqual(b4["source"], "sheet")
        self.assertEqual(b4["by_channel"],
                         {"101": 50, "102": 5, "103": 9, "104": 7})

        # 5) 解锁 cue3 -> 立即按当前提示单出光（新继承值），drift 清除
        r = self.c.post(f"/sessions/{sid}/cues/3/unlock")
        self.assertEqual(r.status_code, 200, r.text)
        u = r.json()
        self.assertFalse(u["locked"])
        self.assertEqual(u["source"], "sheet")
        self.assertFalse(u["drift"])
        self.assertEqual(u["by_channel"], {"101": 50, "102": 5, "103": 9, "104": 0})
        self.assertIsNone(u["lock"])
        # 再查一次一致；重复解锁幂等
        self.assertEqual(self.brightness(sid, 3)["by_channel"],
                         {"101": 50, "102": 5, "103": 9, "104": 0})
        r = self.c.post(f"/sessions/{sid}/cues/3/unlock")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["locked"])


class PersistenceAndScaleTests(CueTestBase):
    def test_07_restart_preserves_sheet_and_lock(self):
        sid, _, _, _ = self.make_unique_session(4)
        self.open_sheet(sid)
        self.add_cue(sid, [("L1", 11)])
        self.add_cue(sid, [("L1", 22), ("L2", 33)])
        b2 = self.brightness(sid, 2)
        self.assertEqual(b2["by_channel"],
                         {"101": 22, "102": 33, "103": 0, "104": 0})
        r = self.c.post(f"/sessions/{sid}/cues/2/lock",
                        json={"brightness": b2["by_channel"]})
        self.assertEqual(r.status_code, 200, r.text)

        # 模拟容器/进程重启：丢弃全局连接，下次请求惰性重连同一个 SQLite 文件
        app_module._db_conn.close()
        app_module._db_conn = None

        sheet = self.c.get(f"/sessions/{sid}/cue-sheet")
        self.assertEqual(sheet.status_code, 200, sheet.text)
        sj = sheet.json()
        self.assertEqual(sj["cue_count"], 2)
        self.assertEqual(sj["locked_cue_nos"], [2])
        self.assertEqual(len(sj["wiring"]), 4)
        self.assertEqual(self.c.get(f"/sessions/{sid}/cues").json()["cue_count"], 2)

        b = self.brightness(sid, 2)
        self.assertTrue(b["locked"], "重启后锁定状态应仍在")
        self.assertEqual(b["source"], "locked")
        self.assertEqual(b["by_channel"],
                         {"101": 22, "102": 33, "103": 0, "104": 0})

        r = self.c.post(f"/sessions/{sid}/cues/2/unlock")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["locked"])

    def test_08_five_thousand_limit_and_fast_jump_edit(self):
        sid, lights, _, _ = self.make_unique_session(4)
        self.open_sheet(sid)
        conn = app_module._db_conn
        self.assertIsNotNone(conn)

        # 单事务直接铺 5000 条提示 + 每灯轮转的稀疏条目（模拟按顺序录入到上限）
        now = db.utc_now()
        cue_rows = [(sid, n, f"Q{n}", now, now) for n in range(1, db.MAX_CUES + 1)]
        entry_rows = []
        for n in range(1, db.MAX_CUES + 1):
            lamp = lights[(n - 1) % len(lights)]
            entry_rows.append((sid, n, db.scalar_key(lamp), n % 101, now))
        with db.transaction(conn) as txn:
            txn.executemany(
                "INSERT INTO cues (session_id, cue_no, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)", cue_rows)
            txn.executemany(
                "INSERT INTO cue_entries (session_id, cue_no, light_key, value, updated_at) "
                "VALUES (?, ?, ?, ?, ?)", entry_rows)

        r = self.c.get(f"/sessions/{sid}/cues")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["cue_count"], 5000)

        # 第 5001 条被上限拒绝
        r = self.c.post(f"/sessions/{sid}/cues", json={"entries": []})
        self.assertEqual(r.status_code, 409, r.text)

        # 跳到第 5000 条：SQL 聚合结果必须与手工推导一致，且毫秒级返回（无逐条回放）
        t0 = time.perf_counter()
        b = self.brightness(sid, 5000)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0, f"跳查 5000 条跨度耗时 {elapsed:.3f}s")
        self.assertEqual(self.by_ch(b), {101: 48, 102: 49, 103: 50, 104: 51})

        # 中途第 2500 条同样正确
        bm = self.brightness(sid, 2500)
        self.assertEqual(self.by_ch(bm), {101: 73, 102: 74, 103: 75, 104: 76})

        # 改早段第 1 条（单行 upsert）也要快；改后 cue1 反映新值
        t0 = time.perf_counter()
        r = self.c.put(f"/sessions/{sid}/cues/1/entries",
                       json={"entries": [{"light": "L1", "value": 0}]})
        edit_elapsed = time.perf_counter() - t0
        self.assertEqual(r.status_code, 200, r.text)
        self.assertLess(edit_elapsed, 2.0, f"改单耗时 {edit_elapsed:.3f}s")
        self.assertEqual(self.by_ch(self.brightness(sid, 1)),
                         {101: 0, 102: 0, 103: 0, 104: 0})
        # 早段改动没有重写后续：cue5000 的最近 L1 设置仍在 cue4997=48
        self.assertEqual(self.by_ch(self.brightness(sid, 5000)),
                         {101: 48, 102: 49, 103: 50, 104: 51})

    def test_09_docs_and_openapi_expose_cue_api(self):
        r = self.c.get("/docs")
        self.assertEqual(r.status_code, 200)
        self.assertIn("swagger", r.text.lower())
        spec = self.c.get("/openapi.json").json()
        for path in (
            "/sessions/{session_id}/cue-sheet",
            "/sessions/{session_id}/cues",
            "/sessions/{session_id}/cues/{cue_no}/brightness",
            "/sessions/{session_id}/cues/{cue_no}/entries",
            "/sessions/{session_id}/cues/{cue_no}/entries/{light}",
            "/sessions/{session_id}/cues/{cue_no}/lock",
            "/sessions/{session_id}/cues/{cue_no}/unlock",
        ):
            self.assertIn(path, spec["paths"], path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
