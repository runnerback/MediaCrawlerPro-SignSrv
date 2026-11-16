# 专用浏览器搜索执行服务

- **文档版本**：v1.2；更新时间：2026-11-16。
- **程序 / 协议版本**：0.2.0 / `/browser/v1`；抖音适配版本：`dy-web-search-20261116.1`。
- **状态**：用户于 2026-11-16 明确暂停任务。`mediacrawler-browser` 已停止（inactive/dead），无自动重试；登录 profile 和代码保留。Python 接入及服务端 NAS 改动尚未部署，生产搜索没有切换。恢复须等待用户指令。

## 范围和调用关系

用户于 2026-11-16 同意 Ubuntu 专用常驻浏览器、首次登录和偶发人工验证。新增 `browser_worker/` 与无状态签名服务同仓库、不同进程；不改变 `SIGN_TYPE`、旧 `/signsrv/*`、CLI 或 CookieBridge。

资源服务 `social/douyin.search` → 可选 `browser_search` → 回环 8992 浏览器执行服务 → 专用 Chrome 网页搜索 / 筛选 → 捕获网页自动签名的响应。Python 保留排队、缓存、发布时间过滤、结果标准化与内容库。详情读取暂走原链路。

当前只实现抖音首屏，筛选档位为不限 / 一天 / 一周 / 半年，不自动翻页、不执行任意 URL / JS、不注入桌面 CookieBridge 的 cookies。小红书继续禁用，后续独立实现适配，不复用抖音协议。

## TODO 与验收

- [x] 核对线上负载：5 栏目每天 09:00；抖音 9 词，小红书预留 6 词；问答不排队，监控排队。
- [x] 独立进程、回环鉴权、专用 profile、进程互斥、暂停状态和预算持久化。
- [x] 抖音 stream / JSON 解析；拒绝截断、未完成流、未知增量操作；去重并只返回必要字段。
- [x] 服务端可选通道，默认 `legacy`；不改 CLI 与其它平台。
- [x] 离线验证：worker 27 项、服务适配 / NAS 10 项、原社媒回归 55 项通过。
- [x] 历史真实响应离线核对：普通首屏 10 条、筛选首屏 10 条、后页 9 条；自动签名失败样本正确判 risk。后页仅验证解析器，不启用翻页。
- [x] Ubuntu 隔离服务与专用浏览器启动，用户完成首次登录。
- [ ] 网页真实首屏、筛选控件及日期过滤验收。
- [ ] 完成真实筛选与恢复验收；取消和预算持久化已离线验证，短期代理租约已移除。
- [ ] 依据实测调整浏览器实际请求预算和队列时限，再小流量试运行。
- [ ] 部署 Python 可选通道并切换；观察完整每日轮次后验收生产链路。
- [ ] 小红书适配、单独验证后启用；按需求增加有预算的分页。

## 会话与预算约束

默认每个搜索工作流至少间隔 25 秒；首屏与筛选可能各发一次搜索请求。实际搜索接口请求单独计费：12 次 / 10 分钟、40 次 / 北京时间自然日，失败也计数。**这些是阶段验证的保守上限，不是已验证的安全频率，也不保证当前 9 词筛选监控能在原时限内跑完**。生产切换前必须解决这个容量门槛，不应为了通过测试直接放大预算。

任务主体上限 38 秒，失败现场检查最多额外 2 秒，Python HTTP 41 秒，业务搜索 45 秒；无重试、无旧签名回退。断开取消任务并关闭浏览器，同一 request_id 一天内不重复执行。`status` 不启动浏览器，不探测平台。risk / login / parse 以及浏览器超时均暂停，重启不会自动清除暂停。

用户最新决定（2026-11-16）：专用浏览器固定使用 NAS `http://10.167.18.100:7899`，必须经 NAS 出网。0.2.0 已移除快代理提取、租约和客户端代理注入；`BROWSER_NAS_PROXY_URL` 缺失则拒绝启动，不回退直连。Python 本地新增 `SOCIAL_DY_NAS_PROXY`，用于服务端抖音旧 HTTP 读取、登录探测及短链，CLI 不变；该 Python 改动尚未部署。

`resume` 需要人工已完成登录 / 验证，检查 session cookie 仅用于挡住明显未登录，会话是否有效仍由真实响应证明。不要自动调用 resume 来消除风控暂停。

## 部署、配置与同步

- 服务：`mediacrawler-browser`；入口：`python -m browser_worker`；仅 `127.0.0.1:8992`。
- profile / 状态：`/var/lib/mediacrawler-browser/dy/`，目录 0700，状态 0600；目录互斥锁防两个实例打开同一 profile。不得同步回 mac、入库或备份到代码仓库。
- 配置：`/etc/mediacrawler-browser.env`，0600；token 至少 32 位。示例见 `deploy/ubuntu/browser-worker.env.example`。`DISPLAY` / `XAUTHORITY` 必须取当前 Ubuntu 登录桌面，桌面重新登录后路径可能变化。
- `bash deploy-ubuntu.sh browser-worker` 仅同步 worker 和自己的 unit，重启自己的服务；不安装新依赖、不重启 signsrv / mediacrawler-srv、不 enable 开机启动。执行前确认 worker `busy=false`。
- 普通 SignSrv 部署新增排除 `browser_data`；专用 profile 在仓库外，因此 `rsync --delete` 不会删除登录态。环境配置仍按机维护。
- 本轮沿用现有 Playwright 1.42 和系统 Chrome；系统浏览器升级后需回归，不能把适配版本等同浏览器版本。

