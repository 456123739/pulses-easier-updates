# Pulses Easier v0.13.5 — DS 任务复核与安全修复

## 复核结论

DS 近期四项任务的实现和构建已完成，但复核发现目录快速路径与更新执行存在可导致漏更新或状态错乱的边界。已修复并补回归；不是只重复运行既有测试。

## 发现与修复

### 1. 快速目录比对大小写回归

`_folder_subset_matches` 直接按包内相对路径访问本地文件。Windows 上同名文件仅大小写不同时会被判成缺失，目录重新出现“有不同”。已改为与 `_folder_content_diff` 相同的 `_rel_key` 路径归一化；正常路径仍直接访问，不遍历本地额外文件。

回归：`test_subset_hash_matches_case_insensitive_package_names`。

### 2. 无记录哈希时，大目录只比大小

`folders_differ` 原来在目录体积超过阈值时只比路径和大小，同名同大小但内容不同的文件会被漏判。已移除体积跳过，始终比较内容；这是老包/无哈希包的正确性修复。

回归：`test_large_unrecorded_directory_still_compares_content`。

### 3. 不完整清单可能误删玩家文件

清单比对现在接受实际解压树来补齐缺失的逐文件记录；Flow 传入实际包文件列表和 `partial_tops`，不会再因为清单只覆盖部分文件就判本地文件删除。混合 index + overrides 的真实回归也恢复：玩家自己的 `mods/keep.jar` 保留，index 与 overrides 文件都安装。

回归：`test_missing_package_file_in_manifest_is_recovered_from_tree`、既有 `test_mixed_pack_installs_both_and_keeps_player_mods`。

### 4. 不可信目录摘要

未签名/来源不明的更新包不再直接信任 `ea_hashes.folders` 做快速结论；有实际解压树时按包内文件内容复核，没有实际树才退回摘要比较。只有签名校验通过（`signature=ok`）的包启用子集快速路径。

回归：`test_stale_folder_record_cannot_hide_package_file_changes`。

### 5. 更新日志跨来源竞态

保存请求现在携带打开编辑器时的来源代际（路径 + `_open_seq`）。切换/清空来源后旧请求会被后端拒绝（`STALE_SOURCE`），编辑器关闭并丢弃旧草稿；不会写入新来源。前端对来源变化主动关闭编辑器。

回归：`test_changelog_from_old_source_cannot_write_new_source`。

### 6. 更新策略提交收尾窗口

`set_strategies` 从只查 `busy()` 改为 `_transition_busy()`，与清空/切换整合包一致：worker 仍存活时拒绝修改，避免界面已改勾选、实际仍按旧计划执行。

回归：`test_strategy_commit_rejected_while_worker_is_still_alive`。

## 验证

- 完整 Python：**786 passed，1 skipped，2 subtests passed**。
- 前端：TypeScript 检查与 production build 通过。
- 真实 UI/API 端到端：基础流程 + 真实 HTTP 下载 + 中止续传全部通过。
- 本地实例导出：默认子项、日志立即保存、失败重试、导出内容全部通过。
- 浏览器动画检查：14 项通过。
- Windows CI：运行 `46365905816` **成功**；原生窗口验收 **24/24**，真实 GUI 冒烟、PyInstaller 打包和产物上传均通过。

## 构建版

- 文件：`pulses-easier-0.13.5-beta-win64.zip`
- 大小：31,949,098 字节
- SHA-256：`f1cedf9072560c88792222e2385e848bdc111a9b82d6a5019ba9b26ea401f0fb`
- 来源：Windows CI 产物 `46365905816` / artifact `15352667798`，已下载并校验外层与内层 ZIP。
- 入口：包内 `Pulses Easier.exe`。

## 未一并改动的边界

- 更新搬运的权限传播：正常 ZIP 解压/下载缓存创建的文件为可写；没有复现出正常流程生成只读目标。未为本轮审计强行改变文件权限语义。
- 已签名但导出端生成的目录哈希本身陈旧的情况，签名无法证明“哈希与 staged 文件一致”；当前快速路径信任签名包，导出端一致性未在本轮追加全量回读。这是残余风险，若需要可单独做导出后哈希自校验。

## 代码

- 分支：`fix/ds-audit-2026-11-30`
- 本地提交：`9c15b9e1d7ef12ca3a261d37539f2156d5336118`
- 远端提交：`09c20abd96fc974ef7e766f6373b3084eb60e20c`（同一代码树 `f993fcb3aa1f325c6b260de9b93350e7623dec58`）
- 保留此前 v0.13.3/v0.13.4 修复，不回退。
