# 专用 Chrome 按需启动

- **文档版本**：v1.0；日期：2026-11-17。
- **实现版本**：worker 0.9.0；Python 指引 v2.38；ECS 指引 v3.777。
- **发布状态**：Ubuntu、Bridge 与 ECS 已部署；三平台真实冷启动搜索通过。未重启整台 Ubuntu，完整定时轮次仍待观察。

## 行为与边界

抖音、小红书、Quora 仍为独立 worker、profile、预算及队列。Ubuntu 开机只运行轻量 worker，不打开 Chrome；状态查询和健康探测也不开窗。收到实际浏览器搜索或详情任务后，才打开该平台 Chrome，验证原登录态，再执行任务；缓存命中无需开窗。正常关窗后下一任务重新打开，关闭工作标签但进程仍在时重建工作页；连续任务复用已打开窗口，不自动在每次任务后关闭。

最小化 / 后台窗口在任务开始前恢复并激活，任务期间可能切到前台。使用原生有界面 Chrome，固定 NAS；不切 headless，不更换出口或同步 CookieBridge。各平台登录 / 风控 / denied / 未确认 session 暂停原样持久化，重启或重开不会解除；已知搜索 UI 故障仍只挡搜索。旧版仅明确的“进程启动待确认”或“浏览器已关闭”生命周期原因迁为待命，未知原因不迁移。

任务开始先查暂停、预算、间隔和请求 ID，再占用平台 busy 并启动，避免并发开多个 Chrome。任务执行中关闭 / 断连会让本次失败，不在同次任务自动重发；下一条新任务才重建。调用方取消仍保护全会话，保留请求 ID，避免结果不确定的请求被重放。

冷启动需要 Ubuntu 图形桌面用户已登录；不自动登录系统或处理验证码。启动时从同一用户的 systemd 环境读取当前 DISPLAY / XAUTHORITY，避免重启后旧授权路径失效；保留各 profile 原有 D-Bus / 密钥环环境，不改变 Cookie 加密来源。启动失败有 60 秒退避，由下一任务再次尝试，不后台循环开窗。首次启动提示或失效登录需要人工处理。

`lifecycle.state` 为 idle / starting / ready / unavailable。idle 表示可接任务、登录尚未检查，不能理解为登录已验证。健康展示为“待命（任务时启动并检查登录）”；已有平台故障优先显示。抖音 HTTP 详情仍使用 CookieBridge，正常关窗不阻断 HTTP 详情或为登录探测打开 Chrome；会话级风控与统一预算继续拦截该通道。

翻译提示在退出后的专用 profile 准备阶段关闭，原设置单独备份；外部协议防护仍逐次启动自检。运行中的 Preferences 不直接改写。

## 时间预算与发布

worker 冷启动最多 30 秒，实际动作最多 38 秒；报告等待最多 60 秒。Python 到 worker 搜索 / 普通详情 75 秒，排队详情 140 秒；资源服务浏览器搜索 85 秒、浏览器详情 150 秒，旧 HTTP 平台原超时不变。ECS 监控搜索 420 秒（含爬虫排队最多 270 秒）、预读 160 秒；问答桥搜索 100 秒、读取 160 秒，问答不排队。

先发布兼容新状态 / 超时的 ECS `backend-browser`、Bridge `bridge` 与 Python `social`，再同一维护窗口发布三 worker（`browser-worker` / `browser-xhs` / `browser-quora`）。部署脚本 enable 三个 worker，开机不会调用 session/open。发布前确认无下载、报告、同步、浏览器队列或桥在途任务；保留 profile、所有用量和暂停记录。严格先干跑，禁止夹带其它未发布模块。

回退代码同样走原脚本，不能还原旧 state 清空预算。回退至 0.8.1 后需人工 open / resume，旧版不支持按需恢复；不能只回退超时或健康消费方。无需重启旧 SignSrv、CLI、CookieBridge 或整个 Ubuntu。

## 验证

离线覆盖：开机 / 健康不开窗、冷启动 / 复用、关窗重建、后台激活、并发只启动一次、预算和故障先检查、旧状态迁移、启动失败退避、任务中关闭不重放、详情等待及 CookieBridge 独立性。

实际 Chrome 使用独立临时 profile 和本机 HTTP 静态页验证启停、工作标签关闭、资料持久化；不使用生产 profile、CDP 端口或平台请求。测试源码为 `test/test_browser_lifecycle.py`、`test/test_browser_lifecycle_dom.py`；后者可用 `BROWSER_LIFECYCLE_HEADFUL_TEST=1` 验证有界面窗口最小化后的恢复。生产单词验收和多日定时稳定性分别记录，不以离线通过代替平台验收。

## 2026-11-17 生产验收

19:44–19:45 +08 按上述顺序部署 ECS、Bridge、Python 和三 worker。三个 worker 均 active / enabled、版本 0.9.0；重启后状态均 idle，8993 / 8995 / 8997 未监听，证明服务启动和生产健康查询没有打开 Chrome。没有重启整机或改动旧签名进程。原日用量和操作暂停保留：抖音部署前 82，随后 HTTP 登录探测正常记为 83；小红书 82，Quora 60。

通过 ECS 13097 → 资源服务 → worker，分别提交一次 `recent_days=7`、`limit=2` 的搜索；没有先调 session/open，没有命中缓存，也没有触发监控群推送：

| 平台 | 关键词 | 包含启动的耗时 | 结果 |
|---|---|---|---|
| 抖音 | 智能驾驶 | 8.74 秒 | 2 条，原登录有效 |
| 小红书 | 智驾发布会 | 8.54 秒 | 2 条，首屏与一周筛选成功 |
| Quora | Tesla FSD | 3.67 秒 | 2 条，原登录有效 |

复查三平台均 ready、无新增会话暂停、无在途任务，外部协议防护 verified；日用量分别 87 / 84 / 63。Bridge `/ready` 22 个工具，部署探针通过；ECS 基础依赖健康正常。**小红书详情在本次部署前已有 `open_note / TimeoutError` 的 read 暂停，升级及搜索成功均未解除它**；ECS 社媒健康继续如实报告该故障，不宣称所有操作健康。

离线通过 worker 111 项、实际 Chrome 生命周期 1 项（无头和有界面各运行一次）、Python 适配及操作健康 46 项、原社媒脚本 55 项；ECS / Bridge / 队列 / 告警和部署回归通过。生产仅验证本次冷启动搜索，关工作页、关进程及最小化恢复由真实 Chrome 隔离测试覆盖，不替代多日稳定性验收。

发布前代码及状态、发布后 idle / ready 证据保存在 Ubuntu `/home/zhang/.local/state/mediacrawler-lifecycle-deploy-20261117/`；ECS 两个源码备份及实际搜索响应在 `/root/deploy-backups/browser-lifecycle-20261117/`。目录 0700、证据 0600，登录资料与响应不入 Git；回退不覆盖 state。
