# 专用浏览器搜索执行服务

- **文档版本**：v1.4；更新时间：2026-11-16。
- **程序 / 协议版本**：候选 0.3.1 / `/browser/v1`；抖音适配版本：`dy-web-search-20261116.2`。Ubuntu 实验进程仍为 0.3.0，0.3.1 增加筛选工作流开始前的 4 次请求余量检查。
- **状态**：原生 Chrome 的人工搜索、网页筛选、自动首屏与服务适配验收通过；用户同意 9 个关键词分散执行，正在准备生产切换。Python 接入与 ECS 调度尚未部署，生产搜索仍为旧链路。

## 范围和调用关系

资源服务 `social/douyin.search` → 可选 `browser_search` → 回环 8992 执行服务 → 专用系统 Chrome 网页搜索 / 筛选 → 只读监听网页自行签名的响应。浏览器通过本机 8993 接入；不使用 Playwright 默认启动参数，不拦截请求、不禁用 Service Worker、不执行 `window.stop()`。Python 保留缓存、发布时间过滤、结果标准化及内容库写入。

浏览器与 SignSrv 同仓库、不同进程；旧 `/signsrv/*`、`SIGN_TYPE=javascript`、CLI、其它平台和 CookieBridge 不变。浏览器使用独立登录资料，不注入 CookieBridge cookies。服务端抖音详情、登录探测和短链仍使用原 HTTP 客户端，但配置 NAS 后不再提取快代理。

只实现抖音首屏，筛选为不限 / 一天 / 一周 / 半年。不自动滚动翻页；网页自行预取仍会发生并计入预算，返回值只取匹配关键词、筛选和 offset=0 的响应。小红书继续禁用，后续单独适配、验证后再启用。

## TODO 与验收

- [x] 核对负载：5 栏目每天 09:00；抖音 9 词，小红书预留 6 词；用户同意抖音分散约 30–40 分钟，问答不排队。
- [x] 独立进程、回环鉴权、专用 profile、互斥锁、预算和暂停状态持久化。
- [x] stream / JSON 严格解析、去重、字段裁剪；拒绝截断、未完成流、未知增量操作和验证响应。
- [x] 原生 Chrome、固定 NAS、人工登录与搜索；只读监听下筛选正常。
- [x] 自动首屏、筛选、Python 结果标准化和业务日期过滤；NAS 登录探测未调用快代理。
- [x] 离线回归：worker 32、服务适配 / NAS 12、原社媒 55、ECS 相关 79 项通过。
- [x] ECS 跨栏目 FIFO、4 分钟间隔、终止条件、断线不重发、部署队列拦截；9 词虚拟时钟演练通过。
- [ ] 部署候选 worker 0.3.1、Python 通道和 ECS 调度；开启两端开关，做一次生产入口验收。
- [ ] 观察完整每日轮次：实际请求量、耗时、剩余额度、失败分类、日期过滤与既有推送结果。
- [ ] 小红书独立适配；如业务需要再增加有预算的主动分页。

## 会话、网络与请求预算

固定 NAS `http://10.167.18.100:7899`，这是必须经过的出口。`BROWSER_NAS_PROXY_URL` 缺失或非法时拒绝启动，不回退直连。0.2.0 起浏览器已移除快代理提取和短期租约；Python 的 NAS 改动尚未部署，不能把实验成功说成生产抖音已全部取消快代理。

实测每个带筛选关键词约 4 次搜索请求：普通首屏、筛选首屏各一次，网页另预取两次。保持 **12 次 / 滚动 10 分钟、40 次 / 北京时间自然日**，失败、人工搜索和网页预取也计数；热搜、建议等辅助接口另计。候选 0.3.1 在工作流前检查筛选 4 次 / 不筛选 2 次余量，筛选动作前再检查 2 次。

这是动作前检查加被动记账，不是请求拦截器；不能撤回已发出的网页请求。意外超预算会暂停后续自动任务，人工窗口仍可正常使用。该预算是阶段保守值，不代表已证明的安全频率。

生产方案分两层：ECS `RM_DY_BROWSER_SEARCH=true` 在 HTTP 发出前按 FIFO 每 240 秒放一个词；Python `SOCIAL_DY_SEARCH_BACKEND=browser` 同时守 240 秒搜索间隔。9 词从第一词到第九词约 32 分钟，计划占 36 次请求；人工搜索、问答或额外预取会消耗余量，预算不足就停止，不能保证每天 9 词必定全部执行。其它平台正常检索，但同一栏目的汇总卡会等待该栏目的抖音结果。

ECS 等待发生在 HTTP 之前，六分钟 HTTP 超时不覆盖整轮排队；Python 原排队上限仍为 270 秒，单次搜索 45 秒。问答 `wait=false`，遇间隔或在途搜索直接跳过。ECS 仅持久化上次发出时间及在途标记，待执行函数在内存中；部署脚本遇在途队列拒绝重启，异常进程退出仍可能丢本轮剩余任务，不承诺断点续跑。

worker 单任务主体 38 秒、故障检查最多另 2 秒，Python 到 worker 的 HTTP 41 秒。无自动重试、无旧签名回退；同一 request_id 一天内不重复。断连取消自动任务并关闭专用浏览器；risk / login / parse / 操作超时暂停，重启也先暂停。`resume` 只能在人工完成登录或验证后使用，cookie 存在不等于登录有效。

## 部署、配置与同步

