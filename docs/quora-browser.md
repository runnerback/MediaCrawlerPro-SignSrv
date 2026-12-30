# Quora 浏览器与资讯流水线

## 2026-12-30　排查入口与暂停复查（0.9.14）

告警收件人可在飞书私聊「智驾小助手」发送 `社媒自检` 查看八个平台，或发送 `社媒自检 Quora` 查看最近一次巡检。查询只读 ECS 巡检缓存，不会发起平台搜索、申请快代理 IP 或修改暂停。结果超过两个巡检周期时提示暂无有效记录。

1. 先查看会话首发时间、单独暂停的操作、最近实测和自动检查。定时监控跳过的关键词数表示受影响的检索数。页面或后台返回 403 时，单凭状态码无法认定登录过期。
2. 如需查看工作窗口，在 Mac 终端运行 `ssh ubuntu /data/drive-qa/dsh-qa/tools/social-browser quora --open`。抖音使用 `dy`，小红书使用 `xhs`。去掉 `--open` 时只查看状态。窗口开在 Ubuntu 桌面，使用原专用配置。仅在看到登录页或验证提示时处理。无需操作普通 Chrome 或 CookieBridge。
3. 登录正常时保留原窗口。当前进程必须观察到故障后正常的顶层页面或原受限请求自然成功，才会安排复查。切回已打开的标签不会生成新证据。若再次收到拒绝或验证，请保持暂停，勿反复刷新或重试。
4. 纯网络或解析故障至少等待 30 分钟，日间有业务需求时复查。自动诊断间隔至少 6 小时，遵守平台等待时间和本地预算。登录、拒绝、验证与人工处理中的操作继续受保护。
5. 自动或人工确认只解除本轮已核实且未变化的网络和解析故障。单项复查时，搜索有合格命中但详情解析失败，可单独恢复搜索。整场会话暂停时，要求搜索和同一目标的完整正文都通过。恢复后由 ECS 核对两个操作和冷却。

Bridge 使用已有的服务凭据调用 ECS 的 `GET /api/agent-bridge/quora-recovery`。只有搜索和详情都就绪、冷却均为零、诊断编号匹配才写入回执。ECS 复核失败时只重查回执，不重复发起实际诊断。不可使用需要网页登录的业务页面代理地址。

2026-12-30 09:40（北京时间）原会话自动复查命中 5 条，目标和正文标识一致，完整正文 1,952 字。12 月 2 日详情解析暂停与 12 月 4 日会话暂停同时解除。09:42:50 ECS 复核回执落盘。未补跑当天跳过的定时检索。

以下保留早期版本的发布记录，复查规则以本节为准。

- 文档版本：v1.7；更新时间：2026-12-01。
- Quora worker 0.9.9 在 0.9.2 的运维诊断上增加显式的一步恢复；协议仍为 `/browser/v1`。Quora 恢复功能的发布基线为 Python v2.40 / ECS v3.779，后续版本见各仓库指引。
- 发布状态：Ubuntu、Bridge、ECS 后端与客户端已部署；0.9.2 Quora 发布未修改 Bridge／前端。Quora 诊断通过并已恢复，ECS 搜索和非缓存正文读取通过；0.9.0 按需启动见 [生命周期记录](browser-lifecycle.md)。生产模型报告、Obsidian 与三渠道分发已有两篇实际产物，见文末 2026-11-18 核查；完整多日定时稳定性继续观察。开发清单见 [工作区接入清单](../../docs/quora-integration.md)。

## 按需自动复查（0.9.10）

Bridge 的 `quora-recovery.timer` 在北京时间 08:00 至 21:58 每两分钟调用一次经过鉴权的本机 `session/check-recovery`。健康、在途、没有近 12 小时搜索或详情需求时只读本地状态。实际诊断占用原 worker 的独占执行槽和请求预算。网络故障至少等 30 分钟，HTTP 429 遵守 Retry-After，未给等待时间时至少等 6 小时。两次自动诊断至少相隔 6 小时，重启后继续计时。

