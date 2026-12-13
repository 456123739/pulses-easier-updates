# Pulses Easier v0.13.8 — 自进化轮：多方审查与修复

## 做法

三个子 agent 只读并行审查，我负责核实、复现、修复与回归：

1. **核心管线**：differ / hashing / updater / downloader / transfer / checkpoint
2. **Web 流程状态机**：flow / dev / api / controller / events
3. **前端渲染与交互**：DeveloperView / Floating3DLayer / store / CSS

每条结论都要求 `file:line` + 触发条件 + 可复现脚本。本轮只修"能复现且有代码依据"的问题，
推测项与需要大改的性能项单列在文末，不做未经验证的改动。

## 一、会写坏数据的问题（最高优先级）

### 1. 半解压树把清单里的文件判成删除（已复现 → 已修）

桌面端"边解压边比对"：`player_view.py` 的后台解压线程还没跑完，`diff_from_manifest`
就把 `compare_root` 当成"包里有什么"。只要目录已存在，`use_actual` 分支把清单条目
整份丢掉，删除判定 `local - new_map` 把**还没落盘的文件**判成 DELETED；策略为
「完全匹配」时直接进删除计划。

- 复现（修前）：5 个文件只落地 1 个 → `deleted=['mods/m1.jar'..'m4.jar']`
- 修法：
  - `diff_from_manifest(compare_complete=...)`：半棵树不允许当依据；
  - `use_actual` 改成**清单优先的并集**，只补清单缺的文件，不覆盖清单；
  - 清单完整时**完全不读**包内文件（顺带修掉"整棵新树重新 sha1"的浪费：
    2000×32KB 场景从 1.83× 包体积降到 1.00×）；
  - 存档目录与目录级分支同样加"树未完整"守卫。
- 回归：`test_half_extracted_tree_never_reports_deletions`、
  `test_incomplete_manifest_with_half_tree_falls_back`；
  子 agent 的复现脚本现在输出 `deleted=[]`。

### 2. 空来源目录清空玩家目录（已修）

`_replace_dir`（完全匹配）在"来源目录存在但为空"时会把本地目录删空并返回成功。
现在直接跳过替换并保留本地内容（`TestReplaceDirSafety`）。

### 3. 主动停止下载 = "N 个文件失败"（已修）

`flow` 只看 `ok`，不看 `aborted`：用户点「停止下载」后文件进待补入列表，界面说
"所有下载源都失败了"；点「放弃」会把这些文件**永久剔除**，下次写入静默少装。
现在先判中止 → 干净结束、清空 pending、保留续传记录。回归：
`test_stop_during_download_is_clean_abort`。

### 4. 失败后 .part 被删（已修）

`_attempt_file` 的 `finally` 无条件 `_cleanup_parts`，与"保留 .part 让下一个源续传"
的注释直接冲突：换源、慢速车道、下次启动全部从 0 重下。
现在网络类失败 / 快速筛除 / 全部源失败都保留 `.part` + 断点信息。
回归：`TestKeptParts`（失败后文件仍在；下一次真的从 `bytes=<head>-` 续）。

### 5. 续传失败残留标志 → 普通比对直接写盘（已修）

`_resume_pending` 在续传扫描失败时不清，之后用户只点「比对变更」会在比对成功后
自动进入应用。现在只有 `resume()` 传入 `resume=True` 才保留，普通比对一律清零。
回归：`test_plain_scan_after_failed_resume_does_not_write`。

## 二、流程与资源

| 问题 | 处理 |
| --- | --- |
| 比对开始不推状态 → 界面一直显示"空闲" | `_prepare_scan` 立即 `push_state()` |
| 收尾窗口内二次点比对会覆盖 worker、假报"另一个窗口在用" | `start_scan` 走 `_transition_busy()` |
| 每次比对泄漏一个解压后的临时目录 | 建新目录前删旧的 |
| `resume.json` 多线程并发写，读到半截 JSON（实测 52% 解析失败） | 加锁 + `.tmp` + `os.replace` 原子写 |
| 更新包索引解析失败被 `except: merged={}` 吞掉 → 一个文件都不下载且不报错 | 记录错误并抛 `FlowError` |

## 三、性能

### 变更列表（玩家端首屏）

5000 项变更、全部展开时一次性铺 15127 个节点，首帧约 **1.9s**。
现在超过 800 项默认收起、单组最多渲染 300 行并给"展开其余 N 项"：

| | 修前 | 修后 |
| --- | --- | --- |
| 首帧 | ~1955 ms | **~20 ms** |
| 节点数 | 15127 | **149** |
| 展开单组 | 15127 | 1028 |
| 点"展开其余" | — | 454 ms（用户主动触发） |