| 部件 | 配置与边界 |
|---|---|
| worker | `mediacrawler-browser`，入口 `python -m browser_worker`；HTTP 仅 `127.0.0.1:8992`，CDP 仅 `127.0.0.1:8993`，不得转发 |
| 浏览器状态 | `/var/lib/mediacrawler-browser/dy/`，目录 0700、状态文件 0600；profile 和原始响应不得回传 mac、入库或同步进代码 |
| worker 配置 | `/etc/mediacrawler-browser.env`，0600；token 至少 32 位；`DISPLAY` / `XAUTHORITY` 取当前 Ubuntu 登录桌面，重新登录后检查路径 |
| Python 配置 | 按机维护 `.env`：`SOCIAL_DY_SEARCH_BACKEND=browser`、`SOCIAL_DY_NAS_PROXY=http://10.167.18.100:7899`、与 worker 相同的 `BROWSER_WORKER_TOKEN`；浏览器模式漏配 NAS 时拒绝 HTTP 读取，不回退快代理 |
| ECS 配置 | 按机维护 `.env`：`RM_DY_BROWSER_SEARCH=true`；默认 false。只在 ECS 开监控调度；不需要重启 feishu-res / 问答桥 |
| 持久调度状态 | ECS `server/data/release-monitor/dy-browser-pace.json`，部署排除整个 data；保留上次发出时间，重启不压缩间隔 |

1. 先确认部署时间允许、worker 不忙、ECS 同步 / 报告 / PPT / 抖音队列为空、Ubuntu 资源服务无在途任务。`/download/tasks` 不含社媒任务，不能只看它。
2. `git status` 与各脚本 `DRY_RUN=1` 核对同步范围，只带本次改动。环境、profile、预算与运行数据按机维护，不随代码覆盖。
3. SignSrv `bash deploy-ubuntu.sh browser-worker` 只同步 worker、自己的 unit 和实施文档并重启自己；不安装依赖、不重启旧 signsrv、不设置开机启动。原生人工模式为 `browser-manual`，只读调试模式为 `browser-observe`，与 worker 互斥。
4. Python `bash deploy-ubuntu.sh social` 只同步 `app_server/services/social/` 及操作文档，重启 `mediacrawler-srv`；不升级依赖 / yt-dlp、不改 CLI。首次启用前备份并配置本机 env。
5. 用户明确指令后，按 feishu_docs 部署指南执行 `bash tools/deploy-ecs.sh backend` 并配置 ECS 开关；此仓库的部署约束要求先 Ubuntu、再 ECS。实际部署前重跑差异和在途检查。
6. 一次生产入口验收成功后观察下个完整定时轮次；不要重复运行整轮来凑验收。出问题先暂停自动任务或禁用抖音，不绕过人工验证。

紧急停用优先保持 NAS，关闭抖音任务或停 worker。需要退回旧搜索时，经确认将 Python 后端设为 `legacy`、ECS 开关设为 false 并重启相应服务；保留 `SOCIAL_DY_NAS_PROXY`，避免回滚时重新启用快代理。旧搜索的签名问题仍未修复，回退不等于功能恢复。

## 2026-11-16 关键证据与更正

| 阶段 | 结论 |
|---|---|
| 原请求签名对照 | 原网页签名可返回结果，替换为 SignSrv 新签名返回 `verify_check`；不能把 cURL 重放成功当成自动签名修复 |
| 旧 worker 网络问题 | 曾在任务 / 60 秒观察窗口之外 abort 搜索，导致手工也报网络问题；路由拦截还改变缓存行为。旧 `verify_check` 仍是真实平台响应，不能全部归因于本地代码 |
| 原生对照 | 同一 Ubuntu、账号、NAS、专用 profile 重新启动；首次条款窗曾使窗口认定出错，早期成功反馈未计验收。后续核对实际专用搜索页并得到用户确认，才认定人工基线通过 |
| 页面操作 | 精选首页 Enter 提交没有产生搜索请求；改点可见“搜索”按钮成功。筛选菜单由 hover 展开，继续点击“筛选”反而收起，改为 hover 后直接点“一周内” |
| 人工筛选响应 | HTTP 200，936241 字节、3 帧、10 条；9 条在近七天，另 1 条为 2026-10-17，证明仍须业务日期过滤 |
| 自动服务适配验证 | 临时 Python 服务适配层 → worker 0.3.0 → 原生 Chrome → 搜索 / 一周筛选，2.72 秒返回 10 条，日期过滤后 9 条；观察到 4 次搜索请求，含 2 次网页预取 |
| NAS 读取探测 | 临时适配代码的抖音登录探测成功；把快代理函数替换成禁止调用的断言后仍通过 |
| 兼容性 | 本次实测 Chrome 157.0.8103.78 + Playwright 1.42.0 的 CDP 路径通过；未升级共享依赖，后续浏览器升级仍需回归 |
| 生产状态 | 旧 signsrv / mediacrawler-srv 未重启，Python / ECS 新通道未部署；尚未执行完整 9 词生产轮次，单次成功不能证明长期风控稳定 |

原始样本仅在 Ubuntu 私有目录；不在文档中记录 cookies、签名 URL、token 或用户身份信息。程序版本、适配协议版本、文档版本及部署状态分别记录，避免把“代码已准备”混同“线上已生效”。

部署前只读核对（2026-11-16 18:06 +08）：ECS 同步标志不存在，报告 / PPT / 评审 / 任务在途均为 0；Ubuntu PostgreSQL 的 pending / downloading 任务及 running 报告均为 0。worker 空闲、今日计数 14 / 40，8992 / 8993 只监听回环。Python 生产仍为 legacy，未配置 NAS 或 worker token；旧服务启动时间未变。各部署脚本干跑只涉及本次改动；ECS package-lock 仅时间戳不同，SHA-256 相同。以上状态不替代实际部署前复查。