登录、验证和拒绝访问会保持暂停。原工作标签收到新的正常顶层页面，或原会话自然收到之前被拒的同一后台请求的成功响应，才允许带着真实业务需求重新核验。单独收到 200 不能恢复。系统也能接收当前进程 5 分钟内干净的搜索及完整正文诊断凭据。每次确认都检查登录、验证和新拒绝；自动确认不会批准忽略后续辅助拒绝。需要人工登录或完成可见验证时，请在 Ubuntu 的 Quora 专用标签页处理，之后由定时器接手。

Bridge 会经 ECS 检查搜索、详情与冷却，把已复核的诊断编号写入本机状态目录。ECS 暂时不可用时，后续只重查业务入口。看门狗沿用原故障的通知对象，恢复卡附搜索条数和正文字数。`systemctl list-timers quora-recovery.timer` 可查看下一次检查，`journalctl -u quora-recovery.service` 查看执行记录。

## 一步恢复 Quora（0.9.9）

运维收到明确恢复指令时，在工作机运行 `ssh ubuntu /data/drive-qa/dsh-qa/tools/recover-quora`。Bridge 先读本机 worker 状态。会话暂停时调用 `session/diagnose` 并传 `restore_on_success=true`，用原会话搜索并读取第一条完整正文，在同一操作内检查登录与恢复凭据并确认。出现新的 Quora 拒绝响应、可见验证或限流时保留暂停，输出具体原因。会话已正常时跳过诊断。最后经 ECS 的业务入口复核搜索、详情与两项冷却。各自动监控只记录结果；这个命令仅供运维。

`python -m browser_worker.control diagnose --platform quora --query 'Tesla FSD' --restore-on-success` 可在 worker 运维环境执行本机步骤。省略开关仍然只诊断。飞书按真实定时轮次汇总同一暂停挡住的关键词检索数，按故障与北京时间日期去重。

2026-12-01 16:17（北京时间），Quora worker 0.9.9、Bridge 运维命令与 ECS v3.836 已部署。生产会话当时处于待命状态，新命令直接完成 ECS 搜索、详情和冷却状态复核。暂停后的确认、拒绝时保留暂停和卡片去重使用离线用例验收。

## 恢复诊断与辅助请求隔离（0.9.2，已部署）

`POST /browser/v1/session/diagnose` 仅接受 Quora、运维 token、confirmed=true、唯一 request_id 及关键词；固定近一周／5 条，不能传任意 URL 或脚本。CLI 为 `python -m browser_worker.control diagnose --platform quora --query 'Tesla FSD'`（在已配置 worker token 的运维环境执行）。自动任务不得调用。

全程保留暂停和 busy，固定 NAS／原 profile，先检查预算，最多一次原生搜索及第一条结果详情；冷启动仍检查登录与可见验证。搜索命中、正文身份一致且完整才通过，每步等待 3 秒观察后续响应。总时限 150 秒，CLI 等 180 秒，不自动重试；失败、断连、取消都保留暂停，所有实际请求继续记账。诊断只存数量、状态和请求类别，不存正文、URL 参数或凭证。

通过后仍需显式 `session/resume`，同一进程内的证明 5 分钟有效。只登录成功、重启后读取旧通过记录、只恢复某个操作都不能解除会话暂停；新的核心故障立即撤销证明。通过并恢复后，仅 `/graphql/gql_para_POST` 的 `AskQuestionStepQuery` + HTTP 403 + cf-mitigated: challenge 可作辅助警告；搜索建议、自动登录、未知查询、401、429、主页面及可见验证继续保护会话。辅助警告经 Python 健康透传，由 ECS 单独警告并去重，不再误称整个平台被跳过。

旧暂停只迁移准确文案，不自动恢复。配套 Python 指引 v2.40、ECS v3.779；worker 恢复 16 项、浏览器回归 94 项、Python 26 项、告警 16 项，共 152 项离线通过。

2026-11-18 10:52 +08 完成三 worker、Python `social`、ECS `backend-browser` 发布；后者 dry-run 仅 watchdog 变化。发布前报告、PPT、同步、浏览器队列均空，无需 FORCE 或中断报告。Ubuntu 代码与旧状态备份在 `/home/zhang/.local/state/quora-recovery-deploy-20261118/`，ECS 在 `/root/deploy-backups/quora-recovery-20261118/`；不覆盖登录资料或预算。

