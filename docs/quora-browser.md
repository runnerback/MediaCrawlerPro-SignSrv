# Quora 浏览器与资讯流水线

- 文档版本：v1.0；更新时间：2026-11-17。
- 实现：worker 0.8.0，协议仍为 `/browser/v1`；Python 指引 v2.36，ECS v3.774。
- 发布状态：代码与隔离验证完成，**尚未生产部署**。生产抖音／小红书保持 0.7.0。开发清单见 [工作区接入清单](../../docs/quora-integration.md)。

## 已选方案与范围

固定 NAS → 独立系统 Chrome → 网页自身 SSR 数据。原生搜索和详情已通过小样，不引入 Serper，不重放 Quora 内部 GraphQL、不增加签名算法，也不接 CookieBridge。用户已在 Quora 专用 profile 完成首次启动及登录。CLI 不变。

`QuoraSession` 复用会话互斥、请求台账、操作暂停和协议弹窗防护。HTTP worker 回环 **8996**，Chrome CDP 回环 **8997**；与 DY 8992/8993、XHS 8994/8995 分开。

- 搜索：普通浏览器导航实际网页搜索 URL；一周内使用网页 `time=week`，一天范围再按正文来源日期收紧；更长范围从相关性首屏按日期过滤。只解析 `searchConnection` 的具体回答和文章，问题集合、个人主页等不当作正文。当前仅首屏，不承诺穷尽召回。
- 详情：单条 `/问题/answer/作者`、`/profile/作者/文章` 或 Space 文章链接；只解析该页面根查询 `answer` / `post`，核对规范 URL 和访问权限，不从推荐内容或搜索预览拼正文。
- 数据：真实 `aid` / `pid` 构成 `answer-…` / `article-…`，问题 ID 另外保存；微秒 `creationTime` 是发布时间，`updatedTime` 单列。日期缺失为空，严格近期过滤排除，不补当天。文本按 sections/spans 解析，配图只收官方 CDN，最多 20 张；评论、嵌入视频下载与发布回 Quora 不在首期范围。
- 权限：`viewerHasAccess` 必须为 true；付费／访问受限为 `restricted`，删除或不可见为 `unavailable`，不使用截断预览生成报告。

## 故障、节奏与预算

搜索解析故障只暂停 search；详情解析故障只暂停 read。登录失效、平台验证、Chrome 断开保护整个会话，不自动换通道／出口。内容自身 `restricted/unavailable` 不暂停其他公开内容。真实测试发现 NAS 未登录页面返回 **403 + Sign in to continue**，已优先识别为 login，而不是仅凭 403 推断风控。网页登录检查读 `ansFrontendGlobals.settings.isLoggedIn`，不发额外平台登录 API。

初始容量为 **20 次／滚动 10 分钟、100 次／+08 自然日**；网页内容 document 与 GraphQL 请求计入，搜索建议、已识别引导查询单列，静态资源和图片下载排除。首次普通 Chrome 探针在台账接入前，不能把后续台账当作当天全部探针流量；隔离 worker 验证开始后保留所有 hits。

监控跨栏目共用 Quora 独立 FIFO，最小搜索间隔 **30 秒**；浏览器动作间隔 **25 秒**。这些是初始运行约束，不是风控安全阈值。每次搜索／详情预留 3 次内容请求，最终按实际观察记账。问答不排队；报告与监控预读可等待最多 60 秒，再执行最多 38 秒。ECS Quora 搜索和详情关闭断线重发。

## 流水线接点

Python `social/quora.py` 负责规范化，统一经 `base.run`；`SOCIAL_QUORA_ENABLED=0` 默认关闭。Quora 注册到 global/both、URL 识别、健康、内容库和 `SocialAdapter`。报告将完整正文写 `source.txt`、图片存 `report/screenshots`，`source.json` 保留来源身份、作者、时间、正文完整性及图片成功／预期数量。配图经 `SOCIAL_QUORA_NAS_PROXY` 固定 NAS 下载。

ECS `platforms.js` 注册，关键词最多 5 个、默认推送上限 1 条、预读正文；已有栏目新增 Quora 关键词为空，不自动改变生产任务。来源卡片统一在 `cards/sources.js`，问答桥工具、market 提示及 persona 加入 Quora。报告排版、中文报告流程、Obsidian 与 red/wechat/x 分发复用现有图文实现。Obsidian 插件不需要新增平台采集逻辑。

## 验证记录与限制

2026-11-17，Ubuntu 专用 Chrome、固定 NAS、用户完成登录后：

