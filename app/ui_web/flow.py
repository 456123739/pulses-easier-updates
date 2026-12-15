"""
flow.py — 更新流程的无头实现（导入 → 比对 → 下载 → 应用）
------------------------------------------------
Tk 界面那套流程（player_view.py，约 3000 行）把"流程"和"控件"拌在一起：
状态散在几十个实例属性上、进度靠 ui_post 回主线程。Web 界面需要
同样的流程但没有 Tk，所以把**判定与编排**收敛到这里：

- 状态只有一份（Flow 实例），UI 通过 snapshot 拿快照、通过事件拿进度；
- 线程只碰 core，绝不碰界面；
- 策略/勾选由 UI 传进来（dict），不在这里读控件。

流程与 Tk 版一致：
    导入更新包 → 解压/清单比对 → 建策略表 → 收集下载任务
    → 引擎下载到缓存 → build_plan/execute_plan → 复核
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

from ..config import (Strategy, default_strategy_for_dir,
                      default_strategy_for_file, is_instance_version_file,
                      strategy_list_for)
from ..core import config_exclude
from ..core import recover as recover_mod
from ..core import database as db
from ..core import eapack as eapack_mod
from ..core import checkpoint as checkpoint_mod
from ..core import downloader as downloader_mod
from ..core import pack_lock, pack_watch
from ..core.apply_rules import is_checked as _rule_is_checked
from ..core.apply_rules import (normalize_keys, normalize_strategies,
                                 resolve_strategy, will_skip, will_skip_n)
from ..core.differ import DiffResult, diff_from_manifest, diff_packs_parallel
from ..core.downloader import DownloadTask
from ..core.mrpack import (is_reserved_root_name, locate_content_root,
                           merge_files, parse_mrpack)
from ..core.pack_detector import PackKind
from ..core.packio import _extract_all_members, _extract_root_members, _zip_layout
from ..core.updater import (PlanSource, SourceLayer, build_plan,
                            execute_plan, verify_after_update)

PHASE_IDLE = "idle"
PHASE_SCAN = "scan"
PHASE_DOWNLOAD = "download"
PHASE_APPLY = "apply"
PHASE_DONE = "done"


class FlowError(RuntimeError):
    pass


def _sha1_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha1()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _merge_index_changes(diff, root: Path, content_root: Path,
                         index_hashes: dict) -> None:
    """把只在 index 里声明的文件补进 diff（added/modified，永不删）。"""
    from ..config import ChangeKind
    from ..core.differ import Change

    known = {c.rel_path.as_posix() for c in diff.added}
    known |= {c.rel_path.as_posix() for c in diff.modified}
    for rel, hashes in (index_hashes or {}).items():
        rel_s = str(rel).replace("\\", "/").strip("/")
        if not rel_s or rel_s in known:
            continue
        try:
            if (content_root / rel_s).exists():
                continue                 # 包里有同路径文件，归普通比对管
        except OSError:
            continue
        target = ""
        algo = ""
        for key in ("sha1", "sha256", "sha512"):
            value = (hashes or {}).get(key)
            if value:
                target = str(value).lower()
                algo = key
                break
        local = root / rel_s
        try:
            if not local.is_file():
                diff.added.append(Change(Path(rel_s), ChangeKind.ADDED))
                known.add(rel_s)
                continue
            if algo == "sha1" and target and _sha1_file(local) != target:
                diff.modified.append(Change(Path(rel_s), ChangeKind.MODIFIED))
                known.add(rel_s)
        except OSError:
            continue


# 旧版（全局单文件）续传记录名：只用于读取/清理迁移
RESUME_LEGACY_NAME = "resume.json"


class Flow:
    """一次更新会话的全部状态。同一个实例串行执行，不并发。"""

    def __init__(self, controller, bus):
        self.controller = controller
        self.bus = bus
        self._lock = threading.RLock()

        self.phase = PHASE_IDLE
        self.pack_root: Path | None = None
        self.update_zip: Path | None = None
        self.pack_kind: PackKind | None = None
        self.update_info: dict = {}
        self.changelog: str = ""
        # 待验签上下文（v2 签名延到解压时验，见 import_update / scan）
        self._sig_ctx: dict | None = None

        self.diff: DiffResult | None = None
        self.compare_root: Path | None = None
        self.strategies: dict[str, str] = {}
        self.checked: dict[str, bool] = {}
        self.tops: list[str] = []
        self.root_files: list[str] = []

        self.tasks: list[DownloadTask] = []
        self.results: list = []
        self.pending: list[dict] = []
        self.report: dict = {}
        self.error: str | None = None

        self._temp: Path | None = None
        self._resume_lock = threading.Lock()
        self._pack_lock: pack_lock.PackLock | None = None
        self._snapshot: dict[str, tuple[int, int]] | None = None
        self._thread: threading.Thread | None = None
        self._abort = threading.Event()
        # 更新途中检测到外部改动 → 暂停，等玩家选「继续 / 重新扫描」
        self.paused: dict | None = None
        self._pause_done = threading.Event()
        self._pause_choice = "continue"
        self._rescan_pending = False
        self._last_poll = 0.0
        self._resume_pending = False
        # 正在后台重试的路径（补入窗口逐条「重试」用）
        self._retrying: set[str] = set()
        self._done_paths: set[str] = set()
        # 取消代际：续传扫描结束时，检查与清除必须原子化（见 _prepare_apply）
        self._abort_seq = 0
        # 会话代际：清空/切包 +1，后台 retry 只允许改自己那一代的状态
        self._session = 0
        # `_done_paths` 由多个下载线程 add()，同时又有线程在写续传记录：
        # 必须用一把自己的锁（写记录时的 _resume_lock 管不到 add 那一侧）。
        self._done_lock = threading.RLock()
        # 用户在失败提示中选择「放弃」的路径：本次应用跳过，不能再次自动下载。
        self._given_up: set[str] = set()
        self._expected_hashes: dict[str, str] = {}
        # 变更列表缓存：见 _view()
        self._view_cache: tuple | None = None

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def busy(self) -> bool:
        # 后台补入重试也写下载缓存，切包/应用必须与它互斥。
        return (self.phase in (PHASE_SCAN, PHASE_DOWNLOAD, PHASE_APPLY)
                or bool(self._retrying))

    def _transition_busy(self) -> bool:
        if self.busy():
            return True
        thread = self._thread
        return bool(thread and thread.is_alive()
                    and thread is not threading.current_thread())

    def _reset_update_state_locked(self) -> None:
        self._session += 1
        self.update_zip = None
        self.pack_kind = None
        self.update_info = {}
        self.changelog = ""
        self._sig_ctx = None
        self.phase = PHASE_IDLE
        self.diff = None
        self.compare_root = None
        self.strategies = {}
        self.checked = {}
        self.tops = []
        self.root_files = []
        self.tasks = []
        self.results = []
        self.pending = []
        self.report = {}
        self.error = None
        self.paused = None
        with self._done_lock:
            self._done_paths.clear()
        self._given_up.clear()
        self._resume_pending = False
        self._rescan_pending = False
        self._snapshot = None
        self._index_tops = set()
        self._index_root_files = set()
        self._expected_hashes = {}
        self._view_cache = None
        # 活动 retry 由 worker 自己摘除；reset 清标记会让后台任务失去守卫。
        self._abort.clear()
        self._pause_done.clear()
        self._pause_choice = "continue"

    def _finish_update_reset(self) -> None:
        self._release_lock()
        self._discard_temp()

    def snapshot(self) -> dict:
        with self._lock:
            groups, counts, per_top = self._view()
            return {
                "phase": self.phase,
                "update": dict(self.update_info) if self.update_info else None,
                "strategies": self.strategy_rows(),
                "groups": groups,
                "counts": counts,
                "changeCounts": per_top,
                "tasks": len(self.tasks),
                "done": sum(1 for r in self.results if getattr(r, "ok", False)),
                "pending": list(self.pending),
                "report": dict(self.report) if self.report else None,
                "error": self.error,
                "changelog": bool(self.changelog),
                "resume": self.resume_info(),
                "paused": dict(self.paused) if self.paused else None,
                "retrying": sorted(self._retrying),
            }

    def _view(self) -> tuple[list[dict], dict, dict]:
        """变更列表 / 计数（带缓存，返回只读数据）。

        `snapshot()` 在一次更新里会被调十几次，但阶段切换并不改变差异
        内容：5000 项差异重建一次 `groups` 要 60+ ms、序列化后 0.5 MB。
        这里按「差异对象身份 + 放弃列表 + 策略 + 勾选」判断能否复用上次
        结果——只比较几个小 dict，命中时零成本。
        """
        raw = self.diff
        given_up = frozenset(self._given_up)
        strategies = dict(self.strategies)
        checked = dict(self.checked)
        cache = self._view_cache
        if (cache is not None
                and cache[0] is raw
                and cache[1] == given_up
                and cache[2] == strategies
                and cache[3] == checked):
            return cache[4], cache[5], cache[6]
        diff = self._effective_diff()
        groups = group_changes(diff, strategies, checked)
        counts = counts_of(diff)
        per_top = change_counts(diff)
        self._view_cache = (raw, given_up, strategies, checked,
                            groups, counts, per_top)
        return groups, counts, per_top

    def strategy_rows(self) -> list[dict]:
        rows = []
        for name in self.tops:
            rows.append({
                "name": name, "display": name, "isFile": False,
                "strategies": [s.value for s in strategy_list_for(name)],
                "current": self.strategies.get(name, ""),
                "checked": bool(self.checked.get(name, True)),
            })
        for name in self.root_files:
            rows.append({
                "name": name, "display": name, "isFile": True,
                "strategies": [s.value for s in strategy_list_for(name, True)],
                "current": self.strategies.get(name, ""),
                "checked": bool(self.checked.get(name, True)),
            })
        return rows

    # ------------------------------------------------------------------
    # 导入
    # ------------------------------------------------------------------
    def import_update(self, raw: str, *, preserve_resume: bool = False) -> dict:
        if self._transition_busy():
            raise FlowError("更新流程进行中，暂时不能更换更新包")
        path = Path(raw).expanduser()
        if not path.is_file():
            raise FlowError(f"文件不存在：{path}")
        if path.suffix.lower() not in (".zip", ".mrpack", ".eapack"):
            raise FlowError("请选择 .zip / .mrpack / .eapack 文件")
        # 一次打开拿齐类型 / 签名 / 日志：以前这里会为三件事各开一次容器，
        # EAPK2 的索引块（文件尾部）每次都要重新解压。
        # deep=False：v2 签名不在导入时读一遍整包内容，改到"比对解压"那次读取
        # 里顺手算摘要验签（同一遍解压，不再为验签把内容解两遍）。
        inspected = eapack_mod.inspect_update(path, deep=False)
        kind, err = inspected["kind"], inspected["error"]
        if kind == PackKind.UNKNOWN:
            raise FlowError(f"无法识别：{err}")
        signature = "unsigned"
        if kind == PackKind.UPDATE:
            if inspected["signature_ok"] is False:
                raise FlowError(
                    f"更新包完整性校验未通过：{inspected['signature']}")
            signature = inspected["signature"]

        with self._lock:
            if self._transition_busy():
                raise FlowError("更新流程进行中，暂时不能更换更新包")
            owner = self.pack_root
            self._reset_update_state_locked()
            self.update_zip = path
            self.pack_kind = kind
        if not preserve_resume:
            # 主动导入新包 = 新计划，旧包的续传入口应立即失效。
            self._clear_resume(owner=owner)
        # resume() 显式 preserve：扫描失败时记录仍在，恢复点不会自毁。
        self._finish_update_reset()

        info = {"path": str(path), "name": path.name,
                "size": path.stat().st_size, "kind": kind.value,
                "signature": signature}
        md = inspected.get("changelog") or ""
        self.changelog = md
        info["changelog"] = bool(md)
        with self._lock:
            self.update_info = info
            self._sig_ctx = inspected.get("sig_ctx")
        label = "更新包" if kind == PackKind.UPDATE else "导出包"
        self.bus.log(f"已导入{label}：{path.name}", "INFO")
        if signature == "pending":
            self.bus.log("更新包带签名：完整性将在比对解压时校验", "INFO")
        elif signature not in ("ok", "unsigned"):
            self.bus.log(f"完整性校验未通过：{signature}", "WARNING")
        return self.snapshot()

    def set_strategies(self, values: dict[str, str],
                       checked: dict[str, bool] | None = None) -> dict:
        """玩家端批量确认策略：所有选择一次写入，只重算一次快照。"""
        # phase 可能已回 idle，但上一轮 worker 还在收尾。此时改勾选会让
        # 旧 worker 继续按旧计划执行，必须和清空/切换整合包一样拦住。
        if self._transition_busy():
            raise FlowError("正在处理中，暂时不能修改更新策略")
        with self._lock:
            for name, value in (values or {}).items():
                value = str(value or "")
                if not value:
                    continue
                allowed = {s.value for s in strategy_list_for(
                    name, name in self.root_files)}
                if value not in allowed:
                    raise FlowError(f"不支持的策略：{value}")
                self.strategies[str(name)] = value
            for name, flag in (checked or {}).items():
                self.checked[str(name)] = bool(flag)
        self.controller.push_state()
        return self.snapshot()

    def clear(self) -> dict:
        with self._lock:
            if self._transition_busy():
                raise FlowError("更新流程进行中")
            self._reset_update_state_locked()
        self._finish_update_reset()
        self._clear_resume()
        return self.snapshot()

    def set_pack_root(self, root: Path | None) -> None:
        """Bind this flow to a pack and atomically discard the prior plan."""
        new_root = Path(root) if root is not None else None
        with self._lock:
            if self._transition_busy():
                raise FlowError("更新流程进行中，暂时不能切换或清空整合包")
            old_root = self.pack_root
            if old_root is not None and new_root is not None:
                try:
                    same = old_root.resolve() == new_root.resolve()
                except OSError:
                    same = old_root == new_root
            else:
                same = old_root is new_root
            if same:
                return
            self.pack_root = new_root
            self._reset_update_state_locked()
        self._finish_update_reset()
        # Keep Pack A's interruption record when selecting Pack B. The resume
        # file is global, so deleting it here would destroy the only recovery
        # record for the user's previous instance.

    # ------------------------------------------------------------------
    # 比对
    # ------------------------------------------------------------------
    def start_scan(self, strategies: dict | None = None,
                   checked: dict | None = None, *,
                   resume: bool = False) -> dict:
        # phase 已回 idle 时上一轮 worker 可能还在收尾：此时覆盖 _thread
        # 会让旧 worker 占着的 flock 挡住新 worker，产生"另一个窗口在扫描"的假错误。
        if self._transition_busy():
            raise FlowError("正在处理中")
        if self.pack_root is None:
            raise FlowError("尚未选择整合包")
        if self.update_zip is None:
            raise FlowError("尚未选择更新包")
        if strategies:
            self.strategies.update(strategies)
        if checked:
            self.checked.update(checked)
        self._begin_scan_worker(resume=resume)
        return {"started": True}

    def _prepare_scan(self, *, resume: bool = False) -> None:
        self.phase = PHASE_SCAN
        self.error = None
        # 新一次比对立即作废旧计划：扫描可能中途失败（验签/清单/锁/IO）。
        # 若失败后还留着上一次的 diff + compare_root，界面上的「写入更新」
        # 照样可点，拿旧计划配这次解压出来的内容写盘。
        self.diff = None
        self.compare_root = None
        self._abort.clear()
        if not resume:
            # 上一次续传没走完就失败时，标志会残留；普通"比对变更"绝不能
            # 因为残留标志直接写盘。只有 resume 自己传 resume=True 才保留。
            self._resume_pending = False
        # 比对期间界面要知道"在忙"：少了这次推送，玩家能反复点比对。
        self.controller.push_state()

    def _begin_scan_worker(self, *, resume: bool = False) -> None:
        self._prepare_scan(resume=resume)
        self._thread = threading.Thread(target=self._scan_worker, daemon=True)
        self._thread.start()

    def _acquire_lock(self, action: str) -> bool:
        """拿整合包占用锁；拿不到就把错误写进状态并返回 False。"""
        if self.pack_root is None:
            return True
        lock = pack_lock.PackLock(self.pack_root, action)
        try:
            lock.acquire()
        except pack_lock.PackBusy as exc:
            self.phase = PHASE_IDLE
            self.error = str(exc)
            self.bus.log(str(exc), "ERROR")
            self.controller.push_state()
            return False
        self._pack_lock = lock
        return True

    def _release_lock(self) -> None:
        lock, self._pack_lock = self._pack_lock, None
        if lock is not None:
            lock.release()

    def _scan_worker(self) -> None:
        self._run_flow_worker("scan")

    def _run_flow_worker(self, phase: str) -> None:
        while True:
            if phase == "scan":
                self._scan_once_worker()
                if self.error is not None or self.diff is None:
                    return
                if not self._resume_pending:
                    return
                self._resume_pending = False
                with self._lock:
                    abort_seq = self._abort_seq
                if self._abort.is_set():
                    # 「继续上次更新」在扫描阶段被取消：不能再自动进下载，
                    # 否则玩家点的取消会被静默丢弃（界面还显示下载中）。
                    self._abort.clear()
                    self.phase = PHASE_IDLE
                    self.bus.log("已取消（尚未开始下载）", "WARNING")
                    self.controller.push_state()
                    return
                tasks = self._prepare_apply(expected_abort_seq=abort_seq)
                if tasks == 0 and self.phase == PHASE_IDLE:
                    return
                phase = "apply"
                continue

            self._apply_once_worker()
            if not self._rescan_pending:
                return
            self._rescan_pending = False
            self._prepare_scan()
            self.controller.push_state()
            phase = "scan"

    def _scan_once_worker(self) -> None:
        try:
            zpath = self.update_zip
            root = self.pack_root
            assert zpath is not None and root is not None
            if not self._acquire_lock("扫描"):
                return
            self.bus.log(f"开始比对：{zpath.name}", "INFO")
            # 上次中断留下的 .xxx.pulses_tmp 会被当成"玩家文件"算进差异里，先收拾
            try:
                if recover_mod.has_leftovers(root):
                    stats = recover_mod.recover_leftovers(
                        root, log=lambda level, msg: self.bus.log(msg, level.upper()))
                    self.bus.log(recover_mod.summary(stats), "WARNING")
            except Exception as exc:                       # noqa: BLE001
                self.bus.log(f"清理上次残留失败：{exc}", "WARNING")
            # 每次比对换一份解压目录：旧的必须删掉，否则每点一次"比对"
            # 就泄漏一整个解压后的更新包（几百 MB）。
            old_temp = self._temp
            self._temp = Path(tempfile.mkdtemp(prefix="pe-web-"))
            if old_temp is not None and old_temp != self._temp:
                shutil.rmtree(old_temp, ignore_errors=True)
            prefix, _standard, zip_tops, _names = _zip_layout(zpath)
            content_root = (self._temp / prefix) if prefix else self._temp
            self.bus.progress("scan", "正在读更新包…", 0.02)
            _extract_root_members(zpath, content_root, prefix)

            recorded = eapack_mod.read_hashes(zpath) or {}
            manifest = recorded.get("files") or {}
            folders = recorded.get("folders") or {}
            saves_worlds = recorded.get("saves_worlds") or {}
            index_hashes = dict(recorded.get("index") or {})
            # "要下载的文件"（index 声明、包内没有）不在 ea_hashes 里，
            # 只能从更新包的 modrinth.index.json 拿。少了这一步，它们既不会
            # 出现在变更列表里、也永远不会被下载（Tk 版一直是这么补的）。
            index_tops: set[str] = set()
            index_root_files: set[str] = set()
            try:
                up_pack, _up_err = parse_mrpack(zpath)
                for item in getattr(up_pack, "files", []) or []:
                    rel = str(getattr(item, "path", "") or "")
                    if not rel:
                        continue
                    if "/" in rel:
                        index_tops.add(rel.split("/", 1)[0])
                    else:
                        index_root_files.add(rel)
                    if rel in index_hashes:
                        continue
                    hashes = {k: getattr(item, k, "")
                              for k in ("sha1", "sha256", "sha512")}
                    hashes = {k: v for k, v in hashes.items() if v}
                    if hashes:
                        index_hashes[rel] = hashes
            except Exception:                               # noqa: BLE001
                index_tops = set()
                index_root_files = set()
            self._index_tops = set(index_tops)
            self._index_root_files = set(index_root_files)
            expected: dict[str, str] = {}
            for rel, spec in {**manifest, **index_hashes}.items():
                if not isinstance(spec, dict):
                    continue
                algo = str(spec.get("algo") or "")
                value = str(spec.get("value") or "")
                if not algo or not value:
                    for candidate in ("sha256", "sha512", "sha1"):
                        candidate_value = str(spec.get(candidate) or "")
                        if candidate_value:
                            algo, value = candidate, candidate_value
                            break
                if algo and value:
                    expected[str(rel).replace("\\", "/")] = f"{algo}:{value}"
            self._expected_hashes = expected

            def _prog(done: int, total: int, phase: str = "") -> None:
                total = max(1, total)
                self.bus.progress("scan", f"比对 {done}/{total}", done / total)

            self.bus.progress("scan", "正在解压更新包…", 0.05)
            digests: dict = {}
            count, bad = _extract_all_members(zpath, self._temp, manifest,
                                              prefix, content_digest=digests)

            try:
                content_root, _fb = locate_content_root(self._temp)
            except Exception:                               # noqa: BLE001
                pass
            self.compare_root = content_root
            if bad:
                raise FlowError(
                    f"更新包内容校验失败：{len(bad)} 个文件与清单不一致")
            # 签名（v2）在这同一次解压里验完：摘要就是刚才写文件时顺手算的，
            # 不再为了验签把整包内容读第二遍。
            # 每次都验，不能只在 signature == "pending" 时验：验失败后状态会被
            # 改成失败原因，再点一次"比对"就会跳过校验直接放行（重扫绕过验签）。
            if self._sig_ctx is not None or \
                    self.update_info.get("signature") == "pending":
                ok, why = eapack_mod.verify_entries(self._sig_ctx or {}, digests)
                with self._lock:
                    self.update_info["signature"] = "ok" if ok else why
                if ok:
                    self.bus.log("更新包完整性校验通过", "SUCCESS")
                else:
                    raise FlowError(f"更新包完整性校验未通过：{why}")

            whitelist = db.get_whitelist()
            if index_tops:
                # index 文件所在的目录必须逐文件比，否则会退化成"整目录级"，
                # 那些要下载的文件就沉进目录级变更里了
                whitelist = sorted(set(whitelist) | index_tops)
            threads = int(db.get_compare_options().get("hash_threads", 16) or 16)
            # 非白名单目录默认「替换重名」会保留玩家本地额外文件；只有
            # 明确选择「完全匹配」的目录才应把这些额外文件算作待删除。
            full_tops: set[str] = set()
            try:
                recommended = eapack_mod.read_recommended_strategies(zpath) or {}
            except Exception:                               # noqa: BLE001
                recommended = {}
            # 未签名包不能拿 ea_hashes 当可信事实；已签名包才允许走
            # “只读本地子集”的快速路径，签名失败/缺失均退回实际文件比较。
            trusted_hashes = self.update_info.get("signature") == "ok"
            pack_files: set[str] = set()
            try:
                for p in content_root.rglob("*"):
                    if p.is_file():
                        pack_files.add(p.relative_to(content_root).as_posix())
            except OSError:
                pack_files = set()
            partial_tops = recorded.get("partial_tops") or []
            for top in folders:
                value = (self.strategies.get(top)
                         or recommended.get(top)
                         or default_strategy_for_dir(top).value)
                if str(value) == Strategy.FULL_MATCH.value:
                    full_tops.add(str(top))
            self.bus.progress("scan", "正在比对…", 0.55)
            diff = None
            # 只有 index 声明、包里没有任何同名文件的更新包（模组全部走直链）
            # 也必须走清单比对，否则那些文件既不可见也不会被下载。
            if manifest or index_hashes:
                try:
                    diff = diff_from_manifest(
                        root, manifest, index_hashes=index_hashes,
                        folder_hashes=folders, saves_worlds=saves_worlds,
                        whitelist=whitelist, compare_root=content_root,
                        pack_tops=set(zip_tops),
                        pack_files=pack_files,
                        partial_tops=partial_tops,
                        folder_full_tops=full_tops,
                        folder_hash_trusted=trusted_hashes,
                        threads=max(1, min(64, threads)), progress=_prog)
                except Exception as exc:                     # noqa: BLE001
                    self.bus.log(f"清单比对失败，改用逐文件比对：{exc}", "WARNING")
                    diff = None
            if diff is None:
                diff = diff_packs_parallel(
                    root, content_root, whitelist=whitelist,
                    folder_hashes=folders, saves_worlds=saves_worlds,
                    folder_full_tops=full_tops,
                    folder_hash_trusted=trusted_hashes,
                    threads=max(1, min(64, threads)), progress=_prog)
                # 兜底比对只看磁盘上解压出来的内容，index 声明的文件它不知道；
                # 这里把"包内没有、只在 index 里"的文件补进去（不判删除）。
                _merge_index_changes(diff, root, content_root, index_hashes)
            self.diff = diff
            if self.pack_root is not None:
                self._snapshot = pack_lock.snapshot(self.pack_root)
            self._build_tables(content_root)
            if not self._resume_pending:
                # 只有差异和策略表都建立成功，才算新计划已就绪；建表失败时
                # 旧恢复点必须保留（真实磁盘/目录错误也可能在这里抛出）。
                self._clear_resume()
            self.bus.progress("scan", "比对完成", 1.0)
            self.phase = PHASE_IDLE
            self.bus.log(
                f"比对完成：+{len(diff.added)} ~{len(diff.modified)} "
                f"-{len(diff.deleted)}", "INFO")
            self.controller.push_state()
        except Exception as exc:                            # noqa: BLE001
            self.phase = PHASE_IDLE
            self.error = str(exc)
            self.diff = None
            self.compare_root = None
            self.bus.log(f"比对失败：{exc}", "ERROR")
            self.controller.push_state()
        finally:
            self._release_lock()

    def _build_tables(self, content_root: Path) -> None:
        root = self.pack_root
        assert root is not None
        diff = self.diff
        assert diff is not None

        files: set[str] = set()
        for entry in content_root.iterdir() if content_root.is_dir() else []:
            if (entry.is_file() and not is_reserved_root_name(entry.name)
                    and not is_instance_version_file(root, entry.name)):
                files.add(entry.name)
        folders: list[str] = []
        if content_root.is_dir():
            folders = sorted(e.name for e in content_root.iterdir()
                             if e.is_dir())
        # index 声明、包内没有的目录/根文件也要出现在表里，
        # 否则"只在 index 里"的 mods 既看不见也不会被下载。
        files |= set(getattr(self, "_index_root_files", ()))
        folders = sorted(set(folders) | set(getattr(self, "_index_tops", ())))
        self.root_files = sorted(files)
        self.tops = folders

        rec: dict = {}
        if self.update_zip is not None:
            try:
                rec = eapack_mod.read_recommended_strategies(self.update_zip) or {}
            except Exception:                               # noqa: BLE001
                rec = {}

        for name in folders:
            if self.strategies.get(name):
                continue
            self.strategies[name] = rec.get(name) or default_strategy_for_dir(name).value
        for name in self.root_files:
            if self.strategies.get(name):
                continue
            self.strategies[name] = (rec.get(name)
                                     or default_strategy_for_file(name).value)
        for name in folders + self.root_files:
            self.checked.setdefault(name, True)
        # 逐项策略（开发者端为某个存档/资源包单独设的）原样保留，
        # 由 apply_rules.resolve_strategy_for 按路径优先级取用。
        for key, value in rec.items():
            key = str(key)
            if "/" in key and value and not self.strategies.get(key):
                self.strategies[key] = str(value)

    # ------------------------------------------------------------------
    # 任务收集
    # ------------------------------------------------------------------
    def _is_checked(self, top: str) -> bool:
        return _rule_is_checked(self.checked, top, default=True)

    def _effective_diff(self) -> DiffResult | None:
        diff = self.diff
        if diff is None or not self._given_up:
            return diff
        omitted = self._given_up
        def keep(change) -> bool:
            key = change.rel_path.as_posix()
            return key not in omitted
        return DiffResult(
            added=[c for c in diff.added if keep(c)],
            modified=[c for c in diff.modified if keep(c)],
            deleted=[c for c in diff.deleted if keep(c)],
        )

    def _strategy(self, top: str) -> str:
        return resolve_strategy(self.strategies, top)

    def _smart_excluded(self, rel: str) -> bool:
        if self.pack_kind != PackKind.UPDATE:
            return False
        return config_exclude.is_protected(rel)

    def collect_tasks(self) -> list[DownloadTask]:
        """按 diff + 策略算出"要下载哪些文件"。已在包内的不下载。"""
        diff = self._effective_diff()
        src = self.compare_root
        if diff is None or src is None:
            self.tasks = []
            return []

        merged: dict[str, dict] = {}
        if self.update_zip is not None:
            try:
                pack, _err = parse_mrpack(self.update_zip)
                if pack is not None:
                    # parse_mrpack 给的是 MRFile 对象，下载链接/大小只在
                    # merge_files 的 dict 里；以前这里对对象调 .get()，
                    # 异常被吞掉 → merged 永远为空 → 一个文件都不会下载。
                    for item in merge_files(pack):
                        p = str(item.get("path", ""))
                        if p:
                            merged[p] = item
            except Exception as exc:                        # noqa: BLE001
                # 以前这里静默 merged={} → 一个文件都不下载也不报错。
                self.bus.log(f"读取更新包索引失败：{exc}", "ERROR")
                raise FlowError(f"读取更新包索引失败：{exc}") from exc

        cache = self.controller.cache_root()
        tasks: list[DownloadTask] = []
        for ch in list(diff.added) + list(diff.modified):
            rel = ch.rel_path
            if not rel.parts:
                continue
            if will_skip(ch, self.checked, self.strategies,
                         checked_default=True):
                continue
            rel_key = rel.as_posix()
            if rel_key in self._given_up:
                continue                                    # 用户明确选择放弃
            local = src / rel
            if local.is_file():                             # 包里自带 → 不用下载
                continue
            item = merged.get(rel.as_posix()) or {}
            urls = list(item.get("downloads") or [])
            if not urls:
                continue
            # DownloadTask 的字段是 sha1/sha256/sha512 + file_size。
            task = DownloadTask(
                rel_path=rel_key,
                urls=urls,
                sha1=str(item.get("sha1") or ""),
                sha256=str(item.get("sha256") or ""),
                sha512=str(item.get("sha512") or ""),
                file_size=int(item.get("file_size") or 0))
            if not (task.sha1 or task.sha256 or task.sha512):
                spec = self._expected_hashes.get(rel_key, "")
                algo, _, value = spec.partition(":")
                if algo == "sha1":
                    task.sha1 = value
                elif algo == "sha256":
                    task.sha256 = value
                elif algo == "sha512":
                    task.sha512 = value
            if rel_key in self._done_paths and (cache / rel).is_file():
                ok, _reason = downloader_mod._verify(cache / rel, task)
                if ok:
                    continue                                # 缓存内容复核通过
                with self._done_lock:
                    self._done_paths.discard(rel_key)
                self.bus.log(f"续传缓存校验失败，将重新下载：{rel_key}", "WARNING")
            tasks.append(task)
        self.tasks = tasks
        return tasks

    # ------------------------------------------------------------------
    # 下载 + 应用
    # ------------------------------------------------------------------
    def _prepare_apply(self, *, expected_abort_seq: int | None = None) -> int:
        if self.busy():
            raise FlowError("正在处理中")
        if self.diff is None or self.compare_root is None:
            raise FlowError("请先比对")
        self.error = None
        self.report = {}
        with self._lock:
            if (expected_abort_seq is not None
                    and expected_abort_seq != self._abort_seq):
                # 续传扫描末尾的取消：比较代际和清旧标志在同一把锁里完成，
                # 堵住“检查完之后、clear 之前恰好 abort”的 TOCTOU 窗口。
                self._abort.clear()
                self.phase = PHASE_IDLE
                self.bus.log("已取消（尚未开始下载）", "WARNING")
                self.controller.push_state()
                return 0
            # 手动点「写入更新」是明确的重新开始，清掉上一轮遗留标志。
            self._abort.clear()
        if not self._done_paths:
            with self._done_lock:
                self._done_paths = set()
        self.phase = PHASE_DOWNLOAD if self.collect_tasks() else PHASE_APPLY
        self._write_resume()
        # 先把"进入下载/应用"推给界面：主按钮靠这个变成「取消下载」。
        # 少了这次推送，玩家在下载中根本点不到取消（界面还停在"确认更新"）。
        self.controller.push_state()
        return len(self.tasks)

    def start_apply(self) -> dict:
        task_count = self._prepare_apply()
        self._thread = threading.Thread(target=self._apply_worker, daemon=True)
        self._thread.start()
        return {"started": True, "tasks": task_count}

    def _apply_worker(self) -> None:
        self._run_flow_worker("apply")

    def _apply_once_worker(self) -> None:
        root: Path | None = None
        baseline_fresh = False
        try:
            root = self.pack_root
            if not self._acquire_lock("更新"):
                return
            # 扫描之后整合包被别的程序改过 → 计划已经作废，宁可停下也不覆盖
            if root is not None and self._snapshot is not None and not baseline_fresh:
                changed = pack_lock.guard(self._snapshot, root)
                if changed:
                    choice = self._pause_for(changed, "start")
                    if choice == "abort":
                        self.phase = PHASE_IDLE
                        return
                    if choice == "rescan":
                        self._rescan_pending = True
                        self.phase = PHASE_IDLE
                        return
                    # 继续：把当前状态当成新基线
                    self._snapshot = pack_lock.snapshot(root)
            tasks = self.tasks
            cache = self.controller.cache_root()
            if tasks:
                self.bus.progress("download", f"正在下载 {len(tasks)} 个文件…", 0.0)
                engine = self.controller.engine()
                results = engine.download_files(
                    tasks, target_dir=cache,
                    threads=self.controller.threads(),
                    progress=lambda done, total, name="": self.bus.progress(
                        "download", f"下载 {done}/{total}", done / max(1, total)),
                    log=lambda level, msg: self.bus.log(msg, level.upper()),
                    byte_progress=lambda rel, got, total: self.bus.emit(
                        "bytes", {"key": rel, "done": got, "total": total}),
                    on_file_done=self._note_done,
                    should_abort=self._abort.is_set)
                self.results = results
                aborted = self._abort.is_set() or any(
                    getattr(r, "aborted", False) for r in results)
                if aborted:
                    # 用户按了停止：这不是"下载失败"，不能进待补入列表，
                    # 更不能被"放弃"永久剔除，否则下次写入会静默少装模组。
                    self.phase = PHASE_IDLE
                    self.pending = []
                    self.bus.progress("download", "", 0.0)
                    self.bus.log("已停止下载（已下载的缓存保留）", "WARNING")
                    self.controller.push_state()
                    return
                failed = [r for r in results if not getattr(r, "ok", True)]
                if failed:
                    self.pending = [
                        {"path": r.task.rel_path, "error": getattr(r, "error", "")}
                        for r in failed]
                    self.phase = PHASE_IDLE
                    self.bus.log(f"{len(failed)} 个文件下载失败", "ERROR")
                    self.controller.push_state()
                    return

            self.phase = PHASE_APPLY
            self.controller.push_state()
            self.bus.progress("apply", "正在应用更新…", 0.0)
            src_layers = [SourceLayer(cache), SourceLayer(self.compare_root, consume=False)]
            source = PlanSource(src_layers)
            plan = build_plan(self._effective_diff(), self.checked,
                              self.strategies, old_root=self.pack_root,
                              source=source)
            # Carry the package/index content hashes into the execution plan.
            # This makes copy and post-apply verification reject same-size
            # tampered bytes instead of trusting file size alone.
            for rel, spec in self._expected_hashes.items():
                plan.expect_hash.setdefault(rel, spec)
            watch = pack_watch.watch_for_plan(self.pack_root, plan)
            self._last_poll = time.monotonic()

            def _on_step(rel: str) -> None:
                watch.mark_done(rel)
                self._watch_tick(watch)

            def _on_progress(done: int, total: int) -> None:
                self.bus.progress("apply", f"应用 {done}/{total}",
                                  done / max(1, total))
                self._watch_tick(watch)

            report = execute_plan(
                plan, self.pack_root, source=source,
                log=lambda level, msg: self.bus.log(msg, level.upper()),
                progress=_on_progress, on_step=_on_step,
                should_abort=self._abort.is_set)
            if report.get("aborted"):
                # 中止是"做了一半"的状态：已写入的项保留、剩余项留在续传
                # 记录里，报告要如实说清楚写了多少（以前这里 report 是空的，
                # 界面上只剩一句"更新已中止"，玩家不知道磁盘改成了什么样）。
                applied = int(report.get("applied", 0) or 0)
                deleted = int(report.get("deleted", 0) or 0)
                self.phase = PHASE_IDLE
                execution_failed = list(report.get("failed") or [])
                self.report = {"applied": applied, "deleted": deleted,
                               "failed": len(execution_failed), "aborted": True}
                for item in execution_failed[:10]:
                    self.bus.log(f"未完成：{item.get('rel', '')}："
                                 f"{item.get('error', '')}", "ERROR")
                self._write_resume()
                self._abort.clear()
                self.bus.progress("apply", "", 0.0)
                self.bus.log(
                    f"更新已中止：已应用 {applied} 项、删除 {deleted} 项，"
                    f"剩余项已保留在续传记录里", "WARNING")
                if not self._rescan_pending:
                    self.controller.push_state()
                return
            # 执行器没有标 aborted 说明计划完整；晚到的取消不能跳过复核。
            self._abort.clear()
            deep_verify = bool(db.get_ui_options().get("apply_deep_verify", 1))
            failed = verify_after_update(plan, self.pack_root,
                                         deep=deep_verify)
            execution_failed = list(report.get("failed") or [])
            all_failed = execution_failed + failed
            self.report = {"applied": report.get("applied", 0),
                           "deleted": report.get("deleted", 0),
                           "failed": len(all_failed)}
            if all_failed:
                # A partial write is recoverable state, never a successful update.
                # Keep the checkpoint/resume record so the next run can retry.
                self.phase = PHASE_IDLE
                self.error = f"有 {len(all_failed)} 项未完成，已保留恢复记录"
                self.bus.log(self.error, "ERROR")
                for item in all_failed[:10]:
                    self.bus.log(f"未完成：{item.get('rel', '')}："
                                 f"{item.get('error', '')}", "ERROR")
                self._write_resume()
                self.controller.push_state()
                return
            if root is not None:
                checkpoint_mod.mark_applied(root)
            self.phase = PHASE_DONE
            self._done_paths.clear()
            self._clear_resume()
            self.bus.progress("apply", "更新完成", 1.0)
            self.bus.log(
                f"更新完成：新增 {self.report['applied']}，"
                f"删除 {self.report['deleted']}", "INFO")
            self.controller.refresh_pack()
            if root is not None:
                self._snapshot = pack_lock.snapshot(root)
                baseline_fresh = True
        except Exception as exc:                            # noqa: BLE001
            self.phase = PHASE_IDLE
            self.error = str(exc)
            self.bus.log(f"更新失败：{exc}", "ERROR")
        finally:
            self.paused = None
            self._release_lock()
            if root is not None and self._snapshot is not None:
                # 无论成功还是失败，都要把"我们刚写过什么"记成新基线：
                # 失败后点重试时若还拿旧的快照比对，会把 Easier 自己刚写的
                # 文件报成"整合包被外部修改"，玩家以为是别人动了他的包。
                try:
                    self._snapshot = pack_lock.snapshot(root)
                except Exception:                          # noqa: BLE001, S110
                    pass
            if not self._rescan_pending:
                self.controller.push_state()

    # ------------------------------------------------------------------
    # 续传
    # ------------------------------------------------------------------
    def _resume_file(self, pack: Path | None = None) -> Path:
        """续传记录按整合包分文件（旧版是全局 `resume.json`）。

        全局单文件时，更新 B 包会把 A 包的中断记录整片覆盖——而"继续上次
        更新"只能读这一条记录，等于悄悄弄丢玩家的恢复点。按包路径哈希分
        文件之后，两个包各记各的；旧文件仍能读（迁移用）。
        """
        cache = self.controller.cache_root()
        target = pack if pack is not None else self.pack_root
        if target is None:
            return cache / RESUME_LEGACY_NAME
        return cache / f"resume-{self._root_key(target)}.json"

    def _root_key(self, root: Path) -> str:
        try:
            raw = str(Path(root).resolve())
        except OSError:
            raw = str(root)
        return hashlib.sha1(os.path.normcase(raw).encode("utf-8")).hexdigest()[:16]

    def _resume_candidates(self) -> list[Path]:
        """可读的续传记录：当前包的优先，再看旧版全局文件。

        没有绑定整合包时（刚启动），把缓存目录里所有记录按修改时间从新到
        旧排一遍，取第一条有效的——记录里自带包路径，读出来再去绑定。
        """
        cache = self.controller.cache_root()
        out: list[Path] = []
        if self.pack_root is not None:
            out.append(self._resume_file())
        legacy = cache / RESUME_LEGACY_NAME
        if legacy.is_file():
            out.append(legacy)
        if self.pack_root is None:
            found = sorted(cache.glob("resume-*.json"),
                           key=lambda p: p.stat().st_mtime if p.is_file() else 0,
                           reverse=True)
            out = found + out
            # 顺手清掉"包已经被删/更新包没了"的记录：按包分文件之后，
            # 这些废记录会一直堆在缓存目录里（旧版只有一个文件，堆不起来）。
            self._prune_resume(found)
        return list(dict.fromkeys(out))

    def _prune_resume(self, paths: list[Path]) -> None:
        for path in paths:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                pack = str((data or {}).get("pack") or "").strip()
                if pack and not Path(pack).is_dir():
                    path.unlink(missing_ok=True)
            except Exception:                              # noqa: BLE001
                # 半截 JSON：留着也没用，"继续上次更新"还会一直挂着
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _same_root(self, left: Path | None, right: Path | None) -> bool:
        if left is None or right is None:
            return left is right
        try:
            return Path(left).resolve() == Path(right).resolve()
        except OSError:
            return Path(left) == Path(right)

    def _read_resume(self) -> dict | None:
        for path in self._resume_candidates():
            data = self._read_resume_file(path)
            if data is not None:
                return data
        return None

    def _read_resume_file(self, path: Path) -> dict | None:
        try:
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            raw_pack = str(data.get("pack") or "").strip()
            raw_update = str(data.get("update") or "").strip()
            # `Path("")` 就是 "."：空字段会被当成"当前目录"，这里必须挡掉
            if not raw_pack or not raw_update:
                return None
            pack = Path(raw_pack)
            update = Path(raw_update)
            if not update.is_file() or not pack.is_dir():
                return None
            if self.pack_root is not None and not self._same_root(self.pack_root, pack):
                return None
            try:
                total = int(data.get("total", 0) or 0)
            except (TypeError, ValueError):
                return None
            if total < 0:
                return None
            for key in ("completed", "given_up"):
                value = data.get(key, [])
                if (not isinstance(value, list)
                        or not all(isinstance(item, str) for item in value)):
                    return None
            if not isinstance(data.get("strategies", {}), dict):
                return None
            if not isinstance(data.get("checked", {}), dict):
                return None
            data["total"] = total
            return data
        except Exception:                                  # noqa: BLE001
            return None

    def resume_info(self) -> dict | None:
        data = self._read_resume()
        if data is None:
            return None
        return {"update": Path(data["update"]).name,
                "completed": len(data.get("completed") or []),
                "total": int(data.get("total", 0) or 0)}

    def _write_resume(self) -> None:
        try:
            # `_done_paths` 由多个下载线程 `add()`：排序必须发生在锁内，
            # 否则 `sorted()` 撞上并发的 set 改动会抛 "Set changed size
            # during iteration"，整次记录写失败（异常被吞，只剩一条 WARNING），
            # 盘上的"已完成"清单就永远停在旧值上。
            with self._done_lock:
                completed = sorted(self._done_paths)
            payload = {
                "update": str(self.update_zip or ""),
                "pack": str(self.pack_root or ""),
                "strategies": dict(self.strategies),
                "checked": dict(self.checked),
                "completed": completed,
                "given_up": sorted(self._given_up),
                "total": len(self.tasks),
            }
            # 多线程会并发写（每个下载完成都记一次）：先写 .tmp 再原子替换，
            # 否则读到半截 JSON，UI 的"还差几个文件"会瞬间归零。
            path = self._resume_file()
            tmp = path.with_suffix(path.suffix + ".tmp")
            text = json.dumps(payload, ensure_ascii=False)
            with self._resume_lock:
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, path)
        except Exception as exc:                           # noqa: BLE001
            self.bus.log(f"续传记录写入失败：{exc}", "WARNING")

    def _clear_resume(self, owner: Path | None = None) -> None:
        """删掉这个整合包的续传记录（别的包的不动）。"""
        target = owner if owner is not None else self.pack_root
        paths = [self._resume_file(target)]
        if target is not None:
            paths.append(self._resume_file(None))       # 旧版全局文件
        for path in dict.fromkeys(paths):
            try:
                if not path.is_file():
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                recorded = Path(str(data.get("pack") or ""))
                if target is None or self._same_root(recorded, target):
                    path.unlink(missing_ok=True)
            except Exception:                          # noqa: BLE001
                # 坏记录（半截 JSON）删不掉的话，"继续上次更新"永远挂在那儿
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def resume(self) -> dict:
        """继续上次没做完的更新：恢复策略/勾选，重新比对后自动应用。"""
        if self.busy():
            raise FlowError("正在处理中")
        data = self._read_resume()
        if data is None:
            raise FlowError("没有可继续的更新，或记录不属于当前整合包")
        resume_root = Path(str(data.get("pack") or ""))
        # 一律走控制器绑定：只改 self.pack_root 的话，界面可能还显示"没有
        # 整合包"（或显示着另一个包），而磁盘上改的却是记录里这个包——
        # 玩家看不到自己在动哪个实例。（同路径时内部是幂等的。）
        self.controller.bind_pack(resume_root)
        self.import_update(data.get("update") or "", preserve_resume=True)
        self.strategies.update(data.get("strategies") or {})
        self.checked.update(data.get("checked") or {})
        with self._done_lock:
            self._done_paths = set(data.get("completed") or [])
        self._given_up = {str(p).replace("\\", "/")
                          for p in (data.get("given_up") or [])}
        self._resume_pending = True
        self.bus.log("继续上次未完成的更新", "INFO")
        self.start_scan(resume=True)
        return {"started": True}

    # ------------------------------------------------------------------
    # 策略（前端改一格就回推一份新快照）
    # ------------------------------------------------------------------
    def set_strategy(self, name: str, value: str = "",
                     checked: bool | None = None) -> dict:
        if self.busy():
            raise FlowError("正在处理中，暂时不能修改更新策略")
        if not name:
            raise FlowError("缺少条目名")
        with self._lock:
            if value:
                allowed = {s.value for s in strategy_list_for(
                    name, name in self.root_files)}
                if value not in allowed:
                    raise FlowError(f"不支持的策略：{value}")
                self.strategies[name] = value
            if checked is not None:
                self.checked[name] = bool(checked)
        self.controller.push_state()
        return self.snapshot()

    def set_all(self, value: str = "", checked: bool | None = None,
                names: list[str] | None = None) -> dict:
        targets = list(names) if names else (self.tops + self.root_files)
        for name in targets:
            try:
                self.set_strategy(name, value or "", checked)
            except FlowError:
                continue
        return self.snapshot()

    def retry(self, rel_path: str) -> dict:
        """重下单个失败文件（补入窗口用）——立刻返回，下载丢给后台线程。

        以前这里是同步下载：`Api.invoke` 全程持着全局锁，于是点一个慢文件的
        「重试」会把整个界面桥堵住（实测 `update.abort` 排队 2.6 s，时长等于
        这个文件的下载时间，没有上限），而且 `should_abort` 恒 False，连取消
        都停不下来。现在只做校验+登记，真正的下载在 worker 里跑。
        """
        rel_key = str(rel_path).replace("\\", "/")
        with self._lock:
            if self.busy():
                raise FlowError("正在处理中")
            task = next((t for t in self.tasks
                         if str(t.rel_path).replace("\\", "/") == rel_key), None)
            if task is None:
                raise FlowError("没有这个文件的下载任务")
            self._retrying.add(rel_key)
            session = self._session
        self.bus.log(f"正在重试 {rel_key}…", "INFO")
        threading.Thread(target=self._retry_worker,
                         args=(task, rel_key, session), daemon=True).start()
        return {"started": True, "pending": list(self.pending)}

    def _retry_worker(self, task, rel_key: str, session: int) -> None:
        def stale() -> bool:
            # 会话换了（清空/切包）就不能再动当前会话的 pending/状态
            return session != self._session

        try:
            cache = self.controller.cache_root()
            engine = self.controller.engine()
            results = engine.download_files(
                [task], target_dir=cache, threads=1,
                log=lambda level, msg: self.bus.log(msg, level.upper()),
                byte_progress=lambda rel, got, total: self.bus.emit(
                    "bytes", {"key": rel, "done": got, "total": total}),
                should_abort=self._abort.is_set)
            if stale():
                return
            ok = bool(results) and getattr(results[0], "ok", False)
            if ok:
                self.pending = [p for p in self.pending
                                if str(p.get("path") or "").replace("\\", "/")
                                != rel_key]
                self._note_done(task)  # 与批量下载一样记录 completed，避免中断后重下
                self.bus.log(f"已补入 {rel_key}", "SUCCESS")
            elif self._abort.is_set():
                self.bus.log(f"已停止重试 {rel_key}", "WARNING")
            else:
                self.bus.log(f"{rel_key} 仍然失败", "ERROR")
        except Exception as exc:                            # noqa: BLE001
            self.bus.log(f"重试失败：{exc}", "ERROR")
        finally:
            with self._lock:
                self._retrying.discard(rel_key)
            if not stale():
                self.controller.push_state()

    def _note_done(self, task) -> None:
        rel = getattr(task, "rel_path", "")
        if rel:
            with self._done_lock:
                self._done_paths.add(rel)
            self._write_resume()

    def give_up(self) -> dict:
        """放弃补入，并把这些路径从本次更新计划中永久排除。"""
        if not self.pending:
            return {"ok": True, "pending": []}
        missed = {str(p.get("path") or "").replace("\\", "/")
                  for p in self.pending if p.get("path")}
        self._given_up.update(missed)
        self.tasks = [t for t in self.tasks
                      if str(t.rel_path).replace("\\", "/") not in missed]
        self.pending = []
        self.bus.log(f"已放弃 {len(missed)} 个未能下载的文件："
                     + "、".join(sorted(missed)[:3]), "WARNING")
        self._write_resume()
        self.controller.push_state()
        return {"ok": True, "pending": []}

    # ------------------------------------------------------------------
    # 策略配置的导入 / 导出（给"这套策略存下来"用）
    # ------------------------------------------------------------------
    def export_config(self, raw: str) -> dict:
        path = Path(raw).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1,
                   "strategies": dict(self.strategies),
                   "checked": dict(self.checked)}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        self.bus.log(f"策略配置已导出：{path.name}", "SUCCESS")
        return {"path": str(path)}

    def import_config(self, raw: str) -> dict:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise FlowError(f"文件不存在：{path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:                           # noqa: BLE001
            raise FlowError(f"不是有效的策略配置：{exc}") from exc
        strategies = data.get("strategies") or {}
        checked = data.get("checked") or {}
        if not isinstance(strategies, dict):
            raise FlowError("配置文件里的 strategies 不合法")
        known = set(self.tops) | set(self.root_files)
        applied = 0
        with self._lock:
            for name, value in strategies.items():
                if name in known and isinstance(value, str):
                    self.strategies[name] = value
                    applied += 1
            for name, value in checked.items():
                if name in known:
                    self.checked[name] = bool(value)
        self.bus.log(f"已导入策略配置（{applied} 项）", "SUCCESS")
        self.controller.push_state()
        return self.snapshot()

    # ------------------------------------------------------------------
    # 外部改动 → 暂停
    # ------------------------------------------------------------------
    def _pause_for(self, changed: list[str], stage: str) -> str:
        """停下等玩家选：返回 continue / rescan / abort。"""
        self._pause_done.clear()
        self._pause_choice = "continue"
        self.paused = {"stage": stage, "count": len(changed),
                       "files": list(changed)[:20]}
        self.bus.log("检测到整合包被外部修改（" +
                     pack_watch.describe(changed) + "），更新已暂停", "WARNING")
        self.controller.push_state()
        # 暂停期间定期重发：CI 上见过"后端已暂停、页面没收到这一条推送"，
        # 玩家看到的就是一直卡在更新中（谁都点不了）。每 2 s 补发一次，
        # 代价是暂停时每 2 s 一次快照，可以忽略。
        _last_push = time.monotonic()
        while not self._pause_done.wait(0.2):
            if self._abort.is_set():
                self.paused = None
                self.controller.push_state()
                return "abort"
            if time.monotonic() - _last_push >= 2.0:
                _last_push = time.monotonic()
                self.controller.push_state()
        choice = self._pause_choice or "continue"
        self.paused = None
        self.controller.push_state()
        return choice

    def _watch_tick(self, watch) -> None:
        """节流后的轮询：只盯计划里还没动手的目标。"""
        now = time.monotonic()
        if now - self._last_poll < 0.8:
            return
        self._last_poll = now
        if not watch:
            return
        changed = watch.poll()
        if not changed:
            return
        choice = self._pause_for(changed, "apply")
        if choice == "continue":
            watch.rebase(changed)
            return
        # 重新扫描 / 中止：让 execute_plan 在下一个安全点停下
        if choice == "rescan":
            self._rescan_pending = True
        self._abort.set()

    def resume_pause(self) -> dict:
        """玩家点「继续更新」：接受当前状态，接着往下做。"""
        if not self.paused:
            return {"ok": False}
        self._pause_choice = "continue"
        self._pause_done.set()
        self.bus.log("已选择继续更新（外部改动保留会被更新覆盖）", "INFO")
        return {"ok": True}

    def rescan_pause(self) -> dict:
        """玩家点「重新扫描」：放弃当前计划，重新比对。"""
        if not self.paused:
            return {"ok": False}
        self._pause_choice = "rescan"
        self._pause_done.set()
        self.bus.log("已选择重新扫描", "WARNING")
        return {"ok": True}

    def abort(self) -> dict:
        with self._lock:
            self._abort_seq += 1
            scanning = self.phase == PHASE_SCAN
        self._abort.set()
        # 比对（解压 + 逐文件哈希）没有细粒度中断点，说清楚比假装立刻停好：
        # 以前统一提示"已请求中止"，玩家看到进度条还在跑会以为按钮没生效。
        self.bus.log("已请求中止（比对会在本轮结束后停下）" if scanning
                     else "已请求中止", "WARNING")
        return {"ok": True}

    # ------------------------------------------------------------------
    def _discard_temp(self) -> None:
        if self._temp is not None:
            shutil.rmtree(self._temp, ignore_errors=True)
            self._temp = None


# ----------------------------------------------------------------------
def counts_of(diff: DiffResult | None) -> dict:
    if diff is None:
        return {"added": 0, "modified": 0, "deleted": 0}
    return {"added": len(diff.added), "modified": len(diff.modified),
            "deleted": len(diff.deleted)}


def change_counts(diff: DiffResult | None) -> dict:
    """每个顶层项有多少处差异（折叠「无需更新」用）。"""
    out: dict[str, int] = {}
    if diff is None:
        return out
    for ch in list(diff.added) + list(diff.modified) + list(diff.deleted):
        parts = getattr(ch, "rel_path", None)
        if not parts or not parts.parts:
            continue
        top = parts.parts[0]
        out[top] = out.get(top, 0) + 1
    return out


def group_changes(diff: DiffResult | None, strategies: dict,
                  checked: dict | None = None) -> list[dict]:
    """按顶层目录分组的变更列表（右栏树）。

    `skipped` 必须真的按当前策略算出来：否则玩家把某个目录改成「跳过重名」
    之后，右栏看上去毫无变化（界面说会更新，实际不更新）。
    判定统一走 apply_rules.will_skip —— 与实际执行是同一份规则。
    """
    if diff is None:
        return []
    buckets: dict[str, dict] = {}
    smart_by_top: dict[str, bool] = {}
    # 归一化只做一次：逐条变更再各归一化一遍，5000 项就是 5000 次无用遍历
    strategies_n = normalize_strategies(strategies)
    checked_n = normalize_keys(checked) if checked is not None else None

    def bucket(top: str) -> dict:
        if top not in buckets:
            buckets[top] = {"top": top, "items": [],
                            "counts": {"added": 0, "modified": 0, "deleted": 0},
                            "skipped": 0, "smartExcluded": 0}
        return buckets[top]

    for kind, items in (("added", diff.added), ("modified", diff.modified),
                        ("deleted", diff.deleted)):
        for ch in items:
            rel = getattr(ch, "rel_path", None)
            if not rel or not rel.parts:
                continue
            top = rel.parts[0]
            b = bucket(top)
            smart = smart_by_top.get(top)
            if smart is None:
                # 「智能剔除」是顶层策略，逐项重算一次 .get + 枚举比较纯浪费
                smart = smart_by_top[top] = (
                    strategies_n.get(top) == Strategy.SMART_EXCLUDE)
            skip = (will_skip_n(ch, checked_n, strategies_n, True)
                    if checked_n is not None else False)
            # 逐项标记保留（界面/测试都按"这个文件属于智能剔除"来读），
            # 组级 smartExcluded > 0 时右栏直接显示“智能剔除”标签。
            b["items"].append({"path": rel.as_posix(), "kind": kind,
                               "smartExcluded": smart, "skipped": skip})
            b["counts"][kind] += 1
            if smart:
                b["smartExcluded"] += 1
            if skip:
                b["skipped"] += 1
    for b in buckets.values():
        b["items"].sort(key=lambda i: i["path"])
    return [buckets[k] for k in sorted(buckets)]


def _dir_strategies() -> list[Strategy]:
    from ..config import STRATEGY_LIST
    return list(STRATEGY_LIST)


def _file_strategies() -> list[Strategy]:
    from ..config import FILE_STRATEGY_LIST
    return list(FILE_STRATEGY_LIST)