真实诊断保持暂停执行一次 `Tesla FSD` 近一周搜索，返回 5 条；第一条回答完整读取 540 字符，身份一致，无可见验证或新拒绝。含冷启动和动作等待共 53.78 秒，随后显式恢复成功。ECS 生产入口再搜到 10 条（1.785 秒）；经 ECS 隧道调用 `/social/content`、`refresh=true` 非缓存读取同一回答，正文 540 字符完整（2.157 秒）。搜索／详情健康恢复，旧 09:38 拒绝记录与用量保留。真实验证未再次出现旧辅助 403，因此该响应的隔离分支由离线测试覆盖，后续仍需观察；未发送测试群卡，也不据此宣称完整报告或定时整轮通过。

基础爬虫及其依赖健康正常；全站深度检查因独立数据服务持续 8 秒超时返回 503，Ubuntu 本机探测也超时，故障记录始于本次部署前 10:14。该服务未重启。抖音原会话验证暂停、小红书详情 open_note 操作故障均保留。

## 已选方案与范围

**已部署的摘录扩展**：Quora 搜索摘要由 120 扩至 600 字符，配套 Python `social/base.py` 同步上限；用于 ECS 全量分批相关性评分，仍标 `body_complete=false`，不能作为完整正文生成报告。worker Quora 17 项、Python Quora 12 项及旧社媒 55 项离线验证通过。只增摘要长度，不增加搜索次数、翻页、重试或改变平台预算／暂停。11 月 18 日 0.9.1 发布当时 Quora 仍为 risk 暂停，已用 24 次保留，未向平台发起搜索验证；随后 0.9.2 恢复见上节。发布前代码和状态在 `/home/zhang/.local/state/mediacrawler-screening-deploy-20261118/`，ECS 备份在 `/root/deploy-backups/monitor-screening-20261118/`。

固定 NAS → 独立系统 Chrome → 网页自身 SSR 数据。原生搜索和详情已通过小样，不引入 Serper，不重放 Quora 内部 GraphQL、不增加签名算法，也不接 CookieBridge。用户已在 Quora 专用 profile 完成首次启动及登录。CLI 不变。

`QuoraSession` 复用会话互斥、请求台账、操作暂停和协议弹窗防护。HTTP worker 回环 **8996**，Chrome CDP 回环 **8997**；与 DY 8992/8993、XHS 8994/8995 分开。

- 搜索：普通浏览器导航实际网页搜索 URL；一周内使用网页 `time=week`，一天范围再按正文来源日期收紧；更长范围从相关性首屏按日期过滤。只解析 `searchConnection` 的具体回答和文章，问题集合、个人主页等不当作正文。当前仅首屏，不承诺穷尽召回。
- 详情：单条 `/问题/answer/作者`、`/profile/作者/文章` 或 Space 文章链接；只解析该页面根查询 `answer` / `post`，核对规范 URL 和访问权限，不从推荐内容或搜索预览拼正文。
- 数据：真实 `aid` / `pid` 构成 `answer-…` / `article-…`，问题 ID 另外保存；微秒 `creationTime` 是发布时间，`updatedTime` 单列。日期缺失为空，严格近期过滤排除，不补当天。文本按 sections/spans 解析，配图只收官方 CDN，最多 20 张；评论、嵌入视频下载与发布回 Quora 不在首期范围。
- 权限：`viewerHasAccess` 必须为 true；付费／访问受限为 `restricted`，删除或不可见为 `unavailable`，不使用截断预览生成报告。

## 故障、节奏与预算

搜索解析故障只暂停 search；详情解析故障只暂停 read。登录失效、平台验证保护整个会话，不自动换通道／出口。0.9.0 正常关闭 Chrome 可由下一任务重建；执行中断连则本次失败、不重放。内容自身 `restricted/unavailable` 不暂停其他公开内容。真实测试发现 NAS 未登录页面返回 **403 + Sign in to continue**，已优先识别为 login，而不是仅凭 403 推断风控。网页登录检查读 `ansFrontendGlobals.settings.isLoggedIn`，不发额外平台登录 API。

