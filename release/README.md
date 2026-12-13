# release/ 已归档

完整包不再放在源码树里（每个 1~8 MB，共 16 个 / 40.3 MB），
统一归档在 **`resources` 分支**（快照 tag `resources-2026-11`、`resources-2026-11.1`）。

取用方法：

```bash
git fetch origin resources
git show resources:releases/pulses-easier-v0.11.2-full.zip > pulses-easier-v0.11.2-full.zip
```

`v0.11.0` 之后的三份完整包同时也在 GitHub Releases 上，可直接下载。
清单（含 sha256）见 `resources` 分支的 `manifest.json` / `INDEX.md`。
