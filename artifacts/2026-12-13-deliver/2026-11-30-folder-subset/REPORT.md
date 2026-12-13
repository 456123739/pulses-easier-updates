# Pulses Easier v0.13.4 — 目录比对快速路径

## 改动

针对「替换重名」「跳过重名」的非白名单目录：包内已经记录了目录哈希时，不再先计算整个本地目录的哈希，也不再逐个读取更新包文件和本地额外文件。

快速路径：

1. 从更新包展开目录读取包内文件相对路径（只读文件树，不读文件内容）；
2. 按这些路径直接读取玩家目录中的对应文件，计算每个文件的 SHA-1；
3. 按 `folder_hash(content=True)` 完全相同的算法（相对路径 + 大小 + SHA-1，按路径排序）生成一次子集 SHA-256；
4. 与更新包 `ea_hashes.folders` 中记录的目录哈希比较。

结果：

- 相同：目录不产生变更，不再做逐文件比较；
- 不同：目录标记为 MODIFIED，后续仍按选中策略执行替换/跳过；
- 本地额外文件不进入子集摘要，因此不会被误判；
- 包内文件缺失、大小变化或内容变化都会判为不同；
- 「完全匹配」不启用这个快速路径，仍用包含本地额外文件的完整目录比较，保留删除额外文件的语义；
- 更新包没有目录哈希或没有展开文件树时，退回原有比对路径。

实现文件：`app/core/differ.py`；新增 `_folder_subset_matches()`，在 `diff_packs_parallel()` 和 `diff_from_manifest()` 的 recorded folder hash 分支调用。

## 基准

合成目录：1200 个包内文件、600 个玩家本地额外文件，文件内容约 4 KB：

```
fast same:               True
legacy direct hash:      False (本地额外文件导致整目录不同)
legacy content diff:     (False, True)
fast:                    0.0883 s
legacy hash:             0.1125 s
legacy content diff:     0.1214 s
legacy total:            0.2339 s
speedup:                 2.65x
```

基准脚本没有写入产品；完整输出在 `reports/benchmark.txt`。

## 回归

针对快速路径新增：

- 只读取本地包内文件，不读取更新包文件，不遍历本地额外文件；
- 包内文件一致且本地有额外文件 → 无变更；
- 包内文件内容变化 → MODIFIED；
- 包内文件缺失 → MODIFIED；
- 「完全匹配」仍识别额外文件（原测试保留）。

全量 Python：

```
780 passed, 1 skipped, 2 subtests passed
```

静态检查：`pyflakes` 与 `git diff --check` 通过。

## 代码与构建

- 分支：`perf/folder-subset-hash-2026-11-30`
- 本地提交：`62d8a2fa0443507579e5bd6cb55603cf9d326aa9`
- 远端提交：`ffc2b6a0b4a4f6c64499e72b1a07fb2be7e6db22`（同一代码树 `0f5effc400dce206d635c62b211e9d6b77fa3f30`）
- 版本：0.13.4
- Windows CI：运行 `46354853668` **success**（构建、单元测试、两组端到端、WebView2 源码壳、GUI 冒烟、PyInstaller、原生窗口验收全部通过）。

## Windows 结果

- 原生窗口报告：`reports/native/report.json`，**ok=true，24/24 检查通过**
- 正常动画：观察到 28 次尺寸变化、约 499ms 中间过程、裁剪区域滞后 **0px**
- 测试还覆盖关闭动画模式；原生窗口按钮/缩放/最小化等检查通过
- Windows 包：`build/pulses-easier-0.13.4-beta-win64.zip`，31,946,870 B
- SHA-256：`0f9640de4c80a9850489d064697487fbb1634efbacfe8db1cc1a16dd513e0d83`
- 包结构已验证：Windows PE 主程序、React 产物、v0.13.4 CHANGELOG 均在包内。

本次只修改后端目录比对，前端和既有 UI 修复未回退。