当前容量为 **60 次／滚动 10 分钟、100 次／+08 自然日**；网页内容 document 与 GraphQL 请求计入，搜索建议、已识别引导查询单列，静态资源和图片下载排除。首次普通 Chrome 探针在台账接入前，不能把后续台账当作当天全部探针流量；隔离 worker 验证开始后保留所有 hits。

监控跨栏目共用 Quora 独立 FIFO，最小搜索间隔 **30 秒**；浏览器动作间隔 **25 秒**。这些是初始运行约束，不是风控安全阈值。每次搜索／详情预留 8 次内容请求，最终按实际观察记账。问答不排队；报告与监控预读可等待最多 60 秒，再执行最多 38 秒。ECS Quora 搜索和详情关闭断线重发。

## 流水线接点

Python `social/quora.py` 负责规范化，统一经 `base.run`；`SOCIAL_QUORA_ENABLED=0` 默认关闭。Quora 注册到 global/both、URL 识别、健康、内容库和 `SocialAdapter`。报告将完整正文写 `source.txt`、图片存 `report/screenshots`，`source.json` 保留来源身份、作者、时间、正文完整性及图片成功／预期数量。配图经 `SOCIAL_QUORA_NAS_PROXY` 固定 NAS 下载。

ECS `platforms.js` 注册，关键词最多 5 个、默认推送上限 2 条、预读正文；OTA 代码默认词为 `Tesla FSD`、`Tesla Autopilot`、`XPeng XNGP`，生产按页面配置。2026-11-18 核查五类目均已配 Quora 词，资讯类目 09:38 卡片已有两条 Quora 内容。来源卡片统一在 `cards/sources.js`，问答桥工具、market 提示及 persona 加入 Quora。报告排版、中文报告流程、Obsidian 与 red/wechat/x 分发复用现有图文实现。Obsidian 插件不需要新增平台采集逻辑。

## 2026-11-18 会话暂停诊断

09:38:41 详情完整读取成功；09:38:44 后台附带 `AskQuestionStepQuery` 返回 HTTP 403，响应头 `cf-mitigated: challenge`。记录为 bootstrap、active=false，但这是明确的挑战响应，仍按会话级 risk 保留暂停。09:57 只读检查专用页面已登录、无可见验证框，没有重新导航或清理暂停／预算。

Cloudflare [官方说明](https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/)确认该响应头标记挑战页面，后台 fetch／XHR 也可遇到；不能由此声称用户一定能看到验证码。当时告警把请求级挑战写成“平台明确要求验证”，处理建议不够精确；09:57 当次未修改告警逻辑或恢复会话。随后已按上节 0.9.2 诊断、准确分类并恢复，不因页面仍可读而自动解除保护。

## 验证记录与限制

2026-11-17，Ubuntu 专用 Chrome、固定 NAS、用户完成登录后：

- 原生搜索和 Past week 筛选通过；单条回答正文 **2,510 字符**，来源创建日期为 2018-08-20，正确保留旧日期。
- 隔离 worker 0.8.0 真实文章读取：**1,701 字符＋1 张配图**，约 **1.8 秒**；该动作观察到 3 次内容请求。
- Python 新适配 → 回环 worker → Chrome：`self driving car experience` 返回 **10 条近一周内容，3.44 秒**；`Tesla FSD` 返回 **10 条近一周内容，1.07 秒**。长查询 `Tesla FSD owner experience` 当次为空，不能推断平台没有相关内容。
- Python 详情经 worker、原图下载与 source 文件落盘通过，**1/1 配图**成功；含动作间隔等待约 22.4 秒，内容库规范标识为 `quora-article-…`。临时输出不写生产 PG／vault。
- 离线覆盖 URL 边界、日期未知、稳定身份、回答与文章解析、访问受限、详情不混用搜索预览、故障隔离、预算、30 秒调度、断线不重发、任务制备失败终止、报告排版、Obsidian 及三渠道产物。模型调用使用桩；没有向群发测试卡，也未宣称完成生产模型报告验收。


