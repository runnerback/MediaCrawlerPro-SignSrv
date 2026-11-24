# 小红书专用浏览器接入

- **文档版本**：v1.12，更新日期 2026-11-24。
- **程序版本**：小红书 worker 0.9.7，网页适配 `xhs-web-search-20261124.1`，已部署到 Ubuntu。

## 2026-11-24 搜索结果混排展示卡

09:24:57 搜索「智驾体验」时，首屏的 20 条笔记中穿插了 1 张直播卡和 2 张热搜卡。原解析器遇到第 4 个条目 `live_v2` 后丢弃整页，并暂停后续搜索。

首屏与筛选页现在都只收录明确标记为 `note` 的条目，再按笔记 ID 去重和截取。其它明确标有类型的展示卡跳过，全部为展示卡时返回零条笔记。每页诊断分别记录返回的笔记数，以及直播卡、热搜卡和其他展示卡的跳过数量。缺失类型、损坏的笔记和异常的响应结构继续报解析错误，登录及验证错误沿用会话保护。

上线前已回放故障原始响应，保留全部 20 条笔记、原始顺序和详情链接参数。48 项小红书及操作隔离回归通过。

09:39（UTC+8）完成验收。通过 `browser-xhs` 专项发布并单独恢复 search，生产资源服务使用「智驾体验」执行一次近一周检索。5.0 秒返回 20 条，未命中缓存。首屏和「一周内」筛选页均各跳过 1 张直播卡、2 张热搜卡，并各保留 20 条笔记。worker 状态显示搜索和详情均就绪。

## 2026-11-19 详情长期暂停修复（0.9.4）

09:37:18 / 09:37:23 两篇资讯报告在请求平台前被旧详情暂停拦截。原故障发生于 11-17 19:35:43，`open_note` 总耗时约 5 秒；旧实现只保留阶段和异常类别，不能据此断定原生弹窗或网络故障。当天 11 个搜索词均成功，检查时预算 27/160，登录有效。

- 详情统一直接导航到保留 xsec_token 的完整笔记页；不再点击当前搜索结果里的卡片，消除对卡片和旧详情弹层的依赖。每次只导航一次，仍由网页生成请求，不重放签名、不换通道。
- 仅详情的 network / ui 故障按 60、180、600 秒退避，最大 600 秒。有新任务才允许一个串行探测；没有定时请求循环，不重试同一 request_id，仍执行预算和动作间隔检查。真实成功才清除操作暂停，健康在成功前显示 cooling_down / probe_pending。
- 风控、拒绝、登录失效、会话暂停和解析漂移不自动解锁；导航超时若同时发现登录 / 验证要求，优先保留平台原因。旧 open_note 超时按原发生时间迁移，既有预算和首故障保留；成功恢复历史及故障时诊断独立留存，后续搜索不会覆盖它。
- Python 报告接口配套改为具体故障文案。普通详情退避复用 ECS 已有的一次延后入队协议，第二次失败仍明确报错，不无限等待；验证 / 登录提示指定 Ubuntu 专用窗口，普通 CookieBridge 不能代替。

生产两次非缓存详情读取均通过：`xhs-6af6e309000000002b0259b8`（L3 智驾）正文 124 字符、159 秒有声视频地址；`xhs-6afd5bfb000000002b01b813`（智界独立）正文 281 字符、4 张配图。首条约 6.3 秒，第二条约 23 秒含本地动作等待；请求用量 27→31，搜索 / 详情均 ready，无需用户重新登录。这里只证明读取恢复，不冒充完整报告已生成。

后续生产 `/download/social` 两篇素材制备均 done：`tsk_5825400ee38d` 包含 source.txt 及 4 张有效 JPG；`tsk_62b4d04294c1` 视频 34,124,993 字节、159.641 秒，ffprobe 确认 H.264 视频和 AAC 音轨。最终请求用量 35/160，未追加搜索。198 项相关离线回归通过；Python 报告提示于 10:05 等其它报告、下载和自动分发终态后发布，基础健康通过。未重启 ECS / Bridge，未发送测试群消息，未补跑完整报告。

