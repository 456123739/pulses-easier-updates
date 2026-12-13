"""
instance_export.py — 从本地整合包直接生成 .eapack（一键制作更新包）
------------------------------------------------
对应 PCL2「导出整合包」的数据流（docs/PCL-整合包导出-技术规范.md §1-§5）：

    判定导出范围 → 遍历分类 → 查 CF/MR 拿直链 → 写 index → 其余进 overrides

与 PCL 的区别：不把整个实例拷进临时目录再打包，而是**原地读文件写 ZIP**，
命中网络资源的只写 index（玩家端自己下），因此导出体积≈overrides 大小。

产物仍是标准 .eapack（index + overrides + ea_*.json + changelog.md），
所以玩家端更新流程零改动。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..config import NEVER_PACK_FILES
from . import fingerprint as fpmod
from . import instance_scan, lookup
from .eapack import (CHANGELOG_FILE, EAPACK_FORMAT_VERSION, HASHES_FILE,
                     SETTINGS_FILE)
from .packwriter import PackWriter
from .hashing import build_hash_manifest_cached
from .index_build import dependencies as build_deps
from .index_build import build_index, dumps
from .mrpack import INDEX_FILENAME, OVERRIDES_DIR

# 查不到网络资源时，超过这个体积的文件也进 overrides（PCL 的 min_size 语义由调用方控制）
DEFAULT_MIN_SIZE_KB = 0


class _Cancelled(RuntimeError):
    """内部信号：导出中途被取消。"""


class _BadName(RuntimeError):
    """内部信号：文件名无法写进 zip（非 UTF-8）。"""


STALE_SECONDS = 3600          # 超过 1 小时的 .part/.stage 视为上次崩溃留下的


def _sweep_stale(out_path: Path) -> None:
    """清掉上次被强杀留下的临时目录/文件（新文件名带随机串，不会自己复用）。"""
    parent = out_path.parent
    if not parent.is_dir():
        return
    now = time.time()
    for pattern in (f"{out_path.name}.stage-*", f"{out_path.name}.part-*"):
        for path in parent.glob(pattern):
            try:
                if now - path.stat().st_mtime < STALE_SECONDS:
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
            except OSError:
                pass
USER_AGENT = "pulses-easier/{version} (modpack updater)"


def _log_default(level: str, message: str) -> None:
    pass


def _prog_default(step: int, total: int, message: str) -> None:
    pass


def _link_or_copy(src: Path, dst: Path) -> None:
    """硬链接优先（同盘零拷贝），失败就复制。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        if dst.exists():
            dst.unlink()
        os.link(src, dst)
        return
    except OSError:
        pass
    shutil.copy2(src, dst)


def _uniq() -> str:
    """进程 + 线程 + 随机串：并发导出时各自的临时文件不会互相踩。"""
    return f"{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"


def _fp_worker(job):
    """进程池任务：只返回 (path, Fingerprints)，不碰 UI。"""
    path, cf = job
    from .fingerprint import compute
    return path, compute(path, curseforge=cf, sha512=cf)


CF_FINGERPRINT_LIMIT = 4 << 20   # 超过 4MB 的 mod 直接本地打包；CF 指纹很贵


