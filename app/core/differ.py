"""
differ.py — 新旧版本差异比对
------------------------------------------------
数据源模型：
  index 和 overrides 是**互补**的：
    - 有下载链接的文件 → 在 index 里
    - 下不到的文件   → 在 overrides 里
  新版本某文件夹里的文件清单 = index 里该文件夹直接文件
                              ∪ overrides 里该文件夹直接文件

输出粒度：
  白名单文件夹：单层比对
    - 直接子文件：文件级 Change（is_folder_level=False）
    - 直接子文件夹：文件夹级 Change（is_folder_level=True）
  非白名单文件夹：整体文件夹级 Change
  只在新包有 → ADDED
  只在旧包有 → DELETED（仅当"更新包里有这个顶层文件夹"时输出；
                       顶层文件夹不在更新包里的，不输出）
  双侧都有且不同 → MODIFIED

根目录散文件：
  只在新包有 → ADDED
  双侧都有 → MODIFIED
  只在旧包有 → 保留（玩家本地配置，不输出 DELETED）

算法一致：
  - index 声明 sha1 → 本地也算 sha1
  - index 声明 sha256 → 本地也算 sha256
  - index 没声明 → 两侧都 sha1
"""

import hashlib
import os
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ..config import (ChangeKind, is_instance_version_file,
                      is_local_only_dir, is_local_only_name)
from ..utils.files import iter_files

DEFAULT_WHITELIST = ["mods"]


@dataclass
class Change:
    rel_path: Path
    kind: ChangeKind
    is_folder_level: bool = False  # True=文件夹级比对，False=文件级比对


@dataclass
class DiffResult:
    added: list[Change] = field(default_factory=list)
    modified: list[Change] = field(default_factory=list)
    deleted: list[Change] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.added) + len(self.modified) + len(self.deleted)


# ----------------------------------------------------------------------
# 哈希工具
# ----------------------------------------------------------------------
BLAKE2B_DIGEST_SIZE = 16      # 与 hashing.py 保持一致（128 位）


def _new_hasher(algo: str):
    """按算法名创建哈希对象；blake2b 固定 128 位以兼容导出包清单。"""
    if algo == "blake2b":
        return hashlib.blake2b(digest_size=BLAKE2B_DIGEST_SIZE)
    return hashlib.new(algo)


def _hash_file(path: Path, algo: str = "sha1") -> str:
    try:
        h = _new_hasher(algo)
    except Exception:  # noqa: BLE001
        return ""
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _folder_manifest(folder: Path | None) -> tuple[list[tuple[str, int]], int]:
    """
    遍历目录，返回 ([(相对路径, 大小)], 总字节)。

    不存在/不可读 → ([], 0)。
    """
    entries: list[tuple[str, int]] = []
    total = 0
    if folder is None:
        return entries, total
    folder = Path(folder)
    if not folder.is_dir():
        return entries, total
    try:
        for dirpath, _dirnames, filenames in os.walk(folder):
            for name in filenames:
                abs_path = Path(dirpath) / name
                try:
                    rel = abs_path.relative_to(folder).as_posix()
                    size = abs_path.stat().st_size
                except OSError:
                    continue
                entries.append((rel, size))
                total += size
    except OSError:
        return [], 0
    entries.sort()
    return entries, total


