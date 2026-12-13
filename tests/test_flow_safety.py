"""更新流程的安全回归：续传残留标志、主动停止下载的语义。

两个用例都来自流程审查：它们此前会静默写盘 / 把"用户停止"当成失败，
导致待补入列表和后续"放弃"把正常文件永久剔除。
"""
from __future__ import annotations

import json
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




if __name__ == "__main__":
    unittest.main(verbosity=2)
