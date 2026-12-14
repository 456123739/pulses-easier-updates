"""导入更新包：一次打开拿齐类型 / 签名 / 日志。

以前一次导入会 open 三次（detect / verify / changelog）。EAPK2 的索引块在
文件尾部，每次打开都要重新解压一遍——包内文件上千时纯属白花时间。
"""

import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app.core import container as ct
from app.core import eapack as ea
from app.core.pack_detector import PackKind

SETTINGS = {"schema": 1, "strategies": {"mods": "replace"}}


def make_eapk2(tmp: Path, *, files: int = 40) -> Path:
    """EAPK2 容器（未签名的包也走这条：manifest 里没有 signature）。"""
    path = tmp / "test.eapack"
    with ct.ContainerWriter(path) as w:
        w.add_inline("ea_settings.json", json.dumps(SETTINGS).encode())
        w.add_inline("changelog.md", "# 更新\n- 修好了\n".encode())
        w.add_inline("ea_manifest.json", b'{"schema": 1}')
        for i in range(files):
            w.add_bytes(f"overrides/mods/m{i:03d}.jar", os.urandom(256))
        w.close()
    return path


def make_signed_zip(tmp: Path) -> Path:
    """走真实导出链路造一个签名 zip（v2 口径）。"""
    path = tmp / "signed.eapack"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ea_settings.json", json.dumps(SETTINGS))
        zf.writestr("changelog.md", "# 日志\n- 一条\n")
        zf.writestr("overrides/mods/a.jar", "AAA")
    ea.append_manifest_with_signature(
        path, SETTINGS, {"schema": 1, "created_at": "2026-12-14"}, True)
    return path


class InspectUpdateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-inspect-"))

    def _count_opens(self, fn):
        real = ct.open_container
        calls = []

        def counting(path, *a, **kw):
            calls.append(str(path))
            return real(path, *a, **kw)

        with mock.patch.object(ct, "open_container", counting):
            return fn(), calls

    def test_eapk2_opens_container_exactly_once(self):
        """回归：导入不该为三件事各开一次容器（EAPK2 每次都要解压索引块）。"""
        pack = make_eapk2(self.tmp)
        info, calls = self._count_opens(lambda: ea.inspect_update(pack))
        self.assertEqual(info["kind"], PackKind.UPDATE)
        self.assertEqual(len(calls), 1, f"开了 {len(calls)} 次：{calls}")

    def test_eapk2_unsigned_is_reported_as_unsigned(self):
        pack = make_eapk2(self.tmp)
        info = ea.inspect_update(pack)
        self.assertTrue(info["signature_ok"])
        self.assertEqual(info["signature"], "unsigned")
        self.assertIn("修好了", info["changelog"])

    def test_signed_zip_verifies_and_reads_changelog(self):
        pack = make_signed_zip(self.tmp)
        info = ea.inspect_update(pack)
        self.assertEqual(info["kind"], PackKind.UPDATE)
        self.assertTrue(info["signature_ok"], info["signature"])
        self.assertEqual(info["signature"], "ok")
        self.assertIn("一条", info["changelog"])

    def test_tampered_signed_pack_is_rejected(self):
        pack = make_signed_zip(self.tmp)
        # 改内容但不改签名：必须判不通过（整包重写，避免 zip 里留重复条目）
        with zipfile.ZipFile(pack) as zf:
            items = {i.filename: zf.read(i) for i in zf.infolist()}
        items["overrides/mods/a.jar"] = b"BBB"
        with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in items.items():
                zf.writestr(name, data)
        info = ea.inspect_update(pack)
        self.assertFalse(info["signature_ok"])
        self.assertIn("不通过", info["signature"])

    def test_unknown_zip_is_reported_not_raised(self):
        bogus = self.tmp / "x.zip"
        with zipfile.ZipFile(bogus, "w") as zf:
            zf.writestr("readme.txt", "hello")
        info = ea.inspect_update(bogus)
        self.assertEqual(info["kind"], PackKind.UNKNOWN)
        self.assertIn("modrinth.index.json", info["error"])

    def test_truncated_container_reports_damage(self):
        pack = make_eapk2(self.tmp)
        raw = pack.read_bytes()
        pack.write_bytes(raw[:len(raw) // 3])
        info = ea.inspect_update(pack)
        self.assertEqual(info["kind"], PackKind.UNKNOWN)
        self.assertTrue(info["error"], "损坏的包必须给出原因")

    def test_missing_file_is_reported(self):
        info = ea.inspect_update(self.tmp / "nope.eapack")
        self.assertEqual(info["kind"], PackKind.UNKNOWN)
        self.assertIn("不存在", info["error"])


if __name__ == "__main__":
    unittest.main()