def _fingerprints_for(items, root, cache, stopped, progress, total_steps):
    """算清单哈希；大候选文件用进程池，其他走顺序。失败返回列表。"""
    hashes = {}
    failed = []
    pending = []
    for n, item in enumerate(items, 1):
        if stopped():
            return hashes, failed
        path = root / item["path"]
        cached = cache.get(path) if hasattr(cache, "get") else None
        if cached is not None and (not item["candidate"] or cached.curseforge):
            hashes[item["path"]] = cached
            continue
        try:
            size = path.stat().st_size
        except OSError:
            failed.append(item["path"])
            continue
        cf = bool(item["candidate"]) and size <= CF_FINGERPRINT_LIMIT
        if item["candidate"] and size > CF_FINGERPRINT_LIMIT:
            # 大文件不查 CF：仍算 sha1 给 Modrinth/本地清单，避免几秒纯 Python 指纹
            try:
                hashes[item["path"]] = cache.compute(path, curseforge=False)
            except OSError:
                failed.append(item["path"])
            continue
        if cf:
            # 需要 CF 指纹（murmur2）的文件才是慢的那批：纯 Python 只有
            # 6~8 MB/s，实测 24 个 1 MB 的 mod 串行要 3.6 s。以前这里写的是
            # `size >= 4MB`——而 >4MB 的文件上面已经走了"不算 CF"的分支，
            # 于是这个进程池永远收不到活，慢的活反而全在主线程排队。
            pending.append((item["path"], cf, path))
            continue
        try:
            hashes[item["path"]] = cache.compute(path, curseforge=cf)
        except OSError:
            failed.append(item["path"])
            continue
        if n % 25 == 0 or n == len(items):
            try: progress(n, total_steps, f"计算哈希 {n}/{len(items)}")
            except Exception: pass

    cpus = os.cpu_count() or 1
    # 总进度只有 len(items) 个哈希步骤。并行回调不能写成 len(items)+i，
    # 否则 N>6 时 done > total（实测 8 个文件到 16/14），随后查询阶段又倒退。
    parallel_base = len(items) - len(pending)
    use_pool = bool(pending) and not stopped() and len(pending) >= 4 and cpus >= 2
    if use_pool:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        jobs = [(str(path), cf) for _rel, cf, path in pending]
        try:
            workers = min(12, max(2, cpus), len(jobs))
            with ProcessPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_fp_worker, job): (rel, path)
                        for job, (rel, _cf, path) in zip(jobs, pending)}
                for i, fut in enumerate(as_completed(futs), 1):
                    rel, path = futs[fut]
                    try:
                        _p, fp = fut.result()
                        hashes[rel] = fp
                        cache.put(path, fp)
                    except Exception:
                        failed.append(rel)
                    if i % 5 == 0 or i == len(futs):
                        try: progress(parallel_base + i, total_steps,
                                      f"计算哈希（并行）{i}/{len(futs)}")
                        except Exception: pass
        except Exception:
            pass          # 池子起不来（受限环境等）：下面逐个补算
    # 池子没拿到的（文件太少、单核、池子起不来、被停止）全部在这里补算，
    # 否则这些文件会静默从清单里消失 —— 缺哈希的条目等于"没有内容"。
    for i, (rel, cf_item, path) in enumerate(pending, 1):
        if stopped() or rel in hashes:
            continue
        try:
            hashes[rel] = cache.compute(path, curseforge=cf_item)
        except OSError:
            failed.append(rel)
        try: progress(parallel_base + i, total_steps,
                      f"计算哈希 {parallel_base + i}/{len(items)}")
        except Exception: pass
    if failed:
        failed = list(dict.fromkeys(failed))
    return hashes, failed


