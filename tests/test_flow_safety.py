"""更新流程的安全回归：续传残留标志、主动停止下载的语义。

两个用例都来自流程审查：它们此前会静默写盘 / 把"用户停止"当成失败，
导致待补入列表和后续"放弃"把正常文件永久剔除。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

from app.core import database as db
from app.core import eapack as eapack_mod
from app.core import pack_lock
from app.core.downloader import DownloadResult
from app.core.mrpack import merge_files, parse_mrpack
from app.ui_web.api import Api
from app.ui_web.controller import AppController
from app.ui_web.events import EventBus


def w(p: Path, t: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(t, encoding="utf-8")


def wait(cond, t=30.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class FakeEngine:
    """行为与 RideX 一致：中止时每个任务返回 ok=False + aborted=True。"""

    def __init__(self):
        self.entered = threading.Event()

    def download_files(self, tasks, target_dir, threads=None, progress=None,
                       log=None, byte_progress=None, should_abort=None,
                       on_file_done=None, **_kw):
        self.entered.set()
        while not should_abort():
            time.sleep(0.01)
        return [DownloadResult(t, False, None, "用户中止", aborted=True)
                for t in tasks]


"""续传失败后的残留标志：普通「比对」不得直接写盘（回归）。"""






class ResumePendingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r1-"))
        db.create_database(self.tmp / "db")
        self.p = mock.patch.object(db, "_APP_CFG", self.tmp / "app-config.json")
        self.p.start(); self.addCleanup(self.p.stop)
        db.set_db_path(self.tmp / "db")
        self.pack = self.tmp / "pack"
        w(self.pack / "mods" / "a.jar", "A")
        w(self.pack / "config" / "c.toml", "c = 1\n")
        self.bus = EventBus()
        self.ctl = AppController(self.bus)
        self.api = Api(self.ctl, self.bus)
        self.update = self._build()

    def _build(self):
        src = self.tmp / "src"
        w(src / "modrinth.index.json", json.dumps({
            "formatVersion": 1, "game": "minecraft", "versionId": "1.1",
            "name": "R", "files": [], "dependencies": {"minecraft": "1.20.1"}}))
        w(src / "overrides" / "mods" / "a.jar", "A2")
        z = self.tmp / "R.zip"
        with zipfile.ZipFile(z, "w") as zf:
            for f in src.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(src).as_posix())
        parsed, err = parse_mrpack(z)
        assert parsed is not None, err
        out = self.tmp / "R.eapack"
        assert eapack_mod.export_eapack(
            source_dir=src, source_zip=z, out_path=out, pack=parsed,
            merged_files=merge_files(parsed), strategies={}, changelog_md="# 1.1\n")
        return out

    def tearDown(self):
        try:
            th = self.ctl.flow._thread
            if th is not None:
                th.join(30)
            self.ctl.flow.clear()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plain_scan_after_failed_resume_does_not_write(self):
        self.api.invoke("app.pick_pack", {"path": str(self.pack)})
        # 造一份续传记录（等价于上次更新下到一半被杀）
        flow = self.ctl.flow
        flow.update_zip = self.update
        flow.tasks = []
        flow._done_paths = set()
        flow._write_resume()

        # 第 1 步：另一个窗口占着整合包 → 续传的扫描拿不到锁，续传失败
        busy_lock = pack_lock.PackLock(self.pack, "更新").acquire()
        res = self.api.invoke("update.resume", {})
        self.assertTrue(res["ok"], res)
        flow._thread.join(60)
        busy_lock.release()
        print("  [1] 续传后 phase=%r error=%r _resume_pending=%r diff=%r"
              % (flow.phase, flow.error, flow._resume_pending, flow.diff))
        self.assertIsNotNone(flow.error)          # 这一轮确实失败了
        self.assertIsNone(flow.diff)
        self.assertTrue(flow._resume_pending, "残留标志")

        # 第 2 步：用户只点「比对变更」（没有点「写入更新」）
        before = (self.pack / "mods" / "a.jar").read_text()
        res = self.api.invoke("pack.scan")
        self.assertTrue(res["ok"], res)
        ok = wait(lambda: not flow.busy(), 60)
        flow._thread.join(120)
        after = (self.pack / "mods" / "a.jar").read_text()
        print("  [2] 只调用 pack.scan 之后：phase=%r error=%r 文件 %r -> %r"
              % (flow.phase, flow.error, before, after))
        print("  [2] report=%r done=%r" % (flow.report,
                                           flow.snapshot()["done"]))
        # 修好的行为：只点比对 = 只比对，文件必须原样不动
        self.assertEqual(after, before,
                         "只按了「比对」却把整合包写了（没有调用 update.apply）")
        self.assertEqual(flow.phase, "idle")
        self.assertFalse(flow._resume_pending, "普通比对必须清掉残留的续传标志")




"""下载中点「停止下载」不能被当成"N 个文件下载失败"（回归）。"""






class StopDownloadCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r4-"))
        db.create_database(self.tmp / "db")
        self.p = mock.patch.object(db, "_APP_CFG", self.tmp / "app-config.json")
        self.p.start(); self.addCleanup(self.p.stop)
        db.set_db_path(self.tmp / "db")
        self.pack = self.tmp / "pack"
        w(self.pack / "mods" / "a.jar", "A")
        w(self.pack / "config" / "c.toml", "c = 1\n")
        self.bus = EventBus(); self.ctl = AppController(self.bus)
        self.api = Api(self.ctl, self.bus)
        self.engine = FakeEngine()
        self.ctl.engine = lambda: self.engine        # 只替换下载引擎
        self.update = self._build()

    def _build(self):
        src = self.tmp / "src"
        idx = {"formatVersion": 1, "game": "minecraft", "versionId": "1.1",
               "name": "R", "dependencies": {"minecraft": "1.20.1"},
               "files": [{"path": "mods/net.jar",
                          "hashes": {"sha1": "0" * 40},
                          "downloads": ["https://example.invalid/net.jar"],
                          "fileSize": 1234}]}
        w(src / "modrinth.index.json", json.dumps(idx))
        w(src / "overrides" / "mods" / "a.jar", "A2")
        z = self.tmp / "R.zip"
        with zipfile.ZipFile(z, "w") as zf:
            for f in src.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(src).as_posix())
        parsed, err = parse_mrpack(z); assert parsed is not None, err
        out = self.tmp / "R.eapack"
        assert eapack_mod.export_eapack(
            source_dir=src, source_zip=z, out_path=out, pack=parsed,
            merged_files=merge_files(parsed), strategies={}, changelog_md="# 1.1\n")
        return out

    def tearDown(self):
        try:
            th = self.ctl.flow._thread
            if th: th.join(30)
            self.ctl.flow.clear()
        except Exception: pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stop_during_download_is_clean_abort(self):
        flow = self.ctl.flow
        self.api.invoke("app.pick_pack", {"path": str(self.pack)})
        self.api.invoke("update.pick", {"path": str(self.update)})
        self.api.invoke("pack.scan"); flow._thread.join(60)
        assert flow.error is None, flow.error
        print("  [0] tasks=", [t.rel_path for t in flow.collect_tasks()])
        self.bus.drain()
        self.api.invoke("update.apply")
        self.assertTrue(self.engine.entered.wait(10))
        print("  [1] 下载中 phase=%r" % flow.phase)
        self.api.invoke("update.abort")               # 用户点「停止下载」
        flow._thread.join(60)
        evs = [e for e in self.bus.drain() if e["type"] in ("log", "state")]
        logs = [e["data"]["message"] for e in evs if e["type"] == "log"]
        print("  [2] 结束后 phase=%r error=%r pending=%r"
              % (flow.phase, flow.error, flow.pending))
        print("  [2] 日志：", logs)
        print("  [2] snapshot.pending =", flow.snapshot()["pending"])
        print("  [2] resume.json =", flow._resume_file().read_text(encoding="utf-8"))
        self.assertFalse(any("下载失败" in m for m in logs),
                         "用户主动停止不应被记成下载失败")
        self.assertEqual(flow.pending, [], "主动停止不应留下待补入列表")




class ResumeRecordCase(ResumePendingCase):
    def setUp(self):
        super().setUp()
        # 续传记录写在 controller.cache_root() 下：测试必须用它自己的目录，
        # 否则会读到/写到真实用户的缓存（也会和其他用例互相污染）。
        self.cache = self.tmp / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.ctl.cache_root = lambda: self.cache

    """续传记录的保存期与归属（审查：#1 记录被提前删 / 跨包覆盖）。

    「继续上次更新」= 先 import_update 再扫描。记录如果在 import 时就删了，
    只要扫描失败（包锁被占 / 更新包被移走 / 磁盘满），玩家的恢复点就永久
    消失，只能从头重下。
    """

    def test_resume_import_preserves_record_until_a_new_plan_exists(self):
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        self.api.invoke("update.pick", {"path": str(self.update)})
        flow.update_zip = self.update
        flow._done_paths = {"mods/a.jar"}
        flow.tasks = []
        flow._write_resume()
        self.assertIsNotNone(flow.resume_info(), "记录应已写入")

        # resume 路径显式保留：先 import 再扫描；扫描这次失败记录也得在
        flow.import_update(str(self.update), preserve_resume=True)
        self.assertIsNotNone(
            flow.resume_info(),
            "续传导入不能顺手删掉续传记录——扫描一失败就再也找不到")

    def test_fresh_import_clears_stale_resume(self):
        """玩家主动换了一个更新包，旧包的「继续上次更新」必须立即失效。

        否则点一下就会被 bind_pack 换回旧包+旧策略，属于静默改目标。
        """
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow._done_paths = {"mods/a.jar"}
        flow._write_resume()
        self.assertIsNotNone(flow.resume_info())
        flow.import_update(str(self.update))
        self.assertIsNone(flow.resume_info(),
                          "普通导入是新计划，旧续传入口不能还挂着")

    def test_scan_success_clears_the_stale_record(self):
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow._done_paths = {"mods/a.jar"}
        flow._write_resume()
        self.assertIsNotNone(flow.resume_info())
        # 全新比对成功 = 旧记录过期
        flow._resume_pending = False
        flow._clear_resume()
        self.assertIsNone(flow.resume_info())

    def test_records_are_per_pack(self):
        flow = self.ctl.flow
        other = self.tmp / "pack2"
        w(other / "mods" / "b.jar", "B")
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow._done_paths = {"mods/a.jar"}
        flow._write_resume()
        flow.set_pack_root(other)
        flow.update_zip = self.update
        flow._done_paths = {"mods/b.jar", "mods/c.jar"}
        flow._write_resume()

        cache = self.ctl.cache_root()
        files = sorted(p.name for p in cache.glob("resume-*.json"))
        self.assertEqual(len(files), 2, f"两个包应各有一份记录：{files}")
        flow.set_pack_root(self.pack)
        data = flow._read_resume()
        self.assertIsNotNone(data)
        self.assertEqual(Path(str(data["pack"])).name, self.pack.name)
        self.assertEqual(data["completed"], ["mods/a.jar"],
                         "读回来的必须是这个包自己的记录")

    def test_resume_binds_pack_into_the_window(self):
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow._done_paths = set()
        flow._write_resume()
        # 模拟"先清空整合包，再点继续上次更新"
        self.api.invoke("pack.clear", {})
        self.assertIsNone(self.ctl.snapshot()["pack"])
        flow.resume()
        self.assertTrue(wait(lambda: flow.phase in ("scan", "idle"), 20))
        snap = self.ctl.snapshot()
        self.assertIsNotNone(snap["pack"],
                             "续传必须把整合包绑回界面，否则界面显示无包、磁盘却在改它")
        self.assertEqual(Path(snap["pack"]["path"]).name, self.pack.name)

    def test_resume_write_survives_concurrent_done_marks(self):
        """下载线程一边 add(pending)、一边写记录：不能把整次写弄失败。"""
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow._done_paths = set()
        stop = threading.Event()
        warnings = []
        flow.bus.log = lambda msg, level="INFO", *a, **k: (
            warnings.append(msg) if "续传记录写入失败" in str(msg) else None)

        def writer():
            i = 0
            while not stop.is_set():
                flow._write_resume()
                i += 1
                if i > 200:
                    break

        def adder():
            for i in range(500):
                flow._done_paths.add(f"mods/m{i}.jar")

        t1 = threading.Thread(target=adder)
        t2 = threading.Thread(target=writer)
        t1.start(); t2.start()
        t1.join(30); stop.set(); t2.join(30)
        self.assertEqual(warnings, [], f"记录写失败：{warnings[:3]}")
        data = flow._read_resume()
        self.assertIsNotNone(data, "记录必须是可读的完整 JSON")
        self.assertGreater(len(data["completed"]), 400,
                           "并发写入不能把已完成清单截断")
        flow._write_resume()          # 全部 add 完之后再写一次：必须一条不少
        data = flow._read_resume()
        self.assertEqual(len(data["completed"]), 500,
                         "最终记录应包含全部 500 条")


    @unittest.skipIf(os.name == "nt", "Windows 路径本来就不区分大小写")
    def test_case_distinct_pack_paths_do_not_share_record(self):
        flow = self.ctl.flow
        lower = self.tmp / "pack"
        upper = self.tmp / "Pack"
        self.assertNotEqual(flow._root_key(lower), flow._root_key(upper),
                            "POSIX 上两个不同目录不能共用一份续传记录")

    def test_malformed_resume_fields_do_not_break_snapshot(self):
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow._resume_file().write_text(json.dumps({
            "pack": str(self.pack), "update": str(self.update),
            "completed": [], "total": "not-a-number"}), encoding="utf-8")
        snap = flow.snapshot()      # 一条坏记录不能让整个状态接口崩掉
        self.assertIsNone(snap["resume"])

    def test_resume_with_string_completed_is_rejected(self):
        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow._resume_file().write_text(json.dumps({
            "pack": str(self.pack), "update": str(self.update),
            "completed": "mods/a.jar", "total": 1}), encoding="utf-8")
        self.assertIsNone(flow.resume_info(),
                          "字符串不能当路径列表被逐字符拆开")


class ApplyCancelCase(ResumePendingCase):
    """应用阶段取消：不能"报已中止、其实全写完了"（审查 #3/#4）。"""

    def test_execute_plan_stops_between_files(self):
        from app.core import updater
        from app.core.differ import Change, DiffResult
        from app.config import ChangeKind
        from app.core.updater import PlanSource, SourceLayer

        src = self.tmp / "newsrc"
        for i in range(30):
            w(src / f"mods/m{i}.jar", f"N{i}")
        dst = self.tmp / "dst"
        dst.mkdir()
        changes = [Change(Path(f"mods/m{i}.jar"), ChangeKind.ADDED)
                   for i in range(30)]
        diff = DiffResult(added=changes)
        plan = updater.build_plan(diff, {"mods": True},
                                  {"mods": "完全匹配"},
                                  source=PlanSource([SourceLayer(src)]))
        seen = {"n": 0}

        def abort_after_five():
            seen["n"] += 1
            return seen["n"] > 12

        report = updater.execute_plan(
            plan, dst, source=PlanSource([SourceLayer(src)]),
            should_abort=abort_after_five)
        self.assertTrue(report["aborted"], "取消必须体现在报告里")
        self.assertLess(report["applied"], 30, "取消之后不该继续写剩下的文件")
        self.assertGreater(report["applied"], 0, "取消前已写的项要如实计数")

    def test_cancel_during_scan_does_not_auto_start_download(self):
        flow = self.ctl.flow
        calls = {"apply": 0}

        def fake_scan():
            flow.diff = None          # 交给下面的分支判断
            flow._resume_pending = True
            flow.diff = _empty_diff()

        def fake_prepare():
            calls["apply"] += 1
            return 0

        flow._scan_once_worker = fake_scan
        flow._prepare_apply = fake_prepare
        flow.abort()
        flow._run_flow_worker("scan")
        self.assertEqual(calls["apply"], 0,
                         "扫描期间点了取消，跑完不能自动开始下载")
        self.assertEqual(flow.phase, "idle")


    def test_abort_keeps_real_failures_in_report(self):
        from app.core.differ import Change, DiffResult
        from app.config import ChangeKind

        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow.compare_root = self.tmp / "new-files"
        w(flow.compare_root / "mods" / "a.jar", "NEW")
        flow.diff = DiffResult(added=[Change(Path("mods/a.jar"), ChangeKind.ADDED)])
        report = {"applied": 1, "deleted": 0, "aborted": True,
                  "failed": [{"rel": "mods/b.jar", "error": "disk full"}]}
        with mock.patch("app.ui_web.flow.execute_plan", return_value=report), \
                mock.patch("app.ui_web.flow.verify_after_update", return_value=[]) as verify:
            flow._apply_once_worker()
        self.assertEqual(flow.report["failed"], 1,
                         "取消不能把此前真实的写入失败抹成 0")
        verify.assert_not_called()

    def test_abort_after_completed_plan_still_verifies(self):
        """取消恰好落在最后一次搬运之后：计划已完整，不能跳过复核。"""
        from app.core.differ import Change, DiffResult
        from app.config import ChangeKind

        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        flow.compare_root = self.tmp / "new-files"
        w(flow.compare_root / "mods" / "a.jar", "NEW")
        flow.diff = DiffResult(added=[Change(Path("mods/a.jar"), ChangeKind.ADDED)])

        def completed(*_args, **_kwargs):
            flow._abort.set()
            return {"applied": 1, "deleted": 0, "aborted": False, "failed": []}

        with mock.patch("app.ui_web.flow.execute_plan", side_effect=completed), \
                mock.patch("app.ui_web.flow.verify_after_update", return_value=[]) as verify:
            flow._apply_once_worker()
        verify.assert_called_once()
        self.assertEqual(flow.phase, "done")

    def test_last_operation_cancel_marks_aborted(self):
        """只有一项（且是最后一项）时，操作内部被取消也要标 aborted。

        这条路径以前只在"下一次循环开头"检查，唯一目录失败后循环就结束了，
        于是 checkpoint 被写成 verify —— 恢复时会说成"搬运跑完、可能在校验
        中断"，与真实磁盘状态不符。这里直接把目录操作置为"因取消失败"。
        """
        from app.core import updater
        from app.core.differ import Change, DiffResult
        from app.config import ChangeKind
        from app.core.transfer import TransferResult
        from app.core.updater import PlanSource, SourceLayer

        src = self.tmp / "dirsrc"
        w(src / "config" / "inner" / "c0.toml", "v0")
        dst = self.tmp / "dirdst"
        dst.mkdir()
        change = Change(Path("config"), ChangeKind.ADDED, is_folder_level=True)
        plan = updater.build_plan(DiffResult(added=[change]), {"config": True},
                                  {"config": "完全匹配"},
                                  source=PlanSource([SourceLayer(src)]))
        self.assertTrue(plan.replace_dirs, "前置：计划里应有一个整目录操作")
        state = {"aborted": False}

        def fake_replace(*_args, **_kwargs):
            state["aborted"] = True
            return False, TransferResult(False, "已取消")

        with mock.patch("app.core.updater._replace_dir", side_effect=fake_replace):
            report = updater.execute_plan(
                plan, dst, source=PlanSource([SourceLayer(src)]),
                should_abort=lambda: state["aborted"])
        self.assertTrue(report["aborted"],
                        "最后一项在内部被取消，必须标 aborted")
        self.assertEqual(report["applied"], 0)