def _digest_entries(entries: list[tuple[str, int]], folder: Path | None,
                    content: bool = True) -> str:
    """由已枚举的 (相对路径, 大小) 算目录摘要，不重复遍历目录。"""
    h = hashlib.sha256()
    base = Path(folder) if folder is not None else None
    for rel, size in entries:
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(str(size).encode("ascii"))
        if content and base is not None:
            h.update(b"\x00")
            h.update(_hash_file(base / rel, "sha1").encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def folder_hash(folder: Path | None, content: bool = True) -> str:
    """
    文件夹级哈希：相对路径 + 大小（+ 内容 SHA-1）。

    content=False 时只算路径与大小（不读内容，快）。
    **刻意不包含 mtime**：更新包是现解压出来的，zip 不还原 mtime，
    一旦把 mtime 算进摘要，内容完全相同的目录也会被判定为
    「已修改」，进而触发整目录替换（历史上导致过玩家本地文件被清空）。
    """
    entries, _total = _folder_manifest(folder)
    return _digest_entries(entries, folder, content)


def folders_differ(a: Path | None, b: Path | None) -> bool:
    """
    两个目录的**内容**是否不同。

    两级判定：
      1) 先用「相对路径 + 大小」排除明显差异（廉价，不读内容）；
      2) 相同再逐个文件比内容哈希（消除"同名同大小但内容不同"
         漏判，同时不受 mtime 影响）。

    不能用目录体积作为跳过内容比较的条件：大目录里同名同大小的
    改动会因此被永久漏掉。这里宁可慢，也不把"无法确认"当成"相同"。
    """
    ea, _ta = _folder_manifest(a)
    eb, _tb = _folder_manifest(b)
    if not ea and not eb:
        return False
    if ea != eb:
        return True
    # 复用已枚举的清单：以前这里再调两次 folder_hash，等于每个目录
    # 走两遍 os.walk + 两遍 stat，纯重复 IO。
    return _digest_entries(ea, a, True) != _digest_entries(eb, b, True)


def _pick_hash(hashes: dict | None) -> tuple[str | None, str | None]:
    """从 index 哈希里挑一个：优先 sha1（更快），最后才是 blake2b"""
    if not isinstance(hashes, dict):
        return None, None
    for algo in ("sha1", "sha256", "sha512", "blake2b"):
        v = hashes.get(algo)
        if isinstance(v, str) and v:
            return algo, v
    return None, None


def _list_entries(folder: Path | None, recursive: bool = False
                  ) -> tuple[dict[str, Path], dict[str, Path]]:
    """
    列出文件夹里的文件与子目录。

    recursive=False：只列直接子项，键是名字；
    recursive=True ：递归列出所有文件，键是相对路径（a/b.jar）。
    """
    files: dict[str, Path] = {}
    dirs: dict[str, Path] = {}
    if folder is None or not folder.is_dir():
        return files, dirs
    if recursive:
        try:
            for dirpath, dirnames, filenames in os.walk(folder):
                dirnames[:] = [d for d in dirnames if not is_local_only_dir(d)]
                for name in filenames:
                    if is_local_only_name(name):
                        continue
                    p = Path(dirpath) / name
                    try:
                        rel = p.relative_to(folder).as_posix()
                    except OSError:
                        continue
                    files[rel] = p
        except OSError:
            return files, dirs
        return files, dirs
    try:
        for entry in folder.iterdir():
            if entry.is_file():
                files[entry.name] = entry
            elif entry.is_dir():
                dirs[entry.name] = entry
    except OSError:
        pass
    return files, dirs


# ----------------------------------------------------------------------
# index 哈希表预处理：按顶层文件夹切分 + 收集深层目录
# ----------------------------------------------------------------------
def _split_index_by_top(
    index_hashes: dict[str, dict],
) -> tuple[dict[str, dict[str, dict]], dict[str, set[str]],
           dict[str, dict]]:
    """
    预遍历 index_hashes 一次，产出：
      - by_top: {top_name: {rel_path: hashes}}
      - deep_dirs: {top_name: {相对 top 的目录路径集合}}
      - root_files: {文件名: hashes}   ← 根目录散文件（旧实现直接丢弃，
        导致根文件只能"按存在性"判断，内容改了也不一定能发现）
    """
    by_top: dict[str, dict[str, dict]] = {}
    deep_dirs: dict[str, set[str]] = {}
    root_files: dict[str, dict] = {}

    for rel, hashes in index_hashes.items():
        if "/" not in rel:
            if rel:
                root_files[rel] = hashes
            continue
        top, _, sub = rel.partition("/")
        if not top or not sub:
            continue
        by_top.setdefault(top, {})[rel] = hashes

        parts = sub.split("/")
        if len(parts) >= 2:
            acc = ""
            dirs = deep_dirs.setdefault(top, set())
            for seg in parts[:-1]:
                acc = seg if not acc else acc + "/" + seg
                dirs.add(acc)

    return by_top, deep_dirs, root_files


# ----------------------------------------------------------------------
# 白名单文件夹比对（单层）
# ----------------------------------------------------------------------
def _diff_whitelist_dir(
    old_dir: Path | None,
    new_dir: Path | None,
    top_name: str,
    index_by_top: dict[str, dict[str, dict]],
    index_deep_dirs: set[str],
    threads: int,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[list[Change], list[Change], list[Change]]:
    """
    对白名单文件夹做单层比对，返回 (added, modified, deleted)。
    """
    added: list[Change] = []
    modified: list[Change] = []
    deleted: list[Change] = []

    # 白名单目录一律**递归到文件级**：和清单比对的粒度保持一致，
    # 否则同一份包"有 ea_hashes / 没有 ea_hashes"会得到两种变更粒度
    #（子目录整体 vs 单文件），「跳过重名」的语义也会跟着变。
    old_files, _old_dirs = _list_entries(old_dir, recursive=True)
    new_files, _new_dirs = _list_entries(new_dir, recursive=True)

    prefix = top_name + "/"
    # 递归比较后，index 里**任意深度**的文件都要算进"新包这一侧"
    # （以前只收直接子文件，深层 index 文件会被当成"包里没有"而误删本地副本）
    index_direct: dict[str, dict] = {}
    for rel, hashes in index_by_top.get(top_name, {}).items():
        if not rel.startswith(prefix):
            continue
        index_direct[rel[len(prefix):]] = hashes

    new_file_names = set(new_files.keys()) | set(index_direct.keys())
    old_file_names = set(old_files.keys())

    to_compare: list[tuple[str, Path, str, str]] = []

    for name in sorted(new_file_names):
        full_rel = top_name + "/" + name
        local = old_files.get(name)

        target_h: str | None = None
        algo = "sha1"

        idx_entry = index_direct.get(name)
        if idx_entry is not None:
            algo_h, hash_v = _pick_hash(idx_entry)
            if hash_v:
                target_h = hash_v
                algo = algo_h or "sha1"

        if target_h is None:
            src = new_files.get(name)
            if src is not None:
                target_h = _hash_file(src, "sha1")
                algo = "sha1"

        if not target_h:
            if local is None:
                added.append(Change(Path(full_rel), ChangeKind.ADDED))
            else:
                modified.append(Change(Path(full_rel),
                                       ChangeKind.MODIFIED))
            continue

        if local is None:
            added.append(Change(Path(full_rel), ChangeKind.ADDED))
        else:
            to_compare.append((full_rel, local, target_h, algo))

    for name in sorted(old_file_names - new_file_names):
        full_rel = top_name + "/" + name
        deleted.append(Change(Path(full_rel), ChangeKind.DELETED))

    if to_compare:
        total = len(to_compare)
        counter = {"n": 0}
        lock = threading.Lock()

        def _one(item):
            full_rel, path, target_h, algo = item
            local_h = _hash_file(path, algo)
            return full_rel, local_h, target_h

        with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
            futures: list[Future] = [pool.submit(_one, it)
                                     for it in to_compare]
            for fut in futures:
                try:
                    full_rel, local_h, target_h = fut.result()
                except Exception:  # noqa: BLE001, S112
                    continue

                with lock:
                    counter["n"] += 1
                    d = counter["n"]
                if progress:
                    try:
                        progress(d, total)
                    except Exception:  # noqa: BLE001, S110
                        pass

                if not local_h or local_h != target_h:
                    # local_h 为空 = 本地文件读不出来（被占用/没权限）。
                    # 以前这里会静默判"一致"，那个文件就永远停在旧版本。
                    modified.append(
                        Change(Path(full_rel), ChangeKind.MODIFIED))

    return added, modified, deleted


# ----------------------------------------------------------------------
# 目录枚举
# ----------------------------------------------------------------------
def _top_dirs(root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    if not root.is_dir():
        return result
    try:
        for entry in root.iterdir():
            if entry.is_dir() and not is_local_only_dir(entry.name):
                result[entry.name] = entry
    except OSError:
        pass
    return result


def _root_files(root: Path, instance_root: Path | None = None) -> list[Path]:
    """根目录散文件；instance_root 用于识别 PCL 的 <实例名>.json/.jar。"""
    if not root.is_dir():
        return []
    version_root = instance_root or root
    result: list[Path] = []
    try:
        for entry in root.iterdir():
            # 本地专属文件与 PCL 版本元数据永不参与比对
            if entry.is_file() and not is_local_only_name(entry.name) \
                    and not is_instance_version_file(version_root, entry.name):
                result.append(Path(entry.name))
    except OSError:
        pass
    return result



# ----------------------------------------------------------------------
# 存档级比对：saves 仍按"文件夹"比，但一个世界一条 Change
# ----------------------------------------------------------------------
SAVES_TOP = "saves"


def _dedupe_changes(changes: list[Change]) -> list[Change]:
    """同一 (路径, 类型) 只保留一条：清单/文件系统两条路径都不许重复。"""
    seen: set[tuple[str, str]] = set()
    out: list[Change] = []
    for change in changes:
        key = (change.rel_path.as_posix(), change.kind.value)
        if key in seen:
            continue
        seen.add(key)
        out.append(change)
    return out


def _saves_worlds(root) -> dict[str, Path]:
    """saves/ 下的一级子目录 = 一个存档（世界）。"""
    if root is None:
        return {}
    base = Path(root) / SAVES_TOP
    worlds: dict[str, Path] = {}
    try:
        for entry in base.iterdir():
            if entry.is_dir():
                worlds[entry.name] = entry
    except OSError:
        pass
    return worlds


def _diff_saves(old_root, new_root, index_by_top, folder_hashes,
                saves_worlds=None) -> list[Change]:
    """
    存档级：每个 `saves/<世界>` 是一条**文件夹级**变更，不细到文件。

    - 新包有、本地没有 → ADDED
    - 两侧都有、内容不同 → MODIFIED（优先用 ea_hashes 里 `saves/<世界>` 的记录）
    - 本地有、新包没有 → **保留**（不判删除）：存档不可再生，取消导出
      某一世界只是"这次不带它"，不能连玩家的世界一起删。
    - 没有任何逐世界信息（老包只记了 `saves` 整目录）→ 返回 None，
      调用方退回原来的"整个 saves 目录"粒度，保证兼容。
    """
    old_worlds = _saves_worlds(old_root)
    new_worlds = _saves_worlds(new_root) if new_root is not None else {}
    idx = (index_by_top or {}).get(SAVES_TOP, {})
    # index_by_top 的 key 是完整路径（saves/World/region/r.mca）：
    # 先剥掉 "saves/" 再取第一段，别拿 World/region/r.mca 当世界名。
    idx_worlds = {str(rel).split(SAVES_TOP + "/", 1)[1].split("/", 1)[0]
                  for rel in idx if str(rel).startswith(SAVES_TOP + "/")}
    recorded = dict(saves_worlds or {})
    if not recorded and SAVES_TOP not in (folder_hashes or {}):
        # 只有没有整目录哈希时才把 "saves/World" 旧键当逐世界记录；
        # 两者同时存在时以整目录哈希为准，避免同一世界被两种口径各算一次。
        recorded = {k.split("/", 1)[1]: v
                    for k, v in (folder_hashes or {}).items()
                    if k.startswith(SAVES_TOP + "/") and v}
    if not recorded and not new_worlds and not idx_worlds:
        return None                                     # 老包：叫调用方走原路
    known = set(recorded) | set(new_worlds) | set(idx_worlds)
    out: list[Change] = []
    for name in sorted(set(old_worlds) | known):
        rel = Path(SAVES_TOP) / name
        if name not in old_worlds:
            out.append(Change(rel, ChangeKind.ADDED, is_folder_level=True))
            continue
        if name not in known:
            continue                       # 本地多出来的世界：保留，不删
        target = recorded.get(name)
        if target is None and name in new_worlds:
            target = folder_hash(new_worlds[name], content=True)
        old_hash = folder_hash(old_worlds[name], content=True)
        if target and old_hash and target != old_hash:
            out.append(Change(rel, ChangeKind.MODIFIED, is_folder_level=True))
    return out

# ----------------------------------------------------------------------
# 主比对
# ----------------------------------------------------------------------
def diff_packs_parallel(
    old_root: Path,
    new_root: Path,
    whitelist: list[str] | None = None,
    index_hashes: dict[str, dict] | None = None,
    threads: int = 16,
    progress: Callable[[int, int, str], None] | None = None,
    folder_hashes: dict[str, str] | None = None,
    saves_worlds: dict[str, str] | None = None,
    folder_full_tops: set[str] | None = None,
    folder_hash_trusted: bool = True,
) -> DiffResult:
    """
    folder_hashes：更新包 `ea_hashes.json` 里记录的**顶层文件夹内容哈希**
    （由开发者端用同一算法算出）。命中时只需算本地一侧的哈希即可判定，
    省掉一半读取。
    """
    old_root, new_root = Path(old_root), Path(new_root)
    wl = list(whitelist) if whitelist else list(DEFAULT_WHITELIST)
    wl_top = {p.split("/", 1)[0] for p in wl if p}
    idx = index_hashes or {}
    f_hashes = folder_hashes or {}

    index_by_top, index_deep_dirs, index_root_files = \
        _split_index_by_top(idx)

    def _p(done: int, total: int, phase: str):
        if progress:
            try:
                progress(done, total, phase)
            except Exception:  # noqa: BLE001, S110
                pass

    old_dirs = _top_dirs(old_root)
    new_dirs = _top_dirs(new_root)
    all_names = sorted(set(old_dirs) | set(new_dirs) | set(index_by_top))
    total_dirs = len(all_names)

    result = DiffResult()

    for i, name in enumerate(all_names):
        has_old = name in old_dirs
        has_new = name in new_dirs
        old_dir = old_dirs.get(name)
        new_dir = new_dirs.get(name)
        has_index = name in index_by_top

        if name == SAVES_TOP and name not in wl_top:
            per_world = _diff_saves(old_root, new_root, index_by_top, f_hashes,
                        saves_worlds=saves_worlds)
            if per_world is not None:
                result.added.extend(c for c in per_world
                                    if c.kind == ChangeKind.ADDED)
                result.modified.extend(c for c in per_world
                                       if c.kind == ChangeKind.MODIFIED)
                result.deleted.extend(c for c in per_world
                                      if c.kind == ChangeKind.DELETED)
                _p(i + 1, max(1, total_dirs), "merge")
                continue

        if not has_old and (has_new or has_index):
            if name in wl_top:
                idx_files = index_by_top.get(name, {})
                if idx_files:
                    for rel in sorted(idx_files.keys()):
                        result.added.append(
                            Change(Path(rel), ChangeKind.ADDED,
                                   is_folder_level=False))
                if new_dir:
                    try:
                        existing = set()
                        if idx_files:
                            for rel in idx_files:
                                sub = rel[len(name) + 1:]
                                existing.add(sub)
                        for rel in iter_files(new_dir):
                            rel_str = rel.as_posix()
                            if rel_str in existing:
                                continue
                            result.added.append(
                                Change(Path(name) / rel, ChangeKind.ADDED,
                                       is_folder_level=False))
                    except Exception:  # noqa: BLE001
                        if not idx_files:
                            result.added.append(
                                Change(Path(name), ChangeKind.ADDED,
                                       is_folder_level=True))
            else:
                result.added.append(Change(Path(name), ChangeKind.ADDED,
                                           is_folder_level=True))
            _p(i + 1, max(1, total_dirs), "merge")
            continue

        if has_old and not has_new and not has_index:
            _p(i + 1, max(1, total_dirs), "merge")
            continue

        if name in wl_top:
            def _sub(done: int, total: int, _i=i) -> None:
                # 把"这个目录里已比对的文件数"折算成整体进度，避免进度条
                # 在几百个 mod 的哈希阶段一动不动（看起来像卡死）
                if progress:
                    try:
                        progress(_i + (done / max(1, total)),
                                 max(1, total_dirs), "merge")
                    except Exception:  # noqa: BLE001, S110
                        pass

            added, modified, deleted = _diff_whitelist_dir(
                old_dir, new_dir, name,
                index_by_top, index_deep_dirs.get(name, set()),
                threads, progress=_sub if progress else None)
            result.added.extend(added)
            result.modified.extend(modified)
            result.deleted.extend(deleted)
        else:
            recorded = f_hashes.get(name, "")
            if recorded:
                # 非「完全匹配」时，整目录哈希会把本地额外文件算进去。
                # 直接用包内文件名做子集摘要：不读包内文件，也不遍历
                # 本地额外文件；包内没有差异就不必再逐文件比。
                fast_same: bool | None = None
                if (folder_hash_trusted
                        and folder_full_tops is not None
                        and name not in folder_full_tops
                        and old_dir is not None and new_dir is not None
                        and new_dir.is_dir()):
                    fast_same = _folder_subset_matches(
                        old_dir, new_dir, recorded)
                if fast_same is not None:
                    if not fast_same:
                        result.modified.append(
                            Change(Path(name), ChangeKind.MODIFIED,
                                   is_folder_level=True))
                else:
                    # 未签名/不可信的记录不能直接拿整目录摘要当结论；
                    # 有实际更新树时按包内文件内容复核。仅没有更新树时
                    # 才退回旧的摘要比较（无法进一步确认）。
                    if (folder_full_tops is not None
                            and old_dir is not None and new_dir is not None
                            and new_dir.is_dir()):
                        changed, extras = _folder_content_diff(old_dir, new_dir)
                        if changed or (folder_full_tops is not None
                                       and name in folder_full_tops and extras):
                            result.modified.append(
                                Change(Path(name), ChangeKind.MODIFIED,
                                       is_folder_level=True))
                    else:
                        same = bool(old_dir) and folder_hash(old_dir) == recorded
                        if not same:
                            result.modified.append(
                                Change(Path(name), ChangeKind.MODIFIED,
                                       is_folder_level=True))
            elif folders_differ(old_dir, new_dir):
                # 没有 ea_hashes 的老包也按“包内文件”判断；否则默认
                # 「替换重名」保留下来的本地脚本会让 kubejs 永久有差异。
                if (folder_full_tops is not None and old_dir is not None
                        and new_dir is not None and new_dir.is_dir()):
                    changed, extras = _folder_content_diff(old_dir, new_dir)
                    if changed or (name in folder_full_tops and extras):
                        result.modified.append(
                            Change(Path(name), ChangeKind.MODIFIED,
                                   is_folder_level=True))
                else:
                    result.modified.append(
                        Change(Path(name), ChangeKind.MODIFIED,
                               is_folder_level=True))

        _p(i + 1, max(1, total_dirs), "merge")

    result.added = _dedupe_changes(result.added)
    result.modified = _dedupe_changes(result.modified)
    result.deleted = _dedupe_changes(result.deleted)

    # 根目录散文件：旧实现把"两侧都有"一律判 MODIFIED（从不比内容），
    # 于是每次都会重写 options.txt 之类的文件。现在按内容比对：
    # index 里声明过哈希就用它，否则两侧各算一次 sha1。
    old_files = set(_root_files(old_root))
    new_files = set(_root_files(new_root, old_root))
    for rel in sorted(new_files - old_files):
        result.added.append(Change(rel, ChangeKind.ADDED,
                                   is_folder_level=False))
    for rel in sorted(old_files & new_files):
        name = rel.name
        target_h: str | None = None
        algo = "sha1"
        idx_entry = index_root_files.get(name)
        if idx_entry is not None:
            algo_h, hash_v = _pick_hash(idx_entry)
            if hash_v:
                target_h, algo = hash_v, (algo_h or "sha1")
        if not target_h:
            target_h = _hash_file(new_root / rel, "sha1")
            algo = "sha1"
        if not target_h:
            # 算不出目标哈希（读失败）：保守判"需更新"
            result.modified.append(Change(rel, ChangeKind.MODIFIED,
                                          is_folder_level=False))
            continue
        local_h = _hash_file(old_root / rel, algo)
        if not local_h or local_h != target_h:
            result.modified.append(Change(rel, ChangeKind.MODIFIED,
                                          is_folder_level=False))

    return result



# ----------------------------------------------------------------------
# 清单级比对（不需要新包已解压）
# ----------------------------------------------------------------------
def _walk_rel_files(root: Path) -> dict[str, Path]:
    """递归列出本地文件（相对路径 → 绝对路径），跳过本地专属文件。"""
    out: dict[str, Path] = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not is_local_only_dir(d)]
        for name in filenames:
            if is_local_only_name(name):
                continue
            p = Path(dirpath) / name
            try:
                rel = p.relative_to(root).as_posix()
            except OSError:
                continue
            out[rel] = p
    return out


def _rel_key(rel: str) -> str:
    """Windows 文件系统大小写不敏感；内容比对用规范化 key。"""
    text = str(rel).replace("\\", "/")
    return text.casefold() if os.name == "nt" else text


def _folder_subset_matches(old_dir: Path | None,
                           new_dir: Path | None,
                           recorded: str) -> bool | None:
    """只取包内文件，算本地一侧的目录摘要；返回是否与包记录一致。

    `替换重名`/`跳过重名` 保留本地额外文件，不能把整目录所有文件都算进去。
    包侧文件名和内容摘要已经在 `ea_hashes.folders` 里，因此只需按这些名字
    读取本地对应文件（一次 SHA-1 + 一次目录摘要），不再读更新包文件，也不
    遍历本地额外文件。算法必须与 `folder_hash(content=True)` 完全一致：
    相对路径、大小、SHA-1 依次拼接；不含 mtime。

    `None` 表示没有可用的包内文件清单，调用方应退回原来的逐文件比对。
    这不是失败：老包/未解压的包可能只有目录摘要，没有文件树。
    """
    if old_dir is None or new_dir is None or not Path(new_dir).is_dir():
        return None
    package_files = _walk_rel_files(Path(new_dir))
    if not package_files:
        # 空目录也有确定的摘要；只比较空目录，不把本地额外文件算进来。
        return hashlib.sha256().hexdigest() == recorded
    # 正常情况按包内相对路径直接访问，不遍历本地额外文件；只有
    # Windows 大小写不同/直接访问失败时才建一次本地映射兜底。
    local_files: dict[str, Path] | None = None
    digest = hashlib.sha256()
    for rel in sorted(package_files):
        local = Path(old_dir) / rel
        if not local.is_file():
            if local_files is None:
                local_files = {_rel_key(key): value
                               for key, value in _walk_rel_files(Path(old_dir)).items()}
            local = local_files.get(_rel_key(rel))
        if local is None:
            return False
        try:
            if not local.is_file():
                return False
            size = local.stat().st_size
            sha1 = _hash_file(local, "sha1")
        except OSError:
            return False
        if not sha1:
            return False
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(str(size).encode("ascii"))
        digest.update(b"\x00")
        digest.update(sha1.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest() == recorded


def _folder_content_diff(old_dir: Path | None,
                         new_dir: Path | None) -> tuple[bool, bool]:
    """比较包内文件与本地文件，分别返回 (包内文件有差异, 本地有额外文件)。

    与 folder_hash 不同：本地多出来的玩家文件不算“包内文件不一致”。
    `替换重名`/`跳过重名` 本来就会保留这些文件；只有包内文件缺失或内容
    不同才需要重新应用。`完全匹配` 是否删除额外文件由调用方决定。
    """
    old_map = {_rel_key(rel): path
               for rel, path in _walk_rel_files(Path(old_dir)).items()} \
        if old_dir is not None and Path(old_dir).is_dir() else {}
    new_map = {_rel_key(rel): path
               for rel, path in _walk_rel_files(Path(new_dir)).items()} \
        if new_dir is not None and Path(new_dir).is_dir() else {}
    if not new_map:
        return False, bool(old_map)
    changed = False
    for key, src in new_map.items():
        local = old_map.get(key)
        if local is None:
            changed = True
            break
        try:
            if src.stat().st_size != local.stat().st_size:
                changed = True
                break
            if _hash_file(src, "sha1") != _hash_file(local, "sha1"):
                changed = True
                break
        except OSError:
            changed = True
            break
    return changed, bool(set(old_map) - set(new_map))


def diff_from_manifest(
    old_root: Path,
    manifest_files: dict[str, dict],
    index_hashes: dict[str, dict] | None = None,
    folder_hashes: dict[str, str] | None = None,
    saves_worlds: dict[str, str] | None = None,
    whitelist: list[str] | None = None,
    compare_root: Path | None = None,
    pack_tops: set[str] | None = None,
    partial_tops: set[str] | None = None,
    pack_files: set[str] | None = None,
    threads: int = 16,
    progress: Callable[[int, int, str], None] | None = None,
    folder_full_tops: set[str] | None = None,
    folder_hash_trusted: bool = True,
    compare_complete: bool = True,
) -> DiffResult | None:
    """
    只用**更新包自带的哈希清单**比对，不必等解压完成。

    清单来自 `.eapack` 里的 `ea_hashes.json`（导出时算好的每个文件哈希）：
      · `manifest_files`：白名单目录下的文件 → 逐文件比哈希（不用读新包文件）
      · `folder_hashes` ：非白名单顶层目录的内容哈希 → 只算本地一侧
      · `index_hashes`  ：modrinth.index.json 声明的下载文件

    `compare_root` 是"已经解压出来的那部分"（只需根目录散文件，很快），
    用来处理根目录文件；目录部分完全走清单。

    `compare_complete` 表示 `compare_root` 是否**已完整解压**。桌面端是
    后台边解压边比对，那份树随时只写了一半；此时绝不能拿它当"包里有什么"
    的依据（会把还没落盘的文件判成删除），缺清单时宁可退回慢路径。

    返回 None 表示"清单不足以判断"（例如某个既有目录没有记录哈希），
    调用方应退回"等解压完成再逐文件比"的老路径 —— 宁可慢，不能错。
    """
    old_root = Path(old_root)
    wl = list(whitelist) if whitelist else list(DEFAULT_WHITELIST)
    wl_top = {p.split("/", 1)[0] for p in wl if p}
    idx = index_hashes or {}
    f_hashes = {str(k): str(v) for k, v in (folder_hashes or {}).items()
                if isinstance(v, str) and v}
    index_by_top, _index_deep, index_root_files = _split_index_by_top(idx)

    # 清单按顶层目录归档（白名单目录是文件级，其它目录用 folder_hashes）
    per_top: dict[str, dict[str, tuple[str, str]]] = {}
    for rel, entry in (manifest_files or {}).items():
        if not isinstance(entry, dict):
            continue
        algo = str(entry.get("algo", "") or "")
        value = str(entry.get("value", "") or "")
        if not algo or not value:
            continue
        rel_s = str(rel).replace("\\", "/").strip("/")
        if not rel_s or "/" not in rel_s:
            continue                     # 根目录文件单独处理
        top, sub = rel_s.split("/", 1)
        per_top.setdefault(top, {})[sub] = (algo, value)

    # 顶层目录 = 包里的目录（调用方给的）+ 白名单文件清单 + index 清单
    # + 非白名单目录哈希清单。f_hashes 里可能有 "saves/World" 这类两级键：
    # 顶层只取第一段，否则会把 saves/World 当成顶层重复处理。
    folder_tops = {str(k).split("/", 1)[0] for k in f_hashes}
    tops = set(per_top) | set(index_by_top) | folder_tops
    if pack_tops:
        tops |= set(pack_tops)

    # 白名单只覆盖了某个顶层的**子路径**时，那个顶层的清单不完整 ——
    # 不能据此判"删除"。直接交给调用方退回老路径（宁可慢，不能删错）。
    partial = {str(t) for t in (partial_tops or set()) if t}
    partial |= {p.split("/", 1)[0] for p in wl if "/" in p}
    if partial & (tops | set(per_top)):
        # 有实际解压树且包内文件清单覆盖这个顶层时，实际文件可以补齐
        # 清单缺失（混合 index + overrides 常见），不必退回会误删的旧路。
        # 只有"解压已完成"的树才能补清单缺口；半棵树等于没有。
        can_use_actual = bool(compare_root and pack_files and compare_complete)
        if not can_use_actual or any(
                not (Path(compare_root) / top).is_dir() for top in partial
                if top in tops):
            return None

    # 覆盖率校验：包里确实存在的白名单文件，清单必须都记了。
    # 少记一个 → 那个文件会被当成"新包没有"（误删）或"没变化"（漏更新）。
    if pack_files:
        for rel in pack_files:
            rel_s = str(rel).replace("\\", "/").strip("/")
            if not rel_s or "/" not in rel_s:
                continue
            top = rel_s.split("/", 1)[0]
            if top not in wl_top:
                continue
            if rel_s not in index_by_top.get(top, {}) and \
                    rel_s[len(top) + 1:] not in per_top.get(top, {}):
                # 完整解压树存在时，缺失的逐文件清单可由实际文件补齐；
                # 半棵树或没有树都必须退回，不能凭不完整清单判删除。
                if not (compare_complete and compare_root
                        and (Path(compare_root) / top).is_dir()):
                    return None
    for top in tops:
        if top in wl_top or top in per_top:
            # 白名单目录，或者已经有逐文件清单 → 不需要 folder 哈希
            continue
        # 非白名单目录：既没有记录哈希、包里又确实有这个目录 → 判不了
        # （saves 可以只记逐世界哈希，视作"有记录"）
        has_folder_hash = (top in f_hashes
                           or any(str(k).startswith(top + "/") for k in f_hashes)
                           or top in index_by_top
                           or (top == SAVES_TOP and bool(saves_worlds)))
        if not has_folder_hash and (top in (pack_tops or set())
                                    or (old_root / top).is_dir()):
            return None

    result = DiffResult()
    names = sorted(tops)
    total = max(1, len(names))

    def _p(done: int):
        if progress:
            try:
                progress(done, total, "merge")
            except Exception:  # noqa: BLE001, S110
                pass

    for i, top in enumerate(names):
        local_top = old_root / top
        has_local = local_top.is_dir()
        entries = per_top.get(top, {})
        idx_entries = index_by_top.get(top, {})

        if top == SAVES_TOP and top not in wl_top:
            if not compare_complete and not saves_worlds:
                # 半解压的存档树不可信，也没有逐世界记录 → 退回慢路径
                return None
            per_world = _diff_saves(old_root, compare_root, index_by_top, f_hashes,
                        saves_worlds=saves_worlds)
            if per_world is not None:
                result.added.extend(c for c in per_world
                                    if c.kind == ChangeKind.ADDED)
                result.modified.extend(c for c in per_world
                                       if c.kind == ChangeKind.MODIFIED)
                result.deleted.extend(c for c in per_world
                                      if c.kind == ChangeKind.DELETED)
                _p(i + 1)
                continue

        if top not in wl_top and top not in per_top:
            # 非白名单、也没有逐文件清单：整目录级（和文件系统比对一致）
            recorded = f_hashes.get(top, "")
            if not has_local:
                result.added.append(Change(Path(top), ChangeKind.ADDED,
                                           is_folder_level=True))
            elif recorded:
                src_top = (Path(compare_root) / top
                           if compare_root is not None else None)
                if not compare_complete:
                    # 解压还没完成：目录里的文件随时会变多，不能拿它判"包里有什么"。
                    # 只信导出端记录的内容哈希；不可信就交给慢路径。
                    if not folder_hash_trusted:
                        return None
                    if (not local_top.is_dir()
                            or folder_hash(local_top) != recorded):
                        result.modified.append(
                            Change(Path(top), ChangeKind.MODIFIED,
                                   is_folder_level=True))
                    _p(i + 1)
                    continue
                fast_same: bool | None = None
                if (folder_hash_trusted
                        and folder_full_tops is not None
                        and top not in folder_full_tops
                        and src_top is not None and src_top.is_dir()):
                    fast_same = _folder_subset_matches(
                        local_top, src_top, recorded)
                if fast_same is not None:
                    if not fast_same:
                        result.modified.append(
                            Change(Path(top), ChangeKind.MODIFIED,
                                   is_folder_level=True))
                else:
                    # 未签名/不可信记录：有实际更新树时按包内文件复核。
                    if (folder_full_tops is not None
                            and src_top is not None and src_top.is_dir()):
                        changed, extras = _folder_content_diff(local_top, src_top)
                        if changed or (folder_full_tops is not None
                                       and top in folder_full_tops and extras):
                            result.modified.append(
                                Change(Path(top), ChangeKind.MODIFIED,
                                       is_folder_level=True))
                    else:
                        same = folder_hash(local_top) == recorded
                        if not same:
                            result.modified.append(
                                Change(Path(top), ChangeKind.MODIFIED,
                                       is_folder_level=True))
            else:
                return None
            _p(i + 1)
            continue

        # 白名单目录：逐文件（递归比，粒度比"子目录整体"更细也更准）
        # 但"白名单目录里没有逐文件清单"时（导出端白名单与玩家端不一致，
        # 常见于只按 folder_hash 记录的 overrides），不能当成"包是空的"：
        # 退回该目录的 folder 级比对，且不判删除。
        folder_only = (not entries) and bool(f_hashes.get(top))
        src_top = (Path(compare_root) / top
                   if compare_root is not None else None)
        # 清单是否漏记了这个目录下真实存在的包内文件？没漏就不必读包内
        # 文件（以前哪怕清单完整也会把整棵新树再 sha1 一遍，纯浪费）。
        missing = False
        if pack_files:
            for rel in pack_files:
                rel_s = str(rel).replace("\\", "/").strip("/")
                if not rel_s.startswith(top + "/"):
                    continue
                sub = rel_s[len(top) + 1:]
                if sub and sub not in entries and rel_s not in idx_entries:
                    missing = True
                    break
        if missing and not compare_complete:
            # 半解压的树不能当"包里只有这些"：退回慢路径，避免误删。
            return None
        use_actual = bool(missing and src_top is not None and src_top.is_dir())
        if use_actual:
            # 并集：清单优先，实际树只补清单缺的那部分，绝不用它覆盖清单。
            new_map = dict(entries)
            for rel, path in _walk_rel_files(src_top).items():
                if rel in new_map:
                    continue
                digest = _hash_file(path, "sha1")
                if digest:
                    new_map[rel] = ("sha1", digest)
        else:
            new_map = dict(entries)
            if folder_only:
                recorded = f_hashes[top]
                if not has_local:
                    result.added.append(Change(Path(top), ChangeKind.ADDED,
                                               is_folder_level=True))
                elif folder_hash(local_top) != recorded:
                    result.modified.append(Change(Path(top),
                                                  ChangeKind.MODIFIED,
                                                  is_folder_level=True))
        for full, hs in idx_entries.items():
            sub = full[len(top) + 1:]
            if sub and sub not in new_map:
                algo_h, hash_v = _pick_hash(hs)
                if hash_v:
                    new_map[sub] = (algo_h or "sha1", hash_v)

        if not has_local and not new_map:
            _p(i + 1)
            continue

        local_map = _walk_rel_files(local_top)
        to_compare: list[tuple[str, Path, str, str]] = []
        for sub in sorted(new_map):
            algo, value = new_map[sub]
            local = local_map.get(sub)
            if local is None:
                result.added.append(
                    Change(Path(top) / sub, ChangeKind.ADDED))
            else:
                to_compare.append((f"{top}/{sub}", local, value, algo))

        # 只有"逐文件清单完整"的目录才判删除；只靠 folder 哈希或只是
        # index 里列了几个文件的目录，绝不动玩家的其它文件。
        if entries:
            for sub in sorted(set(local_map) - set(new_map)):
                result.deleted.append(
                    Change(Path(top) / sub, ChangeKind.DELETED))

        if to_compare:
            counter = {"n": 0}
            lock = threading.Lock()
            _total_compare = len(to_compare)

            def _one(item):
                full_rel, path, target_h, algo = item
                return full_rel, _hash_file(path, algo), target_h

            with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
                futures = [pool.submit(_one, it) for it in to_compare]
                for fut in futures:
                    try:
                        full_rel, local_h, target_h = fut.result()
                    except Exception:  # noqa: BLE001, S112
                        continue
                    with lock:
                        counter["n"] += 1
                        d = counter["n"]
                    if local_h != target_h:
                        result.modified.append(
                            Change(Path(full_rel), ChangeKind.MODIFIED))
                    if progress and d % 16 == 0:
                        try:
                            progress(i + (d / max(1, _total_compare)),
                                     max(1, total), "merge")
                        except Exception:  # noqa: BLE001, S110
                            pass
        _p(i + 1)

    # 根目录散文件：compare_root 里是"先解压出来的那部分"，体量很小
    if compare_root is not None:
        root_old = old_root
        old_files = {rel.name for rel in _root_files(root_old)}
        for rel in _root_files(Path(compare_root), root_old):
            name = rel.name
            target_h: str | None = None
            algo = "sha1"
            idx_entry = index_root_files.get(name)
            if idx_entry is not None:
                algo_h, hash_v = _pick_hash(idx_entry)
                if hash_v:
                    target_h, algo = hash_v, (algo_h or "sha1")
            if target_h is None:
                ent = (manifest_files or {}).get(name)
                if isinstance(ent, dict) and ent.get("value"):
                    target_h = str(ent["value"])
                    algo = str(ent.get("algo") or "sha1")
            if target_h is None:
                target_h = _hash_file(Path(compare_root) / rel, "sha1")
                algo = "sha1"
            if name not in old_files:
                result.added.append(Change(rel, ChangeKind.ADDED))
                continue
            local_h = _hash_file(root_old / name, algo)
            if not target_h or not local_h or local_h != target_h:
                result.modified.append(Change(rel, ChangeKind.MODIFIED))
        # 根目录散文件**不做删除判定**：与文件系统比对保持一致
        # （包没带的根文件一律保留，避免误删玩家自己的文件）

    result.added = _dedupe_changes(result.added)
    result.modified = _dedupe_changes(result.modified)
    result.deleted = _dedupe_changes(result.deleted)
    return result

def diff_packs(old_root: Path, new_root: Path,
               whitelist: list[str] | None = None,
               index_hashes: dict[str, dict] | None = None,
               progress: Callable[[int, int, str], None] | None = None,
               folder_hashes: dict[str, str] | None = None,
               folder_full_tops: set[str] | None = None
               ) -> DiffResult:
    return diff_packs_parallel(old_root, new_root,
                               whitelist=whitelist,
                               index_hashes=index_hashes,
                               threads=1, progress=progress,
                               folder_hashes=folder_hashes,
                               folder_full_tops=folder_full_tops)