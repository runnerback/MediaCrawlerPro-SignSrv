# Rebase 冲突解决日志（SignSrv）

- **版本**: v1.0
- **创建时间**: 2026-05-25
- **rebase 目标**: `upstream/main` (`d8926b9`)，共 4 个 commit 重放
- **规则**: 上游新 feature → `--ours` (upstream)；本地配置或自行开发 feature → `--theirs` (本地)

---

## 已解决冲突清单

### commit `ab20f4f` — some modifies
| 文件 | 选择 | 理由 |
|---|---|---|
| `.python-version` | **upstream (`--ours`) → 3.12** | upstream 项目级 Python 版本声明；本地 commit 同时改了 `.python-version` 为 3.9，却又把 `venvSignSrv` 全建成 python3.12，自相矛盾。选 upstream 以与 venv 保持一致 |
| `app.py` | **upstream (`--ours`)** | 两个冲突段都是 license 相关：① 文件头 license/copyright 注释；② `__main__` 中启动 print 的 license 警告。属项目合规内容，本地版本删除了这些信息，保留 upstream |

后续 commit `92f5163 app modify` 和 `78bcb9c some other file venv` 无冲突，自动重放成功。

---

## Rebase 完成

- **完成时间**: 2026-05-25
- **结果**: 4/4 commits 全部重放完成
- **当前状态**: `On branch main` — 与 `origin/main` 已分叉（本地 21 commits，远程 3 commits）

## 待核查重点

1. **`.python-version` = 3.12** — 如果你的本地开发环境一直用 3.9，可能影响 IDE 解释器选择或 CI；确认本地 venv（`venvSignSrv/`）是 3.12 后即可。
2. **`app.py` 启动 print** — 启动信息从"启动成功"换回了 license 警告横幅，UI 文案差异，无功能影响。
3. **commit 历史** — rebase 重写了所有 commit hash，如有他人协作请勿直接 force-push。

## 后续 git 操作建议

参考主项目（MediaCrawlerPro-Python）日志中 "接下来在 git 里如何操作" 的同款方案：先打备份分支 → 核查文件 → 选择强推 (`--force-with-lease`) 或推新分支发 PR。
