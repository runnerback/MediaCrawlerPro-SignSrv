# CLAUDE.md（SignSrv 项目级指引）

- **版本**: v1.1
- **更新时间**: 2026-09-24（迁 Ubuntu 常驻：systemd 单元 `signsrv`，端口 **8991**——8989 在 Ubuntu 是 whisper-srv；`bash deploy-ubuntu.sh` 部署，uv 管理的 Python 3.12 建 `.venv`，`SIGN_TYPE=javascript` 不装 Playwright 浏览器；消费方 Ubuntu 本机 serve.py 用 `http://127.0.0.1:8991`，mac 的 main.py / serve.py 用 `http://zhang-legion-y9000p-irx9.local:8991`）

本文件为 Claude Code 在本仓库工作时的指引。优先级低于 `~/.claude/CLAUDE.md` 全局规则，高于默认行为。

---

## 一、项目定位

**SignSrv 是无状态签名计算服务**，对外暴露 HTTP 端点，给定平台请求参数返回加密签名（B 站 `wts/w_rid`、小红书 `x-s`、抖音 `a_bogus` 等）。

**单一职责**：只做签名计算，不持有业务资源（cookies / 代理 / 数据库连接均不在此项目）。

## 二、在 MediaCrawlerPro 体系中的位置

```
┌─────────────────────────┐  签名  ┌────────────────┐
│ 各类客户端              │ ────► │ SignSrv :8989  │  ← 本项目
│ (you-get / 爬虫 / etc.) │        │ (无状态计算)   │
└─────────────────────────┘        └────────────────┘
                ▲ cookies/proxy ┌─────────────────────────┐
                └──────────────►│ MediaCrawlerPro-Python  │
                                │ 资源服务 :8990          │
                                └─────────────────────────┘
```

## 三、关键命令

```bash
# 启动（读 .env，默认 8989）
venv/bin/python app.py

# 生产模式（读 .env.production）
APP_ENV=production venv/bin/python app.py

# 健康检查
curl http://127.0.0.1:8989/signsrv/pong

# B 站签名
curl -X POST http://127.0.0.1:8989/signsrv/v1/bilibili/sign \
  -H "Content-Type: application/json" \
  -d '{"req_data":{"aid":"1","cid":"2"},"cookies":""}'
```

## 四、文档索引

| 文档 | 用途 |
|---|---|
| `README.md` | 上游核心说明（功能/API/部署） |
| `docs/xhs-sign-fix-analysis.md` | XHS 签名 406 问题排查全过程（技术深度参考） |
| `.env.example` | 环境变量模板 |

## 五、工作流偏好

- **不操作 git** — 用户自己 commit
- **不主动用 superpowers**（brainstorming / writing-plans / 等）— 小改动直接做，复杂任务先问
- **不写保底代码** — 签名失败、wbi key 拿不到等异常直接 raise / 返回错误码，不静默兜底
- 文档：版本号 + 更新时间 + UTF-8 中文 + kebab-case 命名（新增文档）

## 六、不在本项目范围

- 业务 cookies 存储 → `MediaCrawlerPro-Python` 资源服务
- 代理 IP 池 → `MediaCrawlerPro-Python` 资源服务
- 爬虫执行 → `MediaCrawlerPro-Python` CLI
- 视频下载 → `you-get`