本机运维命令（先由管理员将 env 文件加载进命令环境，勿在终端输出 token）：

```bash
cd /data/mediacrawler/MediaCrawlerPro-SignSrv
.venv/bin/python -m browser_worker.control status
.venv/bin/python -m browser_worker.control open
# 人工在专用 Chrome 登录 / 验证完毕后：
.venv/bin/python -m browser_worker.control resume
.venv/bin/python -m browser_worker.control probe --query '智驾 发布会' --days 7
```

`open/probe/observe` 均不再请求快代理，出口固定由服务端 `BROWSER_NAS_PROXY_URL` 配置。`observe` 为人工对照的 60 秒监听窗口，结束后保持暂停；不自动求解验证码。

生产接入待验收后在 Python `.env` 配 `SOCIAL_DY_SEARCH_BACKEND=browser` 和相同 `BROWSER_WORKER_TOKEN`。回滚切回 `legacy` 并重启资源服务；当前未切换，不需要回滚现有生产服务。浏览器服务可单独 `systemctl stop mediacrawler-browser`，保留 profile。

## 2026-11-16 实施记录

- Ubuntu Chrome `157.0.8103.78`，Playwright 沿用 `1.42.0`；专用服务已启动且未设开机自启。
- 用户确认完成首次登录；session cookie 检查通过，未把登录有效与签名成功混为一谈。
- 直接跳普通 / 精选搜索结果 URL 两次都未捕获预期接口；用户观察到结果页。改成精选首页 `input[data-e2e="searchbar-input"]` 填写并 Enter 提交，在整个 context 捕获响应以兼容新标签。
- 搜索框流程仍在 `submit_search` 阶段超时。记录到热搜列表 HTTP 200，没有目标 general search stream / single 响应；同时出现静态资源域名的文档响应，不能单凭域名断言验证码。已停止继续搜索，等待人工页面观察确认。
- 为可见验证码保留窗口的处理已完成离线验证，未求解验证。当前真实搜索与筛选验收未通过，不切生产。
- `signsrv` 启动时间仍为 2026-11-05 18:31:32 +08，`mediacrawler-srv` 仍为 2026-11-13 18:39:13 +08；均未重启。Python 接入代码只在 Ubuntu 临时测试目录运行。

### 再次验证与网络方案复核

用户在再次验证时反馈页面正常、无验证框。worker 失败现场记录的专用页仍非搜索页，输入框值不匹配关键词，无结果链接；目标搜索请求没有被观察到。已增加页面结构诊断、超时保留窗口，以及等待 React 输入事件绑定后再填写。后一次停在 `wait_search_input`，不能记作登录风控或证明快代理导致故障。代码与 worker 22 项测试通过，真实验收仍未通过。

用户提出专用浏览器取消快代理。2026-11-16 只读核实：Chrome 仍有快代理参数；Ubuntu 桌面 HTTP / HTTPS / SOCKS 代理均为 NAS `10.167.18.100:7899`，mihomo-tun 运行中，其配置 `MATCH,NAS`。因此去掉 Chrome 显式快代理后仍可能经 NAS，尚未核实 NAS 对抖音的最终公网出口及其稳定性。

**下一步建议，尚未切换**：专用浏览器使用 Ubuntu 日常网络，取消短效快代理依赖，保留 profile、限频和人工验证；对照验证页面初始化、首屏与筛选。CLI 和原 HTTP 采集继续使用原代理配置。不要为了此验证改整机 TUN、NAS 路由或全局代理。此项方案复核期间已停止继续自动搜索。

### 暂停快照（2026-11-16）

- 用户判断可能由“快代理切 NAS 导致出口 IP 变化”和“短时间多次检索”触发搜索限制，要求暂停、稍后再试。这些是待验证假设，不是已证实的根因。
- NAS 模式下目标搜索流可返回 HTTP 200；自动搜索、人工搜索以及用户重新登录后的单次验证，均收到 `search_nil_info.search_nil_type=verify_check`、空结果。人工页面提示网络问题，没有可见验证入口。首屏与筛选的成功验收尚未完成。
- 已修复两项本地问题：LF / CRLF 分块及连续 JSON 的解析；暂停时误拦热搜、输入建议导致页面初始化异常。其它暂停搜索与翻页限制保留，辅助请求另计数。
- 确认用户暂停后已执行 `systemctl stop mediacrawler-browser`。没有设置延时恢复或自动重试。
- 旧生产 `signsrv` 和 `mediacrawler-srv` 启动时间未变化；服务端抖音全面取消快代理的代码已准备并离线验证，但尚未部署，不能报告为生产已全部取消。
- 恢复时先核对平台限制是否解除，再做一次有间隔的正常人工基线；不要直接恢复整轮关键词搜索，也不要把“等待一段时间”当作平台已经解封。
