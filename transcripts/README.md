# 会话原始记录

这里是长期协作会话的**逐条原始记录**，用来"逐字复核当时发生了什么"。
要读懂结论请看源码树里的 `docs/session-archive/2026-12-13-会话归档.md`。

| 文件 | 会话 | 事件数 | 原始 JSONL | 压缩后 | sha256（解压后） |
|---|---|---|---|---|---|
| `2026-12-13-session-44f30c43.jsonl.zst` | 0.9.0 → 0.13.7（含六轮黑盒审查、容器与存档优化） | 12,852 | 34.4 MB | 4.1 MB | `4f8b686322ad9a87407dd1d58d9e8d5c5319f68562fe11f0461b0c48db6c23ba` |

## 格式

一行一个 JSON 事件（`.jsonl`），`type` 字段区分类型：

| type | 含义 |
|---|---|
| `step/start` / `step/end` | 一轮模型调用的起止 |
| `assistant/message` | 模型输出（含工具调用意图） |
| `tool/call` | 发起的工具调用（参数） |
| `tool/result` | 工具返回（**体积主要来自这里**：文件内容、测试日志、命令输出） |
| `job/registered` / `job/settled` | 后台任务 |
| `agent/inbox/spliced` | 子 agent 的报告插入点 |

## 取用

```bash
git fetch origin resources
git show resources:transcripts/2026-12-13-session-44f30c43.jsonl.zst > s.jsonl.zst
zstd -d s.jsonl.zst -o s.jsonl
# 只看用户与助手说的话（略过工具输出）：
python3 -c "
import json,sys
for ln in open('s.jsonl'):
    o=json.loads(ln)
    if o.get('type') in ('assistant/message',):
        t=o.get('text') or ''
        if t.strip(): print('---'); print(t[:800])
"
```

## 脱敏

归档前做过替换（共 246 处）：

* `gh[pousr]_…` → `<GITHUB_TOKEN>`
* `x-access-token:…@` → `x-access-token:<REDACTED>`
* `Authorization: Bearer …` → `Authorization: <REDACTED>`
* URL 查询串里的 `token=` / `key=` / `api_key=` / `access_token=` → `<REDACTED>`

其它内容（本机绝对路径、测试数据、临时目录名）保持原样 —— 它们是复现问题时需要的上下文。