开发验收收尾时已停止隔离 worker 及其 Quora Chrome，8996/8997 已关闭；profile 和 state 保留。停止前 search/read 健康、无暂停、无在途任务；保留 16 次预算内请求及 16 次辅助请求。DY/XHS 生产 worker、资源服务和旧签名服务仍 active，启动时间分别维持 15:58:43、15:58:36、15:59:42（2026-11-17 +08）及 2026-11-05 18:31:32，本次未重启。

证据与专用登录资料在 Ubuntu 私有目录 `/home/zhang/.local/state/mediacrawler-quora-poc-20261117/`，不随代码同步；Git 中 fixture 根据真实结构脱敏，正文、作者和标识为合成数据。首次启动测试进程曾因取 Chrome 的已清理进程环境而缺少 DISPLAY；已改为读取有效桌面服务环境，隔离 worker 正常启动。正式服务通过按机维护的 EnvironmentFile 配置桌面变量。

## 生产发布与故障修正（2026-11-17）

用户授权部署及 OTA 配置：每轮最多 2 条，三个英文关键词；已有 09:00 定时、推送群和其他平台配置保留。通过固定清单发布，未夹带其他模块。Bridge `/ready` 返回 22 个工具，经 ECS 的部署探针通过；客户端配置接口返回 Quora 页签、三个关键词和上限 2。

登录迁移初次失败是桌面环境问题：systemd 缺 D-Bus 会话地址，Chrome 无法解密原 profile 的 v11 Cookie，另存成 v10 匿名 Cookie。停止 Quora 后恢复原 profile、补齐桌面密钥环环境，原登录恢复；不复制日常浏览器、不改密码存储方式。失败副本保存在私有备份目录。

生产读取一条 540 字符完整正文（1.59 秒）后发生过后续 GraphQL HTTP 403。旧代码直接把所有 403 当作 risk，未记录 queryName，因此无法追溯该次具体拒绝原因，不能断定验证码或认定平台封禁。用户与程序均未看到可见验证码；保留暂停时仅复现同一详情一次，正文及 8 个后续接口全为 200。0.8.1 新增 `denied`：未确认原因的 403 仍保护整个会话，但不误报已出现验证码；明确 challenge 或 429 仍按 risk，401 按 login。拒绝记录保留时间、接口名、状态、操作、请求类别与是否在任务内，不记录请求变量、Cookie 或正文。

本次诊断、网页预取及人工页面操作使旧窗口达到 28/20，这属于本地容量保护。滚动预算改为 60/10 分钟，日预算仍 100，动作 25 秒／监控搜索 30 秒；预留由 3 改 8，按实际请求计费，用量全部保留。修复后台预算暂停覆盖登录／验证／拒绝暂停的错误，避免时间窗口释放后意外恢复。确认当前网页登录正常且没有新拒绝后，人工恢复 worker，并仅移除这一次旧 403 的两条 Quora 冷却；旧值存档，未清预算。

关键词实测：`Tesla FSD update` 近期结果为空，改用简短功能名称，由 OTA 业务筛选判定升级相关性。最终 ECS → 队列 → 隧道 → Python → Chrome 搜索 `Tesla FSD` 返回 10 条，1.776 秒。等待后续请求完成后无新拒绝、无暂停；三平台搜索／详情健康和冷却均正常，Quora 保留已用 54/100、当时滚动 16/60。完整生产模型报告和次日定时轮次不计作已验收，也未发送测试群卡。

离线最终覆盖：worker 96、Python 适配／健康／分发模型 46、旧社媒 55、Python 部署 3、ECS／Bridge／监控／告警及部署 117，共 317 项；前端正式构建通过。Ubuntu 备份在 `/home/zhang/.local/state/mediacrawler-quora-deploy-20261117/`，ECS 备份在 `/root/deploy-backups/quora-20261117/`；包含部署前代码、配置与状态，登录资料及抓取证据不入 Git。

## 发布与回退清单

