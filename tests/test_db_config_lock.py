"""config.json 的读-改-写必须串行。

以前两个线程各自"读全量 → 改一段 → 写全量"：谁后写谁赢，另一边整段消失
（白名单和下载参数同时保存就会丢一边）。这里用并发写不同 section 复现。
"""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from app.core import database as db


class ConfigLockCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-cfg-"))
        db.create_database(self.tmp)
        db.set_db_path(self.tmp)
        self.addCleanup(lambda: db.set_db_path(None))

    def test_concurrent_writes_keep_both_sections(self):
        rounds = 25
        errors = []

        def writer(fn, value, key):
            try:
                for _ in range(rounds):
                    fn(value)
            except Exception as exc:                 # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=writer, args=(
            lambda v: db.set_download_options({"multi_slots": v}), 7, "multi"))
        t2 = threading.Thread(target=writer, args=(
            lambda v: db.set_ui_options({"log_max_lines": v}), 123, "log"))

        def whitelist():
            try:
                for i in range(rounds):
                    db.set_whitelist([f"mods/a{i}.jar", "mods/b.jar"])
            except Exception as exc:                 # noqa: BLE001
                errors.append(exc)

        t3 = threading.Thread(target=whitelist)
        for t in (t1, t2, t3):
            t.start()
        for t in (t1, t2, t3):
            t.join(30)
            self.assertFalse(t.is_alive(), "写配置卡住了")

        self.assertEqual(errors, [], f"并发写配置报错：{errors}")
        cfg = db.load_db_config()
        self.assertEqual(cfg["download"]["multi_slots"], 7)
        self.assertEqual(cfg["ui"]["log_max_lines"], 123)
        self.assertIn("mods/b.jar", cfg["whitelist"],
                      "白名单被别的线程的写入覆盖了")

    def test_update_db_config_reports_mutate_failure(self):
        before = json.dumps(db.load_db_config(), sort_keys=True)

        def boom(cfg):
            raise RuntimeError("故意失败")

        self.assertFalse(db.update_db_config(boom))
        after = json.dumps(db.load_db_config(), sort_keys=True)
        self.assertEqual(before, after, "失败的修改不许落盘")

    def test_first_save_on_fresh_db_works(self):
        """新建库还没有 config.json：第一次保存必须真的写进去。"""
        fresh = Path(tempfile.mkdtemp(prefix="pe-cfg2-"))
        db.create_database(fresh)
        db.set_db_path(fresh)
        db.set_download_options({"multi_slots": 6})
        self.assertEqual(db.get_download_options()["multi_slots"], 6)


class CheckpointSelfHealCase(unittest.TestCase):
    """检查点残留 .tmp / 半截 JSON：不能让玩家的续传入口凭空消失。"""

    def setUp(self):
        from app.core import checkpoint as cp_mod
        self.cp = cp_mod
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-cp-"))
        db.create_database(self.tmp)
        db.set_db_path(self.tmp)
        self.addCleanup(lambda: db.set_db_path(None))

    def _cp(self, root: Path):
        return self.cp.Checkpoint(pack_root=str(root), stage="apply",
                                  done=["a.jar"], remaining=["b.jar"],
                                  done_count=1)

    def test_truncated_main_file_falls_back_to_tmp(self):
        root = self.tmp / "pack"
        root.mkdir()
        cp = self._cp(root)
        path = self.cp.checkpoint_path(root)
        path.write_text('{"pack_root": "', encoding="utf-8")     # 半截 JSON
        path.with_name(path.name + ".tmp").write_text(
            json.dumps(cp.to_dict()), encoding="utf-8")          # 原子写残留
        got = self.cp.load_checkpoint(root)
        self.assertIsNotNone(got, "主文件坏了应该用 .tmp 自愈")
        self.assertEqual(got.done, ["a.jar"])

    def test_garbage_fields_do_not_crash(self):
        root = self.tmp / "pack2"
        root.mkdir()
        path = self.cp.checkpoint_path(root)
        path.write_text(json.dumps({
            "pack_root": str(root), "stage": "apply",
            "done": "不是列表", "remaining": 5,
            "updated_at": "昨天", "done_count": "很多",
            "failed": ["不是字典"],
        }), encoding="utf-8")
        got = self.cp.load_checkpoint(root)
        self.assertIsNotNone(got)
        self.assertEqual(got.done, [])
        self.assertEqual(got.done_count, 0)
        self.assertEqual(got.failed, [])

    def test_scan_skips_broken_and_reports_good(self):
        root = self.tmp / "pack3"
        root.mkdir()
        good = self.cp.checkpoint_path(root)
        good.write_text(json.dumps(self._cp(root).to_dict()), encoding="utf-8")
        bad = self.tmp / "cache" / "checkpoints" / "broken.json"
        bad.write_text("{oops", encoding="utf-8")
        found = self.cp.scan_checkpoints()
        self.assertTrue(any(c.pack_root == str(root) for c in found),
                        "坏文件不该让好检查点一起丢")


if __name__ == "__main__":
    unittest.main()