备份和私有验证结果：Ubuntu `/home/zhang/.local/state/xhs-read-fix-20261119/`；离线测试目录 `/home/zhang/.cache/xhs-read-fix-20261119/`。小红书单独用 `deploy-ubuntu.sh browser-xhs`；Python 使用 `social` 目标（同时同步 download.py 与 report_errors.py），在报告 / 下载 / 分发空闲后重启。ECS 兼容已有协议，无需重启。

## 2026-11-17 19:22 搜索恢复验证

用户要求再次尝试。确认专用会话未发生登录 / 风控暂停、无在途任务后，仅调用 `session/resume` 恢复 `operation=search`，再由生产资源服务 `/api/v1/social/search` 执行“智驾发布会”、`recent_days=7`、`limit=20`。首屏和筛选响应均 HTTP 200，`open_filter` 到 `select_filter` 约 77ms，最终 20 条发布日期为 11-12 至 11-17，均有日期，`cached=false`。原用量保留：手动搜索后 73，本次完成后 75/160，滚动 3/24；未重启、清空额度、切换出口或重跑整轮群推送。

ECS 经 13097 查询生产健康：小红书 `search/read.ok=true`，冷却均为 0；随后复查无新增暂停。旧 `ui` incident 在一小时历史窗口内仍会保留，但当前操作状态已恢复；不是删除历史错误来制造绿灯。本次成功只证明当前完整搜索可用，不能证明翻译提示是历史超时根因或偶发问题彻底消失。

原状态、实际响应、只读 DOM 时间线和收尾状态保存在 Ubuntu 私有目录 `/home/zhang/.local/state/mediacrawler-xhs-retry-20261117/`。未修改程序，worker 仍为 0.8.1，记录按 docs 目标同步。

## 2026-11-17 晚间翻译提示配置

用户要求关闭翻译弹窗。19:17 +08 在抖音、小红书、Quora 各自的 `chrome://settings/languages` 关闭 **Use Google Translate**；重新加载设置页，开关均保持关闭，并只读确认各自 `profile/Default/Preferences` 的 `translate.enabled=false`。这是 Chrome 自身持久设置，不需要修改 worker 代码或重启服务；本次没有实际重启验证。新建或重置专用 profile 时，需要重新检查此设置。没有修改日常 Chrome 或系统级策略。

操作前均无在途任务；只访问本地设置页，没有补发平台搜索。前后请求计数一致：抖音 73、小红书 72、Quora 56。设置后小红书仍保留 search/ui 暂停，read 健康；不能把关闭提示等同于筛选故障修复。原故障日志只有阶段和异常类别，没有 Chrome 原生弹窗现场，无法确认因果。

设置依据：[Chrome 官方语言设置说明](https://support.google.com/chrome/answer/173424?hl=en-Gb)。配置前值与验证记录在 Ubuntu 私有目录 `/home/zhang/.local/state/mediacrawler-translate-20261117/`。回退可在对应专用浏览器同一设置页重新开启，不能运行中直接覆盖整个 Preferences 文件。

## 11-17 下午筛选暂停与安全报告补跑

后续加固已部署，把控件故障隔离至 search，详情可以继续；登录 / 验证 / Chrome 不可用仍暂停全会话。操作恢复与台账迁移见 [0.7.0 框架记录](browser-operation-framework.md)。本次真实筛选通过，尚不能据此认定 select_filter 偶发问题已彻底解决。

14:32 搜索“智驾 事故”成功；14:37 搜索“新能源事故”的首屏与预取已返回 HTTP 200、页面有结果，随后 `select_filter` 阶段超时。worker 为 ui 原因暂停。14:42:05 / 14:42:09 两篇安全报告读取在动作开始前被已有暂停拒绝，未进入详情抓取；当时日用量 48/160。报告接口仍将原因改为通用“暂时读不到”，不能把该文案当作内容失效或内存故障证据。

用户反馈 Ubuntu 内存告警。14:47 检查 MemAvailable 约 28 GiB、swap 已用约 6.5 GiB，最近五分钟 memory PSI 为 0，14:25–14:43 内核及 systemd-oomd 日志未发现 OOM 杀进程记录。专用 Chrome、CDP 及 DOM 均能响应；未证实内存是此前筛选超时的原因，也不能用当前余量排除历史瞬时卡顿。

按用户要求重试：先保存原 state / 内存证据，核实专用登录且无可见验证，再恢复会话；没有重启、切 IP、同步 Cookie 或清空用量。按篇串行执行原 doc_adas_safety 管线，结果：

| 原内容 | 任务与报告 | 结果 |
|---|---|---|
| 他以为“车会自己刹停”，却撞死了那个正在 | `tsk_5c796bc582de` / `rep_ymisqqwuts46e2` | 14:54:29 完成，[报告](https://gri.feishu.cn/wiki/XR1DwdWXri9OcNkzLw0cQrIUnSe)，9 张原图 |
| 智驾高速误刹被追尾，凭什么前车全责？ | `tsk_88f18c2545cc` / `rep_wx2qtw5obl7vrf` | 14:57:23 完成，[报告](https://gri.feishu.cn/wiki/I0fPwnnLuiz4unk5qarcsnPhnwg)，67 秒视频完成 Whisper、报告保留 8 张图；视觉模型未选事故视频片段 |

两篇内容库均 done，Obsidian 实际文件存在，red / wechat / x 分发均 done。未发送群消息或发布文章。收尾 worker 仍 0.6.2，52/160、未暂停、未忙碌、读取队列空。证据在 Ubuntu `/home/zhang/.local/state/mediacrawler-xhs-safety-retry-20261117/` 和 ECS `/var/backups/feishu-tool/xhs-safety-retry-20261117/`，目录 0700。仅记录同步，不部署代码或重启服务。

**当时待修复**：本次补跑没有复现并修正 select_filter 超时根因。搜索与详情操作隔离随后已在 0.7.0 实施；登录 / 平台验证 / 会话不可用仍共享保护。不能把补跑成功视为筛选问题已消除。

## 请求容量调整（0.6.2）

当前五类目共 11 词，一轮约 44 次内容请求；原 40 次日预算不足以支持一轮。用户授权提高为 **24 次 / 滚动 10 分钟、160 次 / 日**，保留 240 秒搜索节奏和平台验证暂停。13:29 被拒绝的搜索没有发到平台，38 次既有用量继续保留。容量测算、离线测试与部署状态统一见[两平台预算调整记录](browser-worker.md#2026-11-17-请求容量调整062)。

## 报告读取调度（0.6.1）

小红书视频与图文原已接入统一报告 / Obsidian / 分发管线。11:04:33 第一篇详情读取完成，11:04:38 第二篇返回，本地 25 秒动作间隔导致 gap；群卡统一文案掩盖原因。不是缺少报告适配，也无本次验证码证据。

报告制备显式传 read.wait=true：worker 独立 FIFO 等空闲和 25 秒动作间隔，排队最多 60 秒，实际执行仍 38 秒；问答默认不等。预算、登录、风控立即失败，不自动解除、不重复请求平台；等待中取消不关闭另一个正在使用的浏览器。status.queued_reads 包含在执行 / 等待的报告读取，部署要检查为 0。

Python report_source → service.read(wait_browser=True) → xhs → 8994；本机 HTTP 105 秒，service 120 秒。ECS 社媒创建上限 420 秒，覆盖详情与最多 9 张图片下载，不按原 15 秒超时重复提交；普通状态查询规则保持原样。范围：两 worker + Python social + ECS backend-social-report（仅 pipeline.js）。离线 worker 66、Python 22+55、ECS 16 项通过。已于 11:17:41 部署小红书 worker，11:17:43 部署抖音 worker，11:17:50 部署 Python，ECS 11:18 完成单文件发布；原 profile、固定 NAS、预算保留。发布前全平台下载、报告、PPT、同步及搜索队列均空，未触碰其它未发布代码。

真实验收：同批相隔 5 秒提交两个 `/download/social`，原失败 `xhs-6af5a1ce0000000023012d9d` 5.24 秒完成，578 字正文、1 张原图；视频 `xhs-6afa7d4c000000002303e305` 等待后 24.34 秒返回任务，下载 82.17 秒 / 720p / H.264 + AAC 视频。后者 Whisper 完成、视觉选帧 3/3 成功。两篇均经现有 reportGenerator 生成真实报告，原图文保留 1 图，视频保留 3 帧，Obsidian 落盘，red / wechat / x 全为 done，分发文件和图片附件存在；没有发布文章或发送测试消息。

报告：[原失败图文补跑](https://gri.feishu.cn/wiki/Sq8NwFc9kiXN5jkXLfscHCiHnOc)、[视频验证](https://gri.feishu.cn/wiki/SantwhzgBiI5Gtkejticcnhdnpb)。这里只验证报告生成和分发稿产物，未发布到平台。小红书收尾 34/40、滚动 4/12、未暂停、读取队列空。

证据及回滚：Ubuntu `/home/zhang/.local/state/mediacrawler-report-ready-20261117/` 保存两平台原状态、改前代码包和任务编号；ECS `/var/backups/feishu-tool/report-ready-20261117/` 保存 pipeline 改前代码、真实报告状态和日志。恢复代码也须走对应部署脚本，不能清空预算或覆盖 profile。

## 2026-11-17 筛选与故障分类修复

同一关键词复现了原故障：页面实际入口为 `.filter`，旧代码额外要求 `.ai-chat-filter`，导致 hover 超时。改为可见 `.filter` 中精确文字“筛选”的唯一入口，支持两种已观察到的结构；保留 Playwright strict 检查，不用 first() 掩盖歧义。筛选项继续排除 `aria-hidden=true` 节点。实际 Chrome 的离线 DOM 用例覆盖两种结构、隐藏入口、重复入口报错；真实生产搜索通过首屏与一周筛选。

UI 故障保留 `open_filter / select_filter` 阶段及异常类别，分类 ui；后续暂停不改写为 login。页面诊断记录筛选入口结构布尔值，不输出 cookies、签名 URL 或正文。重启保留原始暂停原因，专用 Chrome 退出时标 session；健康状态检查原生进程、CDP 与页面，Python 最多缓存 60 秒。

预算保持 **12 次 / 10 分钟、40 次 / 日**，240 秒间隔、单平台一次一个；平台验证仍暂停且需人工处理。两平台发布、故障透传、告警建议和备份统一见[抖音实施记录的修复段](browser-worker.md)。本次没有清空计数、换 IP 或重放签名请求。

收尾核查（10:01 +08）：两平台均 0.6.0、`paused=false`、`busy=false`，Chrome 与 CDP 存活，ECS 队列为空；小红书日预算 16/40、滚动 8/12，抖音 17/80、滚动 4/24。生产深健康检查通过，7 平台正常。worker 启动：小红书 09:55:45、抖音 09:55:46；资源服务 09:56:30、ECS 09:56 重启。源文件校验一致。后续保持现有每天 09:00 定时；没有补发今日已结束的监控批次。

## 2026-11-17 首轮定时巡检

ECS `RM_XHS_BROWSER_SEARCH=true`，Python `SOCIAL_XHS_SEARCH_BACKEND=browser`；独立 worker 自 11-16 20:25:51 运行，固定 NAS。09:02:13「辅助驾驶 真实体验」成功返回 20 条；09:06:19「智驾 车主 实测」失败在 `open_filter`，异常 `TimeoutError`。首屏和预取的 v2 搜索响应为 HTTP 200，页面诊断记录 30 个卡片节点、输入关键词匹配；没有捕获到可见验证框或拒绝响应。定位到 `.filter.ai-chat-filter` 的 hover 阶段，尚不能确定是控件变体、遮挡或渲染时序；浏览器退出后无法只读复查该现场 DOM。

09:10:14 下一词收到 `kind=login` / 会话暂停，ECS 按通用登录故障提示普通 Chrome 重新登录与同步 CookieBridge。这是错误归类与处置提示不匹配，不能据此认定账号失效或平台风控。当天计数 6 / 40，未触及本地请求上限。

小红书搜索、详情与登录检查都使用专用 profile；CookieBridge 不向它注入 cookies，也不解除暂停。09:41 CookieBridge 已能从普通浏览器扩展取到 cookies，但不代表专用浏览器恢复。worker `browser_open=true` 仅反映旧 context 引用，当前 `native_running=false`、8995 未监听；进程存活健康检查不能证明搜索链路可用。

待修：筛选控件定位 / 可操作性诊断、暂停原因向上透传、专用 Chrome 退出后的健康状态。本次保留暂停和计数，未重启、恢复或补跑搜索。

## 会话与出口

同一种系统 Chrome，固定 NAS；小红书独立 `mediacrawler-browser-xhs`、profile `/var/lib/mediacrawler-browser/xhs/profile`、HTTP 回环 8994、CDP 回环 8995。抖音继续使用 8992 / 8993 和原 profile，两平台不共享登录资料、暂停状态、预算或队列。

网页自行产生请求与签名，只监听响应；不拦截请求、不切换 IP，不重新计算或重放签名。搜索、详情及登录检查统一用本专用会话；短链经同一 NAS。CLI、旧 SignSrv 和其它平台继续走原实现。登录 / 验证需人工完成；拒绝、验证或解析漂移会暂停自动任务，不自动恢复。复用外部协议阻断与启动自检，防止 Open xdg-open 阻塞。

## 网页协议

- 当前大屏首页实际输入为 `textarea#search-input-in-feeds`，搜索页为 `#search-input-ai`；小屏普通输入为 `#search-input`。隐藏输入不能视为可操作控件。
- `/search_result_ai` 产生 `POST so.xiaohongshu.com/api/sns/web/v2/search/notes`，不只有旧 edith v1 接口。匹配关键词、page=1、page_size=20、sort、note_type 及筛选项。
- 一周筛选为 `filter_note_time=["一周内"]`；首屏加筛选实测 4 次内容请求，含两次网页自动预取。返回首屏 20 条笔记；跳过 `hot_query`，未知类型报解析错误，业务层再按日期过滤。不主动翻页。一天 / 半年筛选有适配，尚未真机验收。
- 卡片点击通常发 feed JSON；直接进入 `/explore/<id>` 可在 HTML 中带详情。两种都计预算，评论另计。正文来自页面 `noteDetailMap`，裁剪成原服务端格式，不输出账号 id、完整内部状态或签名头。
- 页面先出现带 noteId 的占位卡。0.5.2 起等待有效发布时间与正文字段后解析，避免误报空正文成功；0.5.3 补上 SSR 详情文档计数。无正文但有图片属于有效图文。
- 登录检查读取当前页面登录标记、可见登录 / 验证提示并确认 session cookie 存在，不额外发登录 API。它反映当前页面状态，下一条真实请求仍检查平台拒绝。

## 限流与调度

独立预算 **24 次 / 滚动 10 分钟、160 次 / 日**（0.6.2，+08 日界）；搜索、自动预取、详情文档 / feed、评论、失败请求均计数，建议词等辅助请求单独记录。预算控制后续自动动作，不能撤回已发出的网页请求，也不阻断人工操作。

搜索间隔继续为 240 秒，源于初始预算安排，**不是测得小红书必须等待 4 分钟**。当前五类目合计 11 个关键词，每日 09:00 一轮，独立 FIFO 从第一词到第十一词约 40 分钟，和抖音并行。问答搜索不排队；缓存仍可命中。worker 单动作最多 38 秒、单会话一次一个，动作间至少 25 秒；0.6.1 起报告详情可排队最多 60 秒，问答详情仍不等。

ECS 搜索与小红书详情的 HTTP 瞬断不自动重发。login / risk / rate / cooldown / disabled / gap 停止本批排队词，其它平台继续。发出时间和在途计数持久化；待执行函数只在内存，异常退出不保证补跑。

## 配置、发布与回退

| 位置 | 设置 |
|---|---|
| `/etc/mediacrawler-browser-xhs.env` | 独立 `BROWSER_WORKER_TOKEN`、`BROWSER_NAS_PROXY_URL` 与已登录桌面参数；0600 |
| Python `.env` | `SOCIAL_XHS_SEARCH_BACKEND=browser`、`BROWSER_XHS_WORKER_TOKEN`、`SOCIAL_XHS_NAS_PROXY`；禁用列表仅移除 xhs |
| ECS `.env` | `RM_XHS_BROWSER_SEARCH=true`；默认 / 模板 false |
| ECS 状态 | `server/data/release-monitor/xhs-browser-pace.json`；部署排除 data，和抖音隔离 |

先 `DRY_RUN=1` 比对，再用批准入口：SignSrv `bash deploy-ubuntu.sh browser-xhs` 只重启小红书；Python `bash deploy-ubuntu.sh social` 只发布社媒层；ECS `bash tools/deploy-ecs.sh backend-browser` 固定两个文件（socialApi / rednoteSearchQueue），不夹带未上线评审改动。共享 worker 先跑抖音离线回归，抖音下次重启才加载磁盘新版本。不升级依赖。

部署前核查 PG 全平台下载 / 报告及 ECS 在途队列；22:00–03:30 不重启 ECS。Python `.env` 必须归服务用户 zhang 所有且 0600：本次 root 调用 dotenv 原子改写曾改变属主，启动检查失败；恢复属主后于 **20:27:24 +08** 启动成功。改环境文件后必须检查属主，不能只看权限位。ECS 于 **20:27:07 +08** 重启。

备份只留原机器：Ubuntu `/data/mediacrawler/deploy-backups/xhs-browser-20261116/before-xhs.tgz` 为接入前 worker；同目录 `python-before-enable/` 为原环境文件和社媒代码；ECS `/var/backups/feishu-tool/xhs-browser-20261116/` 为原环境文件与替换代码。备份目录 0700，凭证不进仓库。

回退优先恢复禁用列表的 xhs 项并关闭 ECS 小红书开关，经在途检查后按部署脚本重启；不要把风控中的会话切回旧 HTTP 客户端继续请求。保留 profile、预算、暂停及队列存档。恢复旧代码时避免覆盖其它会话的新改动。

不开机自动恢复会话，worker 异常重启后暂停，需人工确认。只更新记录用 SignSrv / Python 的 `docs` 目标，不再次重启。

## 验证记录

- [x] 用户完成专用登录；离开后助手完成网页搜索与一周筛选，无验证要求。
- [x] 私有样本离线解析：20 条带日期笔记，图文 API 与渲染状态裁剪结果一致。
- [x] worker 自动搜索“智驾 OTA 更新”及一周筛选：20 条、4 次请求。
- [x] Python 真实图文：111 字、1 图、有发布日期；视频：81 字、39 秒、有带音轨直链。未下载视频或生成完整报告。
- [x] 离线：worker 52、Python 浏览器接入 18、原社媒 55、ECS 监控 / 同步排除 79、窄部署守卫 2 项通过。
- [x] 生产 ECS → 隧道 → Python → 浏览器：“辅助驾驶 真实体验”6021ms 返回 20 条近一周内容，实际 4 次请求；紧接问答另词 21ms 返回 gap，未追加请求。详情 4084ms 返回 294 字、3 图、有日期、非缓存。PG 核对搜索 20 条 / 读取 1 条 sightings，无推送记录。
- [ ] 当前 11 词完整定时轮次、持续多日及更大批量报告读取（0.6.1 已验证连续两篇）。

原始样本仅存 Ubuntu `/var/lib/mediacrawler-browser/xhs/`，0600，不同步到开发机或仓库。0.5.0 基线监听漏计 4 次 v2 搜索，停进程后已补记：筛选两次用观察到的响应时间；先前两次用较晚的筛选时间保守记账，不能当成原始请求时间。0.5.2 的两次 SSR 详情也已补计。两次修正均在 state.json 留幂等迁移标记，没有清空历史预算。阶段失败保留记录，不当成成功或风控证据。

收尾时小红书未暂停、队列为空；今日预算保留 22 / 40。抖音仍为 0.4.1、35 / 40、19:31:50 启动；旧 SignSrv 仍为 11-05 18:31:32 启动。深健康检查全部通过。未跑整轮、未发送测试群卡，现有每天 09:00 的六词监控已接入。