def export_from_instance(
    root: str | Path,
    out_path: str | Path,
    *,
    rules: list[str],
    strategies: dict | None = None,
    whitelist: list[str] | None = None,
    changelog_md: str = "",
    pack_name: str = "",
    pack_version: str = "1.0.0",
    summary: str = "",
    opts: dict | None = None,
    excluded_tops: list[str] | None = None,
    cf_key: str = "",
    user_agent: str = "",
    progress: Callable[[int, int, str], None] | None = None,
    log: Callable[[str, str], None] | None = None,
    cancel: threading.Event | None = None,
    cache: fpmod.FingerprintCache | None = None,
    fetch=None,
    lookup_fn: Callable | None = None,
    version: str = "",
    scan: dict | None = None,
) -> Path | None:
    """跑完整导出流程；成功返回产物路径。"""
    log = log or _log_default
    _prog = progress or _prog_default
    opts = dict(opts or {})
    try:
        from .database import get_export_options
        _base = dict(get_export_options())
        _base.update({k: v for k, v in opts.items() if v is not None})
        opts = _base
    except Exception:                                # noqa: BLE001
        pass
    from .packwriter import resolve_export_options
    wopts = resolve_export_options(opts)
    root = Path(root)
    out_path = Path(out_path)
    whitelist = list(whitelist or [])
    cache = cache or fpmod.FingerprintCache()
    version = version or getattr(__import__("app.core", fromlist=["__version__"]),
                                 "__version__", "0")
    stamp = _uniq()
    _sweep_stale(out_path)
    tmp_path = out_path.with_name(f"{out_path.name}.part-{stamp}")
    stage = out_path.with_name(f"{out_path.name}.stage-{stamp}")

    def stopped() -> bool:
        return cancel is not None and cancel.is_set()

    def drop(*paths: Path) -> None:
        for path in paths:
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                elif path.exists():
                    path.unlink()
            except OSError:
                pass

    reused = bool(scan and scan.get("items") is not None
                  and str(scan.get("root") or "") == str(root))
    if reused:
        # 复用开发者端已经扫过的清单：不再遍历磁盘；但子项/规则可能在
        # 扫描后改过，按当前 rules 再过滤一次（只会减，不会漏）。
        from .export_rules import should_keep
        scan = dict(scan)
        scan["items"] = [i for i in scan["items"]
                         if should_keep(i["path"], rules)]
        log("info", f"复用已扫描清单：{len(scan['items'])} 个文件")
    else:
        _prog(0, 1, "扫描实例")
        scan = instance_scan.scan_instance(
            root, rules,
            progress=lambda n, label: _prog(n, 0, label),
            cancel=cancel)
    if scan.get("badNames"):
        log("error", "有文件名不是 UTF-8，无法写进 zip：" +
                     "、".join(scan["badNames"][:5]))
        return None
    # 永不进包的文件（options.txt 等）不必读、也不必因为读不出来而中止
    items = [i for i in scan["items"]
             if i["path"] not in NEVER_PACK_FILES
             and i["path"].split("/", 1)[0] not in NEVER_PACK_FILES]
    if not items:
        log("error", "导出范围内没有文件，检查导出选项")
        return None
    log("info", f"扫描完成：{len(items)} 个文件，候选资源 "
                f"{scan['totals']['candidates']} 个")

    # ---- 1) 指纹：只有候选资源需要 CurseForge 指纹（省一遍大文件读盘）----
    cands = [i for i in items if i["candidate"]]
    total_steps = len(items) + 6
    hashes, failed = _fingerprints_for(items, root, cache, stopped, _prog, total_steps)
    for p in failed:
        log("error", f"读取失败：{p}")
    if failed:
        log("error", f"{len(failed)} 个文件读不出来，导出中止（避免产出缺文件的包）")
        return None
    if stopped():
        log("warn", "已取消")
        return None

    # ---- 2) 联网查询 ----
    wanted = [{"path": i["path"], "sha1": hashes[i["path"]].sha1,
               "curseforge": hashes[i["path"]].curseforge}
              for i in cands if i["path"] in hashes]
    hits: dict[str, lookup.LookupHit] = {}
    if wanted:
        _prog(len(items) + 1, total_steps, "查询下载地址")
        if lookup_fn is not None:
            hits = lookup_fn(wanted)
        else:
            ua = user_agent or USER_AGENT.format(version=version)
            kwargs = {}
            if fetch is not None:
                kwargs["fetch"] = fetch
            hits = lookup.resolve(wanted, cf_key=cf_key, user_agent=ua,
                                  cancel=cancel, **kwargs)
        log("info", f"命中网络资源 {len(hits)}/{len(wanted)}")
        if not hits:
            log("warn", "没有查到任何下载地址，所有文件都将打包进 overrides"
                        "（包会变大，但玩家端仍可正常更新）")
    else:
        log("info", "没有需要联网查询的文件")

    # ---- 3) index：以"真正写进 index 的条目"为准，其余一律本地打包 ----
    index_files = []
    for path, hit in sorted(hits.items()):
        fp_item = hashes.get(path)
        urls = [u for u in (hit.urls or []) if u]
        if fp_item is None or not urls:
            continue
        index_files.append({"path": path, "sha1": fp_item.sha1,
                            "sha512": fp_item.sha512,
                            "downloads": urls, "size": fp_item.size})
    index = build_index(
        name=pack_name or root.name,
        version_id=pack_version,
        summary=summary,
        files=index_files,
        deps=build_deps(scan.get("loader", ""), scan.get("loaderVersion", ""),
                        scan.get("minecraft", "")),
    )
    indexed = {entry["path"] for entry in index["files"]}
    if hits and not indexed:
        log("warn", "查询结果里没有可用的下载地址，全部改为本地打包")
    _prog(len(items) + 2, total_steps, "写入 index")

    # ---- 4) overrides 暂存（硬链接，不复制数据）----
    staged = 0
    try:
        stage.mkdir(parents=True, exist_ok=True)
        local_items = [i for i in items if i["path"] not in indexed]
        for n, item in enumerate(local_items, 1):
            if stopped():
                log("warn", "已取消")
                return None
            rel = item["path"]
            try:
                _link_or_copy(root / rel, stage / rel)
                staged += 1
            except OSError as exc:
                log("error", f"暂存失败：{rel}（{exc}）")
                failed.append(rel)
            if n % 50 == 0 or n == len(local_items):
                _prog(len(items) + 3, total_steps,
                      f"暂存本地文件 {n}/{len(local_items)}")

        if failed:
            log("error", f"{len(failed)} 个文件没能进包，导出中止")
            return None

        # ---- 5) 哈希清单 ----
        index_hashes = {item["path"]: {"sha1": item["sha1"],
                                       "sha512": item["sha512"]}
                        for item in index_files}
        hashes_data = None
        if opts.get("include_hashes", True) or opts.get("precompute_overrides"):
            hashes_data = build_hash_manifest_cached(
                stage, whitelist, hashes, index_hashes,
                saves_folder_hash=not wopts["use_v2"])
        _prog(len(items) + 4, total_steps, "写入哈希清单")

        # ---- 6) 打 ZIP ----
        settings = {
            "format_version": EAPACK_FORMAT_VERSION,
            "recommended_strategies": dict(strategies or {}),
            "changelog_file": CHANGELOG_FILE,
            "whitelist": whitelist,
            "export_options": dict(opts),
            "excluded_folders": sorted(set(excluded_tops or [])),
        }
        manifest = {
            "format_version": EAPACK_FORMAT_VERSION,
            "created_at": datetime.now().isoformat(timespec="seconds"),  # noqa: DTZ005
            "pack_name": index["name"],
            "pack_version": index["versionId"],
            "game": "minecraft",
            "dependencies": index["dependencies"],
            "total_files": len(indexed) + staged,
            "whitelist": whitelist,
            "has_changelog": bool(changelog_md and changelog_md.strip()),
            "source": "instance",
            # 与 zip 那条导出路径保持一致：两边写出来的清单字段必须一样，
            # 否则玩家端/校验脚本按其中一个读就会漏（历史上就是这么漏的）
            "excluded_folders": sorted(set(excluded_tops or [])),
        }

        out_path.parent.mkdir(parents=True, exist_ok=True)
        drop(tmp_path)
        _prog(len(items) + 5, total_steps, "写入更新包")
        log("info", f"写入 {out_path.name}...")
        writer = PackWriter(
            tmp_path,
            use_v2=wopts["use_v2"],
            level=wopts["level"],
            mca_transform=wopts["mca"],
            jar_transform=wopts["jar"],
            log=log)
        try:
            writer.add_bytes(INDEX_FILENAME, dumps(index), inline=True)
            wrote = False
            for p in sorted(stage.rglob("*")):
                if not p.is_file():
                    continue
                if stopped():
                    raise _Cancelled()
                rel = p.relative_to(stage).as_posix()
                try:
                    writer.add_file(f"{OVERRIDES_DIR}/{rel}", p)
                except UnicodeEncodeError as exc:
                    raise _BadName(f"文件名不是 UTF-8，无法写入 zip：{rel}") from exc
                except OSError as exc:
                    try:
                        exc.add_note(f"写入 {rel} 失败")
                    except AttributeError:      # Python < 3.11
                        pass
                    raise
                wrote = True
            if not wrote:
                writer.add_dir_marker(OVERRIDES_DIR + "/")
            if changelog_md and changelog_md.strip():
                writer.add_bytes(CHANGELOG_FILE, changelog_md.encode("utf-8"),
                                 inline=True)
            writer.add_bytes(SETTINGS_FILE,
                             json.dumps(settings, ensure_ascii=False,
                                        indent=2).encode("utf-8"),
                             inline=True)
            if hashes_data is not None:
                writer.add_bytes(HASHES_FILE,
                                 json.dumps(hashes_data, ensure_ascii=False,
                                            indent=2).encode("utf-8"),
                                 inline=True)
        except Exception:
            writer.abort()
            raise

        # 签名与 manifest 最后写（v2：内容哈希，抗同 CRC 改写）
        writer.finish(settings, manifest,
                      tamper_proof=bool(opts.get("tamper_proof")))
        if stopped():
            raise _Cancelled()
        try:
            os.replace(tmp_path, out_path)
        except OSError as exc:
            log("error", f"写入目标文件失败：{exc}")
            drop(tmp_path)
            return None
        cache.flush()
        _prog(total_steps, total_steps, "完成")
        log("info", f"导出完成：{out_path}")
        return out_path
    except _Cancelled:
        log("warn", "已取消")
        drop(tmp_path)
        return None
    except _BadName as exc:
        log("error", str(exc))
        drop(tmp_path)
        return None
    except Exception:
        drop(tmp_path)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
