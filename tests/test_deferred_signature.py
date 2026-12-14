"""签名校验挪进"解压那一遍"：不为了验签把整包内容读两次。

旧流程：导入时 verify_signature 读全部内容算 sha1；点"比对"时又把整包解压
一遍。两次都是全量解压。现在导入只读元数据（signature="pending"），解压
写文件时顺手算内容摘要，再对签名——同一次读取。
"""

import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.core import container as ct
from app.core import eapack as ea
from app.core.pack_detector import PackKind
from app.core.packio import _extract_all_members
from app.core.packsign import compute_signature_v2

SETTINGS = {"schema": 1, "strategies": {"mods": "replace"}}
MANIFEST = "ea_manifest.json"


def make_signed_zip(tmp: Path, *, with_dir: bool = False) -> Path:
    path = tmp / "signed.eapack"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ea_settings.json", json.dumps(SETTINGS))
        zf.writestr("changelog.md", "# 更新\n- 修好了\n")
        if with_dir:
            zf.writestr(zipfile.ZipInfo("overrides/"), b"")
        zf.writestr("overrides/mods/a.jar", "AAA")
        zf.writestr("overrides/config/x.toml", "k = 1\n")
    ea.append_manifest_with_signature(
        path, SETTINGS, {"schema": 1, "created_at": "2026-12-15"}, True)
    return path


def make_signed_eapk2(tmp: Path) -> Path:
    """EAPK2：签名口径不含目录条目（与 PackWriter.finish 的 v2 路径一致）。"""
    path = tmp / "signed_v2.eapack"
    items = [
        ("ea_settings.json", json.dumps(SETTINGS).encode()),
        ("changelog.md", "# 更新\n- 修好了\n".encode()),
        ("overrides/mods/a.jar", b"AAA"),
        ("overrides/config/x.toml", b"k = 1\n"),
    ]
    entries = [(n, len(d), hashlib.sha1(d).hexdigest()) for n, d in items]
    manifest = {"schema": 1, "signature_version": 2,
                "created_at": "2026-12-15"}
    manifest["signature"] = compute_signature_v2(SETTINGS, manifest, entries)
    with ct.ContainerWriter(path) as w:
        for n, d in items[:2]:                     # 元数据放前面（inline）
            w.add_inline(n, d)
        w.add_inline(MANIFEST, json.dumps(manifest).encode())
        for n, d in items[2:]:
            w.add_bytes(n, d)
        w.close()
    return path


class InspectDeferredCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-defer-"))

    def _digests(self, pack: Path) -> dict:
        out = self.tmp / ("x-" + str(os.getpid()) + "-" + pack.stem)
        out.mkdir(parents=True, exist_ok=True)
        digests: dict = {}
        _extract_all_members(pack, out, None, "", content_digest=digests)
        return digests

    def test_zip_signature_is_pending_and_verifies_from_digests(self):
        pack = make_signed_zip(self.tmp)
        deep = ea.inspect_update(pack, deep=True)
        self.assertEqual(deep["signature"], "ok", deep["signature"])
        info = ea.inspect_update(pack, deep=False)
        self.assertEqual(info["kind"], PackKind.UPDATE)
        self.assertEqual(info["signature"], "pending")
        self.assertIsNone(info["signature_ok"])
        ctx = info["sig_ctx"]
        self.assertEqual(ctx["format"], "zip")
        ok, why = ea.verify_entries(ctx, self._digests(pack))
        self.assertTrue(ok, why)

    def test_eapk2_signature_verifies_from_digests(self):
        pack = make_signed_eapk2(self.tmp)
        self.assertEqual(ea.inspect_update(pack)["signature"], "ok")
        info = ea.inspect_update(pack, deep=False)
        self.assertEqual(info["signature"], "pending")
        self.assertEqual(info["sig_ctx"]["format"], "eapk2")
        ok, why = ea.verify_entries(info["sig_ctx"], self._digests(pack))
        self.assertTrue(ok, why)

    def test_tampered_digest_fails(self):
        pack = make_signed_zip(self.tmp)
        ctx = ea.inspect_update(pack, deep=False)["sig_ctx"]
        digests = self._digests(pack)
        digests["overrides/mods/a.jar"] = (3, hashlib.sha1(b"BBB").hexdigest())
        ok, why = ea.verify_entries(ctx, digests)
        self.assertFalse(ok)
        self.assertIn("不通过", why)

    def test_zip_with_dir_entry_still_verifies(self):
        """回归：带空目录条目的 zip 曾会被自己的验签判成"内容与签名不符"。"""
        pack = make_signed_zip(self.tmp, with_dir=True)
        ok, why = ea.verify_signature(pack)
        self.assertTrue(ok, why)
        info = ea.inspect_update(pack, deep=False)
        ok2, why2 = ea.verify_entries(info["sig_ctx"], self._digests(pack))
        self.assertTrue(ok2, why2)

    def test_unsigned_pack_needs_no_deferred_work(self):
        path = self.tmp / "plain.eapack"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ea_settings.json", json.dumps(SETTINGS))
            zf.writestr("ea_manifest.json", json.dumps({"schema": 1}))
            zf.writestr("overrides/mods/a.jar", "AAA")
        info = ea.inspect_update(path, deep=False)
        self.assertEqual(info["signature"], "unsigned")
        self.assertTrue(info["signature_ok"])
        self.assertNotIn("sig_ctx", info)

    def test_v1_signature_is_still_verified_eagerly(self):
        """旧 v1 口径只签 CRC、不读内容：便宜，留在导入时验。"""
        path = self.tmp / "legacy.eapack"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("ea_settings.json", json.dumps(SETTINGS))
            zf.writestr("overrides/mods/a.jar", "AAA")
        # 追加一个 v1 manifest（signature_version=1，CRC 口径）
        from app.core.packsign import compute_signature
        with zipfile.ZipFile(path, "r") as zf:
            crc_entries = [(i.filename, i.file_size, i.CRC)
                           for i in zf.infolist() if i.filename != MANIFEST]
        manifest = {"schema": 1, "signature_version": 1}
        manifest["signature"] = compute_signature(SETTINGS, manifest, crc_entries)
        with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(MANIFEST, json.dumps(manifest))
        info = ea.inspect_update(path, deep=False)
        self.assertEqual(info["signature"], "ok")
        self.assertNotIn("sig_ctx", info)


if __name__ == "__main__":
    unittest.main()
