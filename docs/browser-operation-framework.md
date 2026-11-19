# 浏览器操作隔离与跨通道台账

- **文档版本**：v1.3；更新日期：2026-11-19。
- **初版实现**：worker 0.7.0，协议 `/browser/v1`；Python 文档 v2.35，ECS 文档 v3.772。
- **初版发布**：已于 2026-11-17 15:58–16:00 +08 部署 Ubuntu 两 worker、Python 与 ECS。抖音详情仍走 HTTP；浏览器详情候选保持关闭，未做真实对照，不宣称候选成功率或风控改善。

## 2026-11-19 · worker 0.9.5

日预算和十分钟预算返回本地最早可重试时间。平台 HTTP 429 独立标记，记录有效的 Retry-After，会话继续暂停。Quora 将旧诊断标注为已被后续故障取代。小红书搜索和详情分别记录连续失败次数、首因及阶段，首两次退避 60、180 秒，第三次需维护方处理。新浏览器任务的可用内存阈值默认 1536 MiB，可用 `BROWSER_MIN_AVAILABLE_MB` 按机设置。查状态不会启动 Chrome。

## 2026-11-18 暂停传播修正（worker 0.9.3 / Python v2.41，已部署）

09:13 抖音网页搜索返回 `verify_check`；10:13 HTTP 详情在本地票据检查时被已有风险暂停拦截，却再次调用 `session/fault`，把原原因改写为“HTTP 通道要求验证”；13:40 重遇暂停又被计为新风控。这不是三次独立的平台拒绝。

worker 的错误响应新增 `blocked` 和 `fault`，`first_fault` 保存首次来源、操作、原因和时间，重启保留。旧状态缺少原始证据时标 `legacy_unknown` / 时间为空，不按升级时间补造。`session/fault` 不覆盖已有会话暂停；新 HTTP 风险仍记录 `source=http` 并保护全会话。Python 透传元数据，已有暂停不再上报 HTTP 风险、不累加 incidents、不延长冷却；日志区分本地拦截和新请求失败。原有 kind 保持，兼容 ECS / Bridge。

抖音新增本机鉴权 `POST /browser/v1/session/diagnose`：需要 `platform=dy`、`confirmed=true`、唯一 request_id、query、`publish_days=7`；`restore_on_success` 默认 false。诊断占用 busy 并保持自动任务暂停，沿用原 profile、固定 NAS、预算和网页请求；仅一个关键词的首屏与一周筛选，不翻页、不读 HTTP 详情、不重复请求。登录前后检查通过、返回非空结果、无新故障或预算错误才算通过；显式要求 restore 时才解除会话暂停和已验证的 search 操作暂停。失败、取消、空结果均不恢复；请求 ID 保留，不清用量。一次成功只证明当次搜索恢复，不证明 HTTP 详情或长期稳定性。

运维 CLI：在原 worker 环境中运行 `python -m browser_worker.control diagnose --platform dy --query '智驾 发布会' --restore-on-success`。不得先 resume 再探测。诊断结果写 `dy_diagnosis` 并经 status / Python 操作健康透传。部署先三 worker（共享源码），再 Python social；不需要重启 ECS / Bridge。发布前核对整轮监控完成日志、报告与下载、浏览器在途任务；不能只看关键词队列归零。

## 故障边界

`operations.search/read` 分别持久化故障。搜索输入框、筛选控件超时只暂停搜索；解析和普通网络故障暂停当前操作。已完成点击、等待响应时使用 `wait_search_response` 阶段，避免把响应超时误报为控件超时。

登录失效、平台验证、Chrome 关闭 / CDP 断连仍暂停整个会话。调用方取消正在执行的浏览器任务仍关闭专用浏览器并保护全会话。报告在本地队列等待时取消，不关闭其他在途任务。预算对两个操作共同生效，到期恢复不清空用量。

HTTP 详情发现 401、平台登录状态或验证拒绝时向 worker 报告会话故障。保护通知失败仍向上抛原风险类别，公共层记录持久冷却；下次 HTTP 请求必须先通过 worker 票据检查。已发送的请求不能撤回；没有自动换实现、换 IP 或补发请求。

旧 state.json 原样保留 hits；仅明确带搜索控件阶段的旧 ui 暂停迁至 search。未知暂停不推断。进程启动仍要求专用会话确认。`session/resume` 不自动清除操作故障；单独恢复操作需 `{"platform":"xhs","confirmed":true,"operation":"search"}`。它先验证登录，并拒绝跨过现存的会话级暂停。操作恢复表示人工确认可继续，不是程序已验证控件修复。

## 健康检查

worker 的 `status` 返回 `operations`、`budget` 和 `capabilities`。`session/health` 可带 operation，只校验该操作；不带时只校验会话登录，搜索控件故障不冒充登录失效。

Python `/api/v1/social/health` 对两平台返回：

| 操作 | 默认实现 | 登录来源 |
|---|---|---|
| 抖音搜索 | browser | dedicated_browser |
| 抖音详情 | legacy HTTP | cookiebridge |
| 小红书搜索、详情 | browser | dedicated_browser |

浏览器检查只读本机页面，无主动平台 API；HTTP 详情有独立登录探测，成功缓存 1 小时、失败 10 分钟，探测请求也计入台账。未探测显示 unknown，不伪装为健康。worker 的会话故障会覆盖两条通道；搜索 ui 不覆盖 HTTP 详情状态。健康探测与其它平台并行，避免叠加总耗时。

ECS 深度健康摘要展示操作状态、登录来源及分通道用量。告警与恢复按平台＋操作记账；搜索恢复不会报成整个平台恢复，详情 CookieBridge 失效不会提示只去专用窗口登录。

## 成本口径

额度仍为抖音 **32/10 分钟、160/+08 自然日**，小红书 **24/10 分钟、160/+08 自然日**；搜索间隔 240 秒、动作间隔 25 秒不变。两边统一统计已接入的内容请求及 HTTP 登录探测；这不是关键词数、任务数或全部网络包数。

- browser：被动监听已识别的搜索、详情、评论与详情页请求，失败、人工操作和预取都计数；不开请求拦截。自动动作只做预留检查，最终按观察到的请求记账。网页可能自行超出预留，暂停后续自动任务，不能撤回已发请求。
- http：服务端每次派发前向同平台 worker 申请一次票据；额度不足或会话故障时不发送。每张票据只能用一次，失败 / 取消不退款；极短的“已扣账、尚未发送便崩溃”窗口会保守多计，不会漏计后重发。CLI 不接入这套台账。
- bootstrap、短链和搜索建议等辅助请求单列，不占内容额度。静态资源、媒体下载、遥测和未识别端点明确排除。HTTP 参数获取沿用原算法，本次不宣称修复旧自动签名。
- 原 hits 没有操作 / 通道字段，列为 `legacy_unattributed`，占用原额度；不补造历史。台账按 24 小时裁剪，日统计以 +08 自然日为准。

因此，与升级前 0.6.2 相比，抖音的 160 开始覆盖 HTTP 详情和登录探测；小红书仍覆盖浏览器搜索、详情和评论。两者所需请求数不同，但计量单位与纳入规则相同。公共层原有逻辑动作限流另外保留，不与此台账相加。

## 抖音详情候选与验证门槛

worker 增加 `DyReadRequest`，只允许数字 aweme_id，导航官方 `/video/{id}`，监听网页自身详情响应。校验内容 ID、正文、发布时间与主视频播放地址；无响应、结构变化、无播放地址都明确失败。若站点改为纯 SSR，本候选会失败，后续应有针对性适配；不会偷偷改用 HTTP 请求。

两个开关默认关闭：worker `BROWSER_DY_DETAIL_CANDIDATE=0`；Python `SOCIAL_DY_READ_BACKEND=legacy`。候选需前者为 1、后者为 browser，且抖音搜索浏览器已经启用。配置不足时健康状态报告 unsupported。生产不因发布 0.7.0 自动启用候选。

候选返回 elapsed_ms、Chrome 进程树 RSS 前后快照。RSS 含共享页重复计数，不是独占内存或峰值；非 Linux / 读取失败返回 null。对照时从同一客户端测量两种实现的端到端耗时，并记录同一 Chrome 进程树 RSS，不能把服务端内部耗时与端到端耗时混比。

后续少量、串行、同内容对照：正文是否完整一致，视频 URL 能否下载且含音视频轨，成功 / 失败类别、端到端耗时、RSS 快照。遇到 login/risk/session 立即结束本轮，不能改用另一实现继续取同一内容。小样本成功不足以证明长期风控表现，生产切换需人工评审。

`python test/compare_dy_detail.py samples.json` 只汇总离线记录，不访问平台、不决定切换。输入是数组，每条含 backend（legacy/browser）、content_id、ok、kind、elapsed_ms、rss_before_kib、rss_after_kib、content（title/video_url）、media_probe（video/audio 布尔值）。缺失测量显示 null，不按零计；正文一致、URL 存在与音视频验证分别报告。实际采样与媒体探测尚未进行。

## 测试、同步与回退

worker 79 项、Python 适配及 Reddit 50 项、既有社媒 55 项、部署范围 3 项、ECS 看门狗 13 项，共 200 项通过。测试使用假平台响应、临时状态和消息桩；不向飞书发送卡片、不操作普通 Chrome。Python / worker 在 Ubuntu 临时目录使用对应生产虚拟环境执行，未覆盖生产源码。

部署时先备份两个 worker 状态与代码、检查所有下载 / 报告 / 队列在途任务；升级两个 worker 并确认会话，再发布 Python `social`，最后 ECS `backend-browser`。全部先 DRY_RUN，通过既有部署脚本执行；不覆盖 .env、profile、CookieBridge、数据库。两个 worker 共享源码目录，必须同一维护窗口完成两个 unit 的升级，避免混用代码版本。旧签名 signsrv、CLI 和 bridge 本次没有代码变更。

只发布 Python 会因旧 worker 缺少操作健康 / 成本协议而明确失败；不能只部署共享 service.py。Reddit 窄部署含此共享文件，脚本会在依赖文件尚未发布时拒绝实际复制，避免遗漏新模块；首次升级用 social 完整范围。代码回退同样按完整兼容组合进行，保留 hits，禁止还原旧 state.json 清掉新增用量；回退到 0.6.2 会重新引入操作故障连坐问题。候选真实对照仍未执行。

## 2026-11-17 部署验收

- 干跑范围与本次改动一致，发布前所有下载、报告、ECS 同步 / PPT / 评审 / 任务及浏览器关键词队列均空。原会话未暂停，用量 DY 43、XHS 52。
- 小红书 worker 15:58:36、抖音 worker 15:58:43、Python 15:59:42 生效；ECS PM2 于 16:00:28 重启。均通过既有窄部署脚本，源码 checksum 干跑复核无差异。旧 signsrv 仍是 11-05 的进程，bridge 无代码变动；生产环境文件未改。
- 两专用窗口沿用原 profile，打开并验证登录后恢复，无需重新登录。仅恢复部署前已健康会话；未清除风险记录或用量。
- ECS → 13097 → 资源服务真实搜索：抖音“智能驾驶”近一周返回 1 条，非缓存，6.007 秒；小红书“辅助驾驶 真实体验”返回 2 条，非缓存，3.817 秒。请求 limit=2，抖音数量为业务日期过滤后的结果，不能据此判断平台只返回一条。
- 各取一条详情，refresh=true：抖音 HTTP 返回标题及视频地址，2.488 秒；小红书浏览器返回 370 字正文和 1 张原图，3.744 秒。没有生成报告、分发或发送测试群消息，也未测试抖音候选详情。
- ECS `/api/health/deep` 全部通过，摘要实际展示搜索 / 详情来源及分通道成本。16:03 检查：DY 49/160＝旧 43＋浏览器内容 4＋HTTP 登录 1＋HTTP 详情 1；XHS 58/160＝旧 52＋浏览器搜索 4＋详情 2。辅助请求另外计数，两平台原日内 hits 逐条核对保留、均未暂停、无在途动作。
- 备份及证据：Ubuntu `/home/zhang/.local/state/mediacrawler-operation-framework-20261117-155623/`；ECS `/var/backups/feishu-tool/browser-operation-framework-20261117-155623/`。均为私有目录，包含部署前代码 / 状态、部署后健康与真实请求结果；Ubuntu 文档最终回写通过 docs 目标同步，不再次重启。ECS 发布记录在本地项目文档维护。

少量验收通过不代表完整每日轮次或长期成功率已验证；搜索控件偶发问题和抖音候选的音视频完整性 / 性能对照仍需后续观察。

## 2026-11-18 抖音恢复验收

- 14:25:02「智驾测评」手动监控已完成（20 条、推送 1/1），确认整轮终态后才发布。14:26–14:27 通过原部署脚本更新三 worker 与 Python social，三平台原预算 hits 和暂停／操作状态逐项保留；ECS、Bridge、旧 signsrv 未重启。
- 14:27:23–14:27:32 仅执行一次诊断：`智驾 发布会`，首屏及一周筛选，返回 9 条；没有可见验证，4 次实际内容请求含网页预取，日用量 24→28。未重试、未翻页、未读取 HTTP 详情、未生成报告或测试群推送。worker 保存 passed / restored=true 并解除暂停；历史故障归档为 last_fault，旧状态缺少来源的字段仍如实标 unknown。
- 后续发现旧版本 14:20 的重复告警曾把 Python 冷却延长至约 14:50，新增成功证明与冷却同步：仅清启动时间早于恢复证明的旧冷却，新风险不能被旧证明清除。14:37:27 确认本轮报告终态与自动分发完成，14:38 通过原脚本补充发布 Python social，随后按 worker 成功证明清除旧 search/read 冷却，均为 0；未再次执行平台搜索。原风险与用量保留，未手动强制标绿。
- 验证：worker 136 项、Python 适配 59 项、原社媒 55 项离线通过（共 250 项）。备份与单次探测证据：Ubuntu `/home/zhang/.local/state/dy-pause-fix-20261118-1426/`；原始响应只存元数据，无 Cookie 或签名 URL。