- 原生搜索和 Past week 筛选通过；单条回答正文 **2,510 字符**，来源创建日期为 2018-08-20，正确保留旧日期。
- 隔离 worker 0.8.0 真实文章读取：**1,701 字符＋1 张配图**，约 **1.8 秒**；该动作观察到 3 次内容请求。
- Python 新适配 → 回环 worker → Chrome：`self driving car experience` 返回 **10 条近一周内容，3.44 秒**；`Tesla FSD` 返回 **10 条近一周内容，1.07 秒**。长查询 `Tesla FSD owner experience` 当次为空，不能推断平台没有相关内容。
- Python 详情经 worker、原图下载与 source 文件落盘通过，**1/1 配图**成功；含动作间隔等待约 22.4 秒，内容库规范标识为 `quora-article-…`。临时输出不写生产 PG／vault。
- 离线覆盖 URL 边界、日期未知、稳定身份、回答与文章解析、访问受限、详情不混用搜索预览、故障隔离、预算、30 秒调度、断线不重发、任务制备失败终止、报告排版、Obsidian 及三渠道产物。模型调用使用桩；没有向群发测试卡，也未宣称完成生产模型报告验收。

最终回归：worker 92 项；Python 适配、操作健康、浏览器与分发模型 45 项，既有社媒回归 55 项，Python 部署 3 项；ECS／Bridge／监控／告警 110 项，部署与同步排除项 5 项，合计 310 项通过。前端 `tsc -b`、部署脚本语法和改动空白检查通过。缺 worker 凭证和本机断连均保持专用浏览器来源及真实故障类别，不提示同步 CookieBridge。

收尾已停止隔离 worker 及其 Quora Chrome，8996/8997 已关闭；profile 和 state 保留。停止前 search/read 健康、无暂停、无在途任务；保留 16 次预算内请求及 16 次辅助请求。DY/XHS 生产 worker、资源服务和旧签名服务仍 active，启动时间分别维持 15:58:43、15:58:36、15:59:42（2026-11-17 +08）及 2026-11-05 18:31:32，本次未重启。

证据与专用登录资料在 Ubuntu 私有目录 `/home/zhang/.local/state/mediacrawler-quora-poc-20261117/`，不随代码同步；Git 中 fixture 根据真实结构脱敏，正文、作者和标识为合成数据。首次启动测试进程曾因取 Chrome 的已清理进程环境而缺少 DISPLAY；已改为读取有效桌面服务环境，隔离 worker 正常启动。正式服务通过按机维护的 EnvironmentFile 配置桌面变量。

## 发布与回退清单

1. 明确部署指令后，检查 Ubuntu／ECS／Bridge 在途任务和允许发布时段，先备份代码、三平台状态及 Quora 专用资料。生产 .env、CookieBridge、vault、数据库和用户定时配置不覆盖。
2. Quora `.env` 单独配置 `BROWSER_WORKER_TOKEN`、`BROWSER_NAS_PROXY_URL`、真实 DISPLAY/XAUTHORITY 等，路径 `/etc/mediacrawler-browser-quora.env`、0600。与其它平台不共用 token。Chrome 全部退出后才能将已经验证的 Quora profile 迁入 `/var/lib/mediacrawler-browser/quora/profile`；保留 Quora state 中的用量，不清预算。不要复制日常 Chrome。
3. 先 DRY_RUN 比对。SignSrv 通过 `deploy-ubuntu.sh browser-quora` 发布独立单元；共享源码升级在同一维护窗口完成 DY/XHS worker 的兼容同步和健康确认，旧 signsrv 不重启。脚本不自动 enable 新单元，验收后再设置常驻启动。
4. Python 使用 `deploy-ubuntu.sh social`，已补齐 `routes/social.py` 与 `report/platform_adapter.py`，不能只复制 Quora 文件。配置 `SOCIAL_QUORA_ENABLED=1`、`BROWSER_QUORA_WORKER_TOKEN` 和与 worker 相同的 `SOCIAL_QUORA_NAS_PROXY`。先确认独立登录及操作健康，再启用。
5. ECS 通过 `tools/deploy-ecs.sh backend` 完整发布本次平台注册／卡片／队列改动，前端按既有构建和 frontend 目标发布；`backend-browser` 仅包含其原窄范围及新依赖队列，不足以首次注册 Quora。部署检查已加入 `quora-browser-pace.json` 在途状态，data 继续排除。Bridge 通过 `tools/deploy-bridge.sh bridge` 同步工具和 persona。
6. 验收 `/social/health` 操作来源和预算、桥 `/ready`、ECS `/api/health/deep`；配置少量英文关键词，再做一条完整生产报告和分发稿验收。群发测试需另有明确发送指令。
7. 回退先关闭 `SOCIAL_QUORA_ENABLED`、清空或停用 Quora 关键词，保留内容库、profile、state 和已生成文件；源码按兼容组合恢复。不要用旧 state 覆盖新增请求成本。