1. 明确部署指令后，检查 Ubuntu／ECS／Bridge 在途任务和允许发布时段，先备份代码、三平台状态及 Quora 专用资料。生产 .env、CookieBridge、vault、数据库和用户定时配置不覆盖。
2. Quora `.env` 单独配置 `BROWSER_WORKER_TOKEN`、`BROWSER_NAS_PROXY_URL`、真实 DISPLAY/XAUTHORITY 及 `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus` 等，路径 `/etc/mediacrawler-browser-quora.env`、0600。与其它平台不共用 token。Chrome 全部退出后才能将已经验证的 Quora profile 迁入 `/var/lib/mediacrawler-browser/quora/profile`；保留 Quora state 中的用量，不清预算。不要复制日常 Chrome。
3. 先 DRY_RUN 比对。SignSrv 通过 `deploy-ubuntu.sh browser-quora` 发布独立单元；共享源码升级在同一维护窗口完成 DY/XHS worker 的兼容同步和健康确认，旧 signsrv 不重启。0.9.0 脚本会 enable 轻量 worker，开机不打开 Chrome；实际任务到来才启动对应专用浏览器。
4. Python 使用 `deploy-ubuntu.sh social`，已补齐 `routes/social.py` 与 `report/platform_adapter.py`，不能只复制 Quora 文件。配置 `SOCIAL_QUORA_ENABLED=1`、`BROWSER_QUORA_WORKER_TOKEN` 和与 worker 相同的 `SOCIAL_QUORA_NAS_PROXY`。先确认独立登录及操作健康，再启用。
5. ECS 通过 `tools/deploy-ecs.sh backend-quora` 固定八文件发布平台注册／OTA 默认词／卡片／队列及告警，前端按既有构建和 frontend 目标发布；`backend-browser` 仅包含其原窄范围及新依赖队列，不足以首次注册 Quora。部署检查已加入 `quora-browser-pace.json` 在途状态，data 继续排除。Bridge 通过 `tools/deploy-bridge.sh bridge` 同步工具和 persona。
6. 验收 `/social/health` 操作来源和预算、桥 `/ready`、ECS `/api/health/deep`；配置少量英文关键词，再做一条完整生产报告和分发稿验收。群发测试需另有明确发送指令。
7. 回退先关闭 `SOCIAL_QUORA_ENABLED`、清空或停用 Quora 关键词，保留内容库、profile、state 和已生成文件；源码按兼容组合恢复。不要用旧 state 覆盖新增请求成本。

## 2026-11-18 Obsidian 与分发生产核查

14:35 +08 只读核对内容库、NAS 实际文件与 frontmatter，确认 14:11 生成的两篇 Quora 来源报告已完成：

- 《特斯拉 Cybercab 智驾发布全解析》：飞书 `MABtwFqLWihhqckldB2cpclxnig`。
- 《特斯拉柏林扩建与 Cybercab 智驾解析》：飞书 `VeOtw5ZzDiNBCSkyH8oc5lG7nne`。

两篇 `reports.status=done`，Obsidian `.md` 和分发目录实际存在，`red/wechat/x` 均 done；三个渠道的稿件和公众号 HTML 已落盘。报告目录为 NAS vault `_PAFP/PROJECT-自动化洗稿/01 智驾/发布会/2026-11/`，分发目录为 `_PAFP/PERMANENT/02 智驾/发布会/2026-11/<报告名>/01 小红书、02 公众号、03 X`。这里记录的是生成分发稿，不代表已发布到外部平台。本次核查没有重跑报告、模型或分发，没有发送消息。

共用注册表包含 dy/xhs/zhihu/wb/reddit/quora 六类社媒来源，均有真实 Obsidian 归档和已完成分发产物；B 站、YouTube 也走相同归档和分发收尾。知乎另有两篇 11-17 历史稿件存在 pending 渠道，这是执行状态，不是缺少平台接入。

14:26 共享 worker 已升级至 0.9.3（抖音暂停传播修复）；Quora 搜索／正文实现保持本节前述 0.9.2 行为，原会话政策和预算保留。

14:39 复查新增《GTS.AI 视频标注服务能力解读》《自主武器条约可行性分析》两篇，Quora 累计 4 篇 Obsidian 笔记和三渠道稿件均实际存在，red/wechat/x 全部 done。当前六类社媒实际归档：dy 34、xhs 10、zhihu 43、wb 41、reddit 26、quora 4；B 站 543、YouTube 427。14:36 两条小红书新报告被已有 open_note 详情暂停拦截，未进入归档；不把已接入等同于每条任务成功。
