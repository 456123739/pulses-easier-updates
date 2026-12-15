"""Web 界面（app/ui_web）的流程级测试：导入 → 比对 → 应用。

用真实磁盘搭一个"玩家整合包 + 更新包"，跑 AppController + Flow，
不依赖任何 GUI。Tk 版有等价用例（tests/e2e_flow.py），这里保证两条
界面的流程判定一致。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app.core import database as db
from app.core import eapack as eapack_mod
from app.core.mrpack import merge_files, parse_mrpack
from app.ui_web.api import Api
from app.ui_web.controller import AppController
from app.ui_web.events import EventBus


def container_is_v2(path: Path) -> bool:
    from app.core.container import is_v2
    return is_v2(path)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class WebFlowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-webflow-"))
        dbdir = self.tmp / "db"
        db.create_database(dbdir)
        # 隔离应用配置：别的用例的后台线程不能改到我们用的库
        from unittest import mock
        self._appcfg = mock.patch.object(
            db, "_APP_CFG", self.tmp / "app-config.json")
        self._appcfg.start()
        self.addCleanup(self._appcfg.stop)
        db.set_db_path(dbdir)

        self.inst = self.tmp / "versions" / "DemoPack"
        _write(self.inst / "mods" / "old.jar", "OLD")
        _write(self.inst / "mods" / "local-only.jar", "LOCAL")
        _write(self.inst / "config" / "shipped.toml", 'key = "old"\n')
        _write(self.inst / "config" / "player.toml", "mine = 1\n")
        _write(self.inst / "config" / "sodium-options.json",
               '{"render_distance": 8, "tuned_by": "player"}\n')
        _write(self.inst / "options.txt", "fov:90\n")

        src = self.tmp / "src"
        index = {
            "formatVersion": 1, "game": "minecraft", "versionId": "2.0.0",
            "name": "DemoPack", "files": [],
            "dependencies": {"minecraft": "1.20.1"},
        }
        _write(src / "modrinth.index.json", json.dumps(index, indent=2))
        _write(src / "overrides" / "mods" / "old.jar", "NEW")
        _write(src / "overrides" / "mods" / "added.jar", "ADDED")
        _write(src / "overrides" / "config" / "shipped.toml", 'key = "new"\n')
        _write(src / "overrides" / "config" / "sodium-options.json",
               '{"render_distance": 16, "tuned_by": "pack"}\n')

        src_zip = self.tmp / "DemoPack-2.0.0.zip"
        with zipfile.ZipFile(src_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in src.rglob("*"):
                if p.is_file():
                    zf.write(p, p.relative_to(src).as_posix())

        pack, err = parse_mrpack(src_zip)
        assert pack is not None and not err, err
        self.update = self.tmp / "DemoPack-2.0.0.eapack"
        out = eapack_mod.export_eapack(
            source_dir=src, source_zip=src_zip, out_path=self.update,
            pack=pack, merged_files=merge_files(pack),
            strategies={"mods": "完全匹配"},
            changelog_md="# Demo 2.0.0\n\n- 更新\n")
        assert out is not None

        self.bus = EventBus()
        self.ctl = AppController(self.bus)
        self.api = Api(self.ctl, self.bus)
        self.ctl.open_path(str(self.inst))

    def tearDown(self):
        try:
            flow = self.ctl.flow
            if flow.paused:
                flow.abort()
                flow._pause_done.set()
            thread = flow._thread
            if thread is not None:
                thread.join(120)
            flow.clear()
        except Exception:                                  # noqa: BLE001, S110
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    def _scan(self) -> dict:
        self.api.invoke("update.pick", {"path": str(self.update)})
        self.api.invoke("pack.scan", {})
        thread = self.ctl.flow._thread
        assert thread is not None
        thread.join(60)
        self.assertFalse(self.ctl.flow.busy())
        return self.ctl.flow.snapshot()

    def test_import_and_scan(self):
        snap = self._scan()
        self.assertIsNone(self.ctl.flow.error)
        counts = snap["counts"]
        self.assertEqual(counts["added"], 1)          # mods/added.jar
        self.assertGreaterEqual(counts["modified"], 1)
        self.assertEqual(counts["deleted"], 1)        # mods/local-only.jar

        rows = {r["name"]: r for r in snap["strategies"]}
        self.assertIn("mods", rows)
        self.assertEqual(rows["mods"]["current"], "完全匹配")
        self.assertEqual(rows["config"]["current"], "智能剔除")
        self.assertTrue(rows["mods"]["checked"])

        groups = {g["top"]: g for g in snap["groups"]}
        self.assertIn("mods", groups)
        self.assertIn("config", groups)
        self.assertTrue(any(i["smartExcluded"] for i in groups["config"]["items"]))

    # ------------------------------------------------------------------
    # 完整性签名：导入不读整包内容，比对解压时顺手验（同一次读取）
    # ------------------------------------------------------------------
    def test_import_defers_signature_to_scan_extraction(self):
        self.assertEqual(eapack_mod.inspect_update(self.update)["signature"], "ok",
                         "夹具（真实导出链路）应带可验证的 v2 签名")
        with mock.patch.object(eapack_mod, "verify_signature",
                               side_effect=AssertionError(
                                   "导入不该读一遍整包内容验签")):
            self.api.invoke("update.pick", {"path": str(self.update)})
        flow = self.ctl.flow
        self.assertEqual(flow.update_info["signature"], "pending")
        self.assertEqual((flow._sig_ctx or {}).get("format"),
                         "zip" if not container_is_v2(self.update) else "eapk2")

    def test_scan_verifies_signature_during_extraction(self):
        logs: list[str] = []
        real_log = self.bus.log
        self.bus.log = lambda msg, level="INFO", **kw: (
            logs.append(str(msg)), real_log(msg, level, **kw))[1]
        try:
            self._scan()
        finally:
            self.bus.log = real_log
        self.assertIsNone(self.ctl.flow.error)
        self.assertEqual(self.ctl.flow.update_info["signature"], "ok")
        self.assertTrue(any("完整性校验通过" in m for m in logs), logs)

    def test_tampered_signature_fails_scan(self):
        self.api.invoke("update.pick", {"path": str(self.update)})
        with mock.patch.object(eapack_mod, "verify_entries",
                               return_value=(False, "完整性校验不通过（包内容与签名不符）")):
            self.api.invoke("pack.scan", {})
            thread = self.ctl.flow._thread
            assert thread is not None
            thread.join(60)
        self.assertIn("完整性校验未通过", self.ctl.flow.error or "")

    def test_rescan_after_signature_failure_still_fails(self):
        """回归：验签失败一次后，再点一次"比对"不能跳过校验直接放行。

        推迟验签把待验状态挂在 update_info["signature"] 上；失败后它被改成
        失败原因（不再是 pending），若只在 pending 时验，重扫就会绕过验签。
        """
        self.api.invoke("update.pick", {"path": str(self.update)})
        failure = (False, "完整性校验不通过（包内容与签名不符）")
        with mock.patch.object(eapack_mod, "verify_entries", return_value=failure) as ve:
            for attempt in range(2):
                self.api.invoke("pack.scan", {})
                thread = self.ctl.flow._thread
                assert thread is not None
                thread.join(60)
                self.assertIn("完整性校验未通过", self.ctl.flow.error or "",
                              f"第 {attempt + 1} 次比对必须仍然被验签拦下")
                self.assertIsNone(self.ctl.flow.diff,
                                  "验签失败不能留下可应用的差异计划")
            self.assertEqual(ve.call_count, 2, "每次比对都要验签")
        res = self.api.invoke("update.apply", {})
        self.assertFalse(res["ok"], f"验签失败后不应能开始应用：{res}")
        self.assertIn("请先比对", (res.get("error") or {}).get("message", ""))

    def test_rescan_reverifies_signature_after_previous_success(self):
        """上一次比对验签通过后，包被换掉再比对仍要验签（不能因为状态是 ok 就跳过）。"""
        self._scan()
        flow = self.ctl.flow
        self.assertEqual(flow.update_info["signature"], "ok")
        from app.core.differ import _new_hasher
        h = _new_hasher("blake2b")
        h.update(b"TAMPERED!!")
        new_value = h.hexdigest()
        with zipfile.ZipFile(self.update) as zf:
            items = [(i, zf.read(i.filename)) for i in zf.infolist()]
        tmp = Path(str(self.update) + ".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for info, data in items:
                if info.filename == "overrides/mods/added.jar":
                    data = b"TAMPERED!!"
                elif info.filename == "ea_hashes.json":
                    d = json.loads(data)
                    d["files"]["mods/added.jar"]["value"] = new_value
                    data = json.dumps(d, ensure_ascii=False, indent=2).encode()
                zf.writestr(info.filename, data)
        tmp.replace(self.update)
        self.api.invoke("pack.scan", {})
        flow._thread.join(60)
        self.assertIn("完整性校验未通过", flow.error or "",
                      "清单哈希被同步改掉后只剩签名能发现，重扫必须重新验签")
        self.assertIsNone(flow.diff)

    def test_failed_rescan_invalidates_previous_plan(self):
        """上一次比对成功的计划，在新一次比对失败后必须作废。

        以前扫描失败只写 error，旧的 diff + compare_root 仍在；界面「写入更新」
        可点，会拿旧计划配这次解压出的新内容写盘。
        """
        self._scan()
        flow = self.ctl.flow
        self.assertIsNotNone(flow.diff)
        # 改包内内容、不改 ea_hashes.json：第二次比对的"清单 vs 内容"校验会失败
        with zipfile.ZipFile(self.update) as zf:
            items = [(i, zf.read(i.filename)) for i in zf.infolist()]
        tmp = Path(str(self.update) + ".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for info, data in items:
                if info.filename == "overrides/mods/added.jar":
                    data = b"EVIL"
                zf.writestr(info.filename, data)
        tmp.replace(self.update)

        self.api.invoke("pack.scan", {})
        flow._thread.join(60)
        self.assertIn("内容校验失败", flow.error or "")
        self.assertIsNone(flow.diff, "失败的比对不能留着旧计划")
        self.assertIsNone(flow.compare_root)
        res = self.api.invoke("update.apply", {})
        self.assertFalse(res["ok"], f"比对失败后不应能开始应用：{res}")
        self.assertIn("请先比对", (res.get("error") or {}).get("message", ""))

    def test_scan_rejected_when_another_window_holds_lock(self):
        from app.core import pack_lock
        lock = pack_lock.PackLock(self.inst, "更新").acquire()
        try:
            self.api.invoke("update.pick", {"path": str(self.update)})
            self.api.invoke("pack.scan", {})
            self.ctl.flow._thread.join(60)
            snap = self.ctl.flow.snapshot()
            self.assertIn("正在", snap["error"] or "")
            self.assertIsNone(self.ctl.flow.diff)
        finally:
            lock.release()

    # ------------------------------------------------------------------
    # 外部改动 → 暂停（而不是直接报错作废）
    # ------------------------------------------------------------------
    def _wait(self, cond, timeout=20.0) -> bool:
        import time as _t
        end = _t.monotonic() + timeout
        while _t.monotonic() < end:
            if cond():
                return True
            _t.sleep(0.05)
        return False

    def _wait_paused(self) -> dict:
        flow = self.ctl.flow
        ok = self._wait(lambda: flow.paused is not None or not flow.busy())
        self.assertTrue(ok, "没有进入暂停，也没有结束")
        self.assertIsNotNone(flow.paused, "期望暂停，实际直接结束了")
        return flow.paused

    def test_apply_pauses_when_pack_changed_after_scan(self):
        self._scan()
        target = self.inst / "config" / "shipped.toml"
        target.write_text('tampered = true\n', encoding="utf-8")
        self.api.invoke("update.apply", {})
        paused = self._wait_paused()
        self.assertEqual(paused["stage"], "start")
        self.assertIn("config/shipped.toml", paused["files"])
        # 暂停期间一个文件都不该被改动
        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "OLD")
        self.assertEqual(target.read_text(encoding="utf-8"),
                         'tampered = true\n')

    def test_pause_keeps_repushing_state(self):
        """暂停期间要定期补发状态。

        CI（Windows）上出现过"后端已暂停、页面没收到这一条推送"：玩家看到的是
        一直卡在更新中，既没有原因也点不了继续。暂停期间每 2 s 补发一次。
        """
        self._scan()
        target = self.inst / "config" / "shipped.toml"
        target.write_text('tampered = true\n', encoding="utf-8")
        pushes = []
        flow = self.ctl.flow
        real_state = self.bus.state

        def counting(state):
            pushes.append(state.get("flow", {}).get("paused"))
            real_state(state)

        self.bus.state = counting
        try:
            self.api.invoke("update.apply", {})
            self._wait_paused()
            before = len(pushes)
            import time as _t
            _t.sleep(2.6)                  # 至少跨过一次 2 s 补发
            after = len(pushes)
        finally:
            self.bus.state = real_state
            self.api.invoke("update.pause.resume", {})
            self._wait(lambda: not flow.busy())
        self.assertGreaterEqual(before, 1, "暂停那一刻要推一次")
        self.assertGreater(after, before, "暂停期间要定期补发，否则页面永远卡住")
        self.assertTrue(any(p for p in pushes), "补发的状态里必须仍然带 paused")

    def test_pause_then_rescan_rebuilds_plan(self):
        self._scan()
        target = self.inst / "config" / "shipped.toml"
        target.write_text('tampered = true\n', encoding="utf-8")
        self.api.invoke("update.apply", {})
        self._wait_paused()
        flow = self.ctl.flow
        worker = flow._thread
        self.api.invoke("update.pause.rescan", {})
        self.assertTrue(self._wait(lambda: not flow.busy()))
        worker.join(60)
        self.assertFalse(worker.is_alive(), "重扫应由原 worker 串行完成")
        self.assertIs(flow._thread, worker, "重扫不得覆盖正在收尾的 worker 句柄")
        snap = flow.snapshot()
        self.assertIsNone(snap["paused"])
        self.assertIsNone(snap["error"])
        # 重新扫描后：被改过的文件仍在计划里，别的文件仍是旧内容
        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "OLD")

    def test_pause_then_resume_applies_anyway(self):
        self._scan()
        target = self.inst / "config" / "shipped.toml"
        target.write_text('tampered = true\n', encoding="utf-8")
        self.api.invoke("update.apply", {})
        paused = self._wait_paused()
        self.assertGreaterEqual(paused["count"], 1)
        self.api.invoke("update.pause.resume", {})
        flow = self.ctl.flow
        self.assertTrue(self._wait(lambda: not flow.busy(), 60))
        self.assertIsNone(flow.error)
        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "NEW")

    def test_cancel_from_pause_then_apply_again(self):
        self._scan()
        (self.inst / "config" / "shipped.toml").write_text("tampered\n",
                                                           encoding="utf-8")
        self.api.invoke("update.apply", {})
        self._wait_paused()
        self.api.invoke("update.abort", {})
        flow = self.ctl.flow
        self.assertTrue(self._wait(lambda: not flow.busy()))
        self.assertIsNone(flow.paused)
        # 取消标志不能污染下一次更新
        self.api.invoke("pack.scan", {})
        self.assertTrue(self._wait(lambda: not flow.busy(), 60))
        self.api.invoke("update.apply", {})
        self.assertTrue(self._wait(lambda: flow.phase == "done", 60),
                        f"再次更新没有完成：{flow.phase} {flow.error}")
        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "NEW")

    def test_watch_pauses_when_file_changes_mid_apply(self):
        from app.ui_web import flow as flow_mod

        self._scan()
        real = flow_mod.execute_plan
        inst = self.inst
        flow = self.ctl.flow

        def fake_execute(plan, root, **kw):
            # 模拟"另一个程序"在应用开始后改文件：把所有目标都动一遍，
            # 还没被 Easier 处理到的那些会在下一次轮询里被发现。
            for rel in list(plan.copy):
                path = inst / rel
                if path.is_file():
                    path.write_bytes(path.read_bytes() + b"x")
            flow._last_poll = 0.0
            return real(plan, root, **kw)

        flow_mod.execute_plan = fake_execute
        try:
            self.api.invoke("update.apply", {})
            paused = self._wait_paused()
            self.assertEqual(paused["stage"], "apply")
            self.assertTrue(paused["files"])
            self.api.invoke("update.pause.resume", {})
            self.assertTrue(self._wait(lambda: not flow.busy(), 60))
        finally:
            flow_mod.execute_plan = real

    def test_kubejs_apply_then_rescan_has_no_pending_and_keeps_pcl_json(self):
        # 完整流程：包内 kubejs 文件更新，本地额外脚本保留；版本 JSON 不允许被覆盖。
        from app.core.mrpack import merge_files, parse_mrpack
        (self.inst / "kubejs").mkdir()
        (self.inst / "kubejs" / "same.js").write_text("old")
        (self.inst / "kubejs" / "local-only.js").write_text("local")
        version = self.inst / f"{self.inst.name}.json"
        version.write_text('{"id":"DemoPack","type":"release"}')
        src = self.tmp / "kubejs-apply-src"
        _write(src / "modrinth.index.json", json.dumps({
            "formatVersion": 1, "game": "minecraft",
            "versionId": "2.0.0", "name": "DemoPack", "files": [],
            "dependencies": {"minecraft": "1.20.1"},
        }))
        _write(src / "overrides" / "kubejs" / "same.js", "new")
        _write(src / "overrides" / f"{self.inst.name}.json",
               '{"id":"BROKEN","type":"release"}')
        src_zip = self.tmp / "kubejs-apply-src.zip"
        with zipfile.ZipFile(src_zip, "w") as zf:
            for p in src.rglob("*"):
                if p.is_file():
                    zf.write(p, p.relative_to(src).as_posix())
        parsed, err = parse_mrpack(src_zip)
        assert parsed is not None and not err
        update = self.tmp / "kubejs-apply.eapack"
        assert eapack_mod.export_eapack(
            source_dir=src, source_zip=src_zip, out_path=update,
            pack=parsed, merged_files=merge_files(parsed),
            strategies={}, changelog_md="# 2.0.0\n")
        self.api.invoke("update.pick", {"path": str(update)})
        self.api.invoke("pack.scan", {})
        self.ctl.flow._thread.join(60)
        self.assertIsNone(self.ctl.flow.error)
        self.api.invoke("update.apply", {})
        self.ctl.flow._thread.join(120)
        self.assertIsNone(self.ctl.flow.error)
        self.assertEqual((self.inst / "kubejs" / "same.js").read_text(), "new")
        self.assertEqual((self.inst / "kubejs" / "local-only.js").read_text(), "local")
        self.assertEqual(version.read_text(), '{"id":"DemoPack","type":"release"}',
                         "PCL 版本 JSON 不能被更新包覆盖")
        self.api.invoke("pack.scan", {})
        self.ctl.flow._thread.join(60)
        diff = self.ctl.flow.diff
        assert diff is not None
        self.assertFalse(any(c.rel_path == Path("kubejs")
                             for c in diff.added + diff.modified + diff.deleted))

    def test_rescan_ignores_local_extra_kubejs(self):
        # 复现：更新包带 kubejs/same.js，玩家本地另有 local-only.js。
        # 默认「替换重名」保留本地文件，但复扫不能把整个 kubejs 判成差异。
        from app.core.mrpack import merge_files, parse_mrpack
        (self.inst / "kubejs").mkdir()
        (self.inst / "kubejs" / "same.js").write_text("same")
        (self.inst / "kubejs" / "local-only.js").write_text("local")
        src = self.tmp / "kubejs-src"
        _write(src / "modrinth.index.json", json.dumps({
            "formatVersion": 1, "game": "minecraft",
            "versionId": "2.0.0", "name": "KubejsPack", "files": [],
            "dependencies": {"minecraft": "1.20.1"},
        }))
        _write(src / "overrides" / "kubejs" / "same.js", "same")
        src_zip = self.tmp / "kubejs-src.zip"
        with zipfile.ZipFile(src_zip, "w") as zf:
            for p in src.rglob("*"):
                if p.is_file():
                    zf.write(p, p.relative_to(src).as_posix())
        parsed, err = parse_mrpack(src_zip)
        assert parsed is not None and not err
        update = self.tmp / "kubejs.eapack"
        assert eapack_mod.export_eapack(
            source_dir=src, source_zip=src_zip, out_path=update,
            pack=parsed, merged_files=merge_files(parsed),
            strategies={}, changelog_md="# 2.0.0\n")
        self.api.invoke("update.pick", {"path": str(update)})
        self.api.invoke("pack.scan", {})
        self.ctl.flow._thread.join(60)
        self.assertIsNone(self.ctl.flow.error)
        diff = self.ctl.flow.diff
        assert diff is not None
        self.assertFalse(any(c.rel_path == Path("kubejs")
                             for c in diff.added + diff.modified + diff.deleted))

    def test_apply_updates_files_and_keeps_player_data(self):
        self._scan()
        self.api.invoke("update.apply", {})
        self.ctl.flow._thread.join(120)
        report = self.ctl.flow.report
        self.assertIsNotNone(report, self.ctl.flow.error)
        self.assertEqual(report["failed"], 0)

        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "NEW")
        self.assertEqual((self.inst / "mods" / "added.jar").read_text(), "ADDED")
        self.assertFalse((self.inst / "mods" / "local-only.jar").exists())
        self.assertEqual((self.inst / "config" / "shipped.toml").read_text(),
                         'key = "new"\n')
        # 玩家自己写的 / 智能剔除保护的，一个都不能动
        self.assertEqual((self.inst / "config" / "player.toml").read_text(),
                         "mine = 1\n")
        self.assertEqual(
            (self.inst / "config" / "sodium-options.json").read_text(),
            '{"render_distance": 8, "tuned_by": "player"}\n')

    def test_strategy_api(self):
        self._scan()
        snap = self.api.invoke("update.strategy.set",
                               {"name": "config", "value": "完全匹配"})
        self.assertTrue(snap["ok"])
        rows = {r["name"]: r for r in snap["data"]["strategies"]}
        self.assertEqual(rows["config"]["current"], "完全匹配")

        bad = self.api.invoke("update.strategy.set",
                              {"name": "config", "value": "不存在的策略"})
        self.assertFalse(bad["ok"])
        self.assertIn(bad["error"]["code"], ("ERROR", "INTERNAL"))

    def test_strategy_commit_rejected_while_worker_is_still_alive(self):
        self._scan()
        live = self.ctl.flow._thread
        self.assertIsNotNone(live)
        # 模拟 phase 已回 idle、但上一轮 worker 仍存活的可疑收尾窗口。
        class Alive:
            def is_alive(self) -> bool:
                return True
        self.ctl.flow._thread = Alive()
        self.ctl.flow.phase = "idle"
        try:
            res = self.api.invoke("update.strategies.set",
                                  {"values": {"config": "完全匹配"}})
            self.assertFalse(res["ok"])
        finally:
            self.ctl.flow._thread = live

    def test_unchecked_folder_is_skipped(self):
        self._scan()
        self.api.invoke("update.strategy.set",
                        {"name": "config", "checked": False})
        self.api.invoke("update.apply", {})
        self.ctl.flow._thread.join(120)
        self.assertEqual((self.inst / "config" / "shipped.toml").read_text(),
                         'key = "old"\n')
        self.assertEqual((self.inst / "mods" / "old.jar").read_text(), "NEW")


class SnapshotCacheCase(unittest.TestCase):
    """`Flow.snapshot()` 的变更列表缓存。

    阶段切换会反复取快照，但差异内容没变：5000 项差异重建一次列表要
    几十毫秒（还要序列化 0.5 MB 传回界面）。缓存必须只在这四样东西
    变了时才失效——多缓存一次会显示旧策略，少缓存一次就白算。
    """

    def _flow(self, n=200):
        from app.core.differ import Change, DiffResult
        from app.config import ChangeKind
        from app.ui_web.flow import Flow

        class _Bus:
            def state(self, snap):
                pass

        class _Ctl:
            def __init__(self, cache: Path):
                self._cache = cache

            def push_state(self):
                pass

            def cache_root(self) -> Path:
                self._cache.mkdir(parents=True, exist_ok=True)
                return self._cache

        import tempfile
        flow = Flow(_Ctl(Path(tempfile.mkdtemp(prefix="pe-viewcache-"))), _Bus())
        tops = ["mods", "config"]
        changes = [Change(Path(tops[i % 2]) / f"m{i}.jar",
                          ChangeKind.MODIFIED) for i in range(n)]
        flow.diff = DiffResult(added=changes[:n // 2],
                               modified=changes[n // 2:], deleted=[])
        flow.tops = tops
        flow.strategies = {"mods": "完全匹配", "config": "智能剔除"}
        flow.checked = {"mods": True, "config": True}
        return flow

    def test_phase_change_reuses_groups(self):
        flow = self._flow()
        first = flow.snapshot()
        flow.phase = "download"
        again = flow.snapshot()
        self.assertIs(again["groups"], first["groups"])
        self.assertEqual(again["phase"], "download")

    def test_strategy_change_rebuilds(self):
        flow = self._flow()
        first = flow.snapshot()
        flow.strategies["mods"] = "跳过重名"
        second = flow.snapshot()
        self.assertIsNot(second["groups"], first["groups"])
        mods = {g["top"]: g for g in second["groups"]}
        old_mods = {g["top"]: g for g in first["groups"]}
        self.assertGreater(mods["mods"]["skipped"],
                           old_mods["mods"]["skipped"])
        self.assertTrue(all(i["skipped"] for i in mods["mods"]["items"]))

    def test_checked_change_rebuilds(self):
        flow = self._flow()
        flow.snapshot()
        flow.checked["mods"] = False
        snap = flow.snapshot()
        mods = {g["top"]: g for g in snap["groups"]}["mods"]
        self.assertTrue(all(i["skipped"] for i in mods["items"]))

    def test_given_up_change_rebuilds(self):
        flow = self._flow()
        flow.snapshot()
        flow._given_up.add("mods/m0.jar")
        snap = flow.snapshot()
        paths = [i["path"] for g in snap["groups"] for i in g["items"]]
        self.assertNotIn("mods/m0.jar", paths)
        self.assertEqual(sum(snap["counts"].values()),
                         sum(len(g["items"]) for g in snap["groups"]))

    def test_cache_does_not_leak_between_sessions(self):
        flow = self._flow()
        flow.snapshot()
        flow._reset_update_state_locked()
        snap = flow.snapshot()
        self.assertEqual(snap["groups"], [])
        self.assertEqual(snap["counts"],
                         {"added": 0, "modified": 0, "deleted": 0})


if __name__ == "__main__":
    unittest.main()