def _empty_diff():
    from app.core.differ import DiffResult
    return DiffResult()


class RetryAsyncCase(ResumePendingCase):
    """「重试」不能堵住界面桥（审查 #2）。"""

    def test_retry_returns_immediately_and_is_guarded(self):
        from app.core.downloader import DownloadTask

        flow = self.ctl.flow
        task = DownloadTask(rel_path="mods/a.jar",
                            urls=["http://127.0.0.1:9/x"], sha1="",
                            file_size=1)
        flow.tasks = [task]
        flow.update_zip = self.update
        started = threading.Event()

        class SlowEngine:
            def download_files(self, tasks, target_dir, threads=None,
                               progress=None, log=None, byte_progress=None,
                               should_abort=None, on_file_done=None, **_kw):
                started.set()
                time.sleep(0.8)
                return [DownloadResult(tasks[0], False, None, "仍然失败")]

        self.ctl.engine = lambda: SlowEngine()
        t0 = time.monotonic()
        res = flow.retry("mods/a.jar")
        elapsed = time.monotonic() - t0
        self.assertTrue(res.get("started"))
        self.assertLess(elapsed, 0.4,
                        f"retry 必须立刻返回（实测 {elapsed*1000:.0f} ms）")
        self.assertTrue(started.wait(5))
        self.assertIn("mods/a.jar", flow.snapshot()["retrying"],
                      "重试中要能在状态里看到（界面据此禁用按钮）")
        with self.assertRaises(Exception):
            flow.retry("mods/a.jar")      # 同一个文件不许并发重试
        self.assertTrue(wait(lambda: "mods/a.jar" not in flow.snapshot()["retrying"], 10))

    def test_successful_retry_is_recorded_for_resume(self):
        from app.core.downloader import DownloadTask

        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        flow.update_zip = self.update
        task = DownloadTask(rel_path="mods/a.jar",
                            urls=["http://127.0.0.1:9/x"], file_size=1)
        flow.tasks = [task]
        flow.pending = [{"path": "mods/a.jar", "error": "network"}]

        class GoodEngine:
            def download_files(self, tasks, target_dir, **kwargs):
                return [DownloadResult(tasks[0], True, target_dir / "mods/a.jar")]

        self.ctl.engine = lambda: GoodEngine()
        flow.retry("mods/a.jar")
        self.assertTrue(wait(lambda: not flow.busy(), 10))
        self.assertEqual(flow.pending, [])
        record = flow._read_resume()
        self.assertIsNotNone(record)
        self.assertIn("mods/a.jar", record["completed"],
                      "补入成功也要记进 completed，否则中断后还会重下")

    def test_retry_blocks_apply_and_pack_switch_until_finished(self):
        from app.core.downloader import DownloadTask

        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        task = DownloadTask(rel_path="mods/a.jar",
                            urls=["http://127.0.0.1:9/x"], file_size=1)
        flow.tasks = [task]
        started = threading.Event()
        release = threading.Event()

        class SlowEngine:
            def download_files(self, tasks, target_dir, **kwargs):
                started.set()
                release.wait(5)
                return [DownloadResult(tasks[0], False, None, "failed")]

        self.ctl.engine = lambda: SlowEngine()
        flow.retry("mods/a.jar")
        self.assertTrue(started.wait(3))
        try:
            self.assertTrue(flow.busy(), "后台重试也是更新流程的一部分")
            with self.assertRaises(Exception):
                flow.set_pack_root(None)
            self.assertIn("mods/a.jar", flow.snapshot()["retrying"],
                          "切包守卫不能把仍在运行的 retry 标记清掉")
        finally:
            release.set()
        self.assertTrue(wait(lambda: not flow.busy(), 10))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class RetrySessionCase(ResumePendingCase):
    """后台 retry 不能跨越会话改状态（审查：旧 worker 删新会话 pending）。"""

    def test_old_retry_worker_cannot_touch_new_session(self):
        from app.core.downloader import DownloadTask

        flow = self.ctl.flow
        flow.set_pack_root(self.pack)
        task = DownloadTask(rel_path="mods/a.jar",
                            urls=["http://127.0.0.1:9/x"], file_size=1)
        flow.tasks = [task]
        started = threading.Event()
        release = threading.Event()

        class SlowEngine:
            def download_files(self, tasks, target_dir, **kwargs):
                started.set()
                release.wait(5)
                return [DownloadResult(tasks[0], True, target_dir / "mods/a.jar")]

        self.ctl.engine = lambda: SlowEngine()
        flow.retry("mods/a.jar")
        self.assertTrue(started.wait(3))
        # 强制换一代（等价于清空后重新开始），再放旧 worker 回来
        with flow._lock:
            flow._session += 1
        flow.pending = [{"path": "mods/a.jar", "error": "NEW SESSION"}]
        release.set()
        self.assertTrue(wait(lambda: not flow._retrying, 10))
        self.assertEqual(flow.pending,
                         [{"path": "mods/a.jar", "error": "NEW SESSION"}],
                         "旧会话的 retry 不能删掉新会话的待补入项")
