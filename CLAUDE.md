# CLAUDE.md（SignSrv 项目级指引）

- **文档版本**: v1.24；更新时间：2026-11-19（小红书 worker 0.9.4 详情直接导航及有限退避已部署，两篇原失败内容读取通过；抖音 / Quora 运行版本仍为 0.9.3）
- **更新时间**: 2026-09-24（迁 Ubuntu 常驻：systemd 单元 `signsrv`，端口 **8991**——8989 在 Ubuntu 是 whisper-srv；`bash deploy-ubuntu.sh` 部署，uv 管理的 Python 3.12 建 `.venv`，`SIGN_TYPE=javascript` 不装 Playwright 浏览器；消费方 Ubuntu 本机 serve.py 用 `http://127.0.0.1:8991`，mac 的 main.py / serve.py 用 `http://zhang-legion-y9000p-irx9.local:8991`）

本文件为 Claude Code 在本仓库工作时的指引。优先级低于 `~/.claude/CLAUDE.md` 全局规则，高于默认行为。

---

## 一、项目定位

**SignSrv 是无状态签名计算服务**，对外暴露 HTTP 端点，给定平台请求参数返回加密签名（B 站 `wts/w_rid`、小红书 `x-s`、抖音 `a_bogus` 等）。

**旧签名服务职责不变**：只做签名计算。用户 2026-11-16 授权新增同仓库独立 `browser_worker/`，持有专用浏览器会话并执行网页搜索，不导入旧签名启动配置。进程、端口、profile 和部署开关均隔离，详见 [实施清单](docs/browser-worker.md)。

## 二、调用关系

CLI 与资源服务调用 SignSrv 获取签名；CookieBridge 提供登录态。Ubuntu SignSrv 为 **8991**，本地默认 **8989**；Ubuntu 的 8989 属于 whisper。生产状态通过 `ssh ubuntu "systemctl status signsrv"` 查看。

## 三、本地开发命令（生产部署见顶部实施记录）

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
| `docs/browser-lifecycle.md` | 0.9.0 按需启动、关窗恢复、后台激活、健康与部署验收 |
| `docs/browser-worker.md` | 专用浏览器执行服务、TODO、验证状态、同步与部署 |
| `docs/xhs-browser.md` | 小红书独立会话、人工基线、适配及生产启用记录 |
| `docs/browser-operation-framework.md` | 0.7.0 操作故障隔离、健康与预算口径、部署验收；抖音详情候选仍关闭 |
| `docs/quora-browser.md` | 0.9.2 Quora 独立 Chrome、搜索／正文诊断恢复、辅助挑战隔离、预算及部署验收 |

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