证据：[默认收起](/home/admin/NS/deliver/2026-12-13-selfevolve/evidence/tree-collapsed.png)、
[单组截断](/home/admin/NS/deliver/2026-12-13-selfevolve/evidence/tree-capped.png)。
回归：`npm run test:tree`。

### 目录比对

`folders_differ` 每个目录走 2 次 `os.walk` + 2 次 stat（`folder_hash` 又各走一遍）。
改成复用已枚举清单：2000 文件场景 **274ms → 198ms（-28%）**，walk 次数 4 → 2。
回归：`test_folder_compare_walks_each_side_once`。

### 悬浮层

- 拖动时每帧 2 次强制同步布局（写 transform 后读 anchor/host rect）→ 改为缓存锚点矩形、
  由 `pos + offset` 计算连线；`bounds()` 不再读 `offsetWidth/offsetHeight`。
  探针统计：拖动期间 `getBoundingClientRect` 调用 **82 → 0**。
- 定位从 `useEffect` 改 `useLayoutEffect`：换行不再先按旧坐标画一帧。
- `onGeometry` 改 ref 稳定引用，父组件每次渲染不再重建 ResizeObserver 订阅。
- 去掉常驻 `will-change`。

## 四、交互与无障碍

- **React #185 白屏**：`useApp((s) => s.state?.recent ?? [])` 每次返回新数组 →
  `useSyncExternalStore` 无限重渲。state 为空/缺字段时整窗空白，连错误界面都出不来。
  改为模块级稳定空数组（Sidebar / DeveloperView）。
- **再点行名关不掉浮层**：pointerdown 先关、click 又开。行名按钮加 `data-layer-toggle`
  （原本就有这个豁免约定，但全仓没人用），并让 click 明确"开着就收"。
- **拖动后换行闪一下**：行级 `pointerleave` 的关闭定时器与下一行的打开定时器互相踩。
  现在关闭只由窗口级 `pointermove` 决定，且"指针在行列表内"算仍在菜单里；
  有下一行排队打开时不先关。
- 子项浮层点击打开后焦点进入面板，关闭回到原行；`Sheet` 抽屉打开移焦、关闭归还；
  编辑器工具栏补 `aria-pressed`。
- 清理重复的 `.pickRow`/`.actions`；长行 `contain-intrinsic-size` 改 `auto 32px`。

## 五、验证

- Python 完整回归：**794 passed, 1 skipped, 2 subtests passed**（新增 8 条回归）
- 前端 TypeScript + production build：通过
- `test:safe` / `test:submenu` / `test:tree` / `test:motion`（14 项）：全部通过
- 通用 UI 交互测试：全部通过
- 真实前端 + 真实 Api 端到端（含中止 → 续传）：全部通过
- 本地实例导出端到端：全部通过
- Windows CI：`49065411524`（结果见 summary.json）

## 六、没做 / 需要更大改动（明确留白）

1. **CurseForge murmur2 指纹**：纯 Python 约 8MB/s，16MB 文件 2.1s、RSS +182MB；
   可改 C 加速或流式实现，但要保证与 CF 指纹逐位一致，风险高于本轮收益。
2. **container jar 去壳**：真实 66MB mod jar `jar_encode` 5.2s、RSS +295MB，
   单文件 level=20 57.7s，且 `read_bytes` 两遍；需要改成流式 + 内存上限。
3. **`open_container` 每次重解析索引**：12000 条目 57.9ms，一次更新 open 6–7 次；
   可加进程内缓存（按 mtime+size）。
4. **fingerprint 缓存每 200 条全量重写**：量大时累计写放大；应改追加日志 + 压缩。
5. **`update.retry` 在 API 锁内同步下载**：会冻结整个 JS 桥且不可取消；需要改成任务化。
6. **`app.pick_pack` / `app.bootstrap` 返回值与事件无代际号**：前端两个来源直接覆盖，
   极端时序下旧 loading 快照会盖掉新 idle 状态。
7. 桌面端 diff 与解压线程仍并发抢盘/GIL（正确性已由 `compare_complete` 兜住）。
8. `player_view.py` 上一次提交把 CRLF 转成了 LF，blame 噪声较大，建议单独一次提交修回。

## 代码

- 分支：`feat/ux-safe-feedback-2026-11-30`
- 本轮提交：`a513606`（目录比对）、`8ae7459`（半解压误删）、`2340434`（变更列表）、
  `2d92cc5`（会话归档）、`371d1e1`（停止语义、续传、浮层交互、无障碍）
- 远端：已推送同一分支
