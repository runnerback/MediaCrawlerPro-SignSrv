#!/usr/bin/env bash
# SignSrv 部署到 Ubuntu（2026-09-24）：rsync → ubuntu:/data/mediacrawler/MediaCrawlerPro-SignSrv，
#   uv 管理的 Python 3.12 建 .venv（requires-python >= 3.12；Ubuntu 系统 python 3.14 没有 ensurepip，/opt/python311 版本不够），
#   装依赖（Playwright 浏览器仅 SIGN_TYPE=playwright 时安装），装 / 更新 systemd 单元 signsrv，重启，探活 /signsrv/pong。
#   bash deploy-ubuntu.sh            # UB 默认 ssh 别名 ubuntu
# 前置：Ubuntu 上 .env 按机维护（APP_PORT=8991、playwright_headless=true），不在 rsync 范围。
# 消费方：同机 serve.py（SIGN_SRV_URL=http://127.0.0.1:8991）；mac 的 main.py / serve.py 用 http://zhang-legion-y9000p-irx9.local:8991。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
UB=${UB:-ubuntu}
DIR=/data/mediacrawler/MediaCrawlerPro-SignSrv
if [[ "${1:-}" == "office-egress" ]]; then
  args=(-azc --relative --delay-updates --itemize-changes --omit-dir-times)
  [[ "${DRY_RUN:-0}" != 1 ]] || args+=(-n)
  (cd "$ROOT" && rsync "${args[@]}" browser_worker/{models,__main__,manual}.py "$UB:$DIR/")
  exit 0
fi


# 部署记录回写后只同步文档，不为更新记录重启已经验收的浏览器。
if [[ "${1:-}" == "docs" ]]; then
  DOC_ARGS=(-azc)
  [[ "${DRY_RUN:-0}" == "1" ]] && DOC_ARGS+=(--dry-run --itemize-changes)
  rsync "${DOC_ARGS[@]}" "${ROOT}/CLAUDE.md" "${ROOT}/deploy-ubuntu.sh" "${UB}:${DIR}/"
  rsync "${DOC_ARGS[@]}" "${ROOT}/docs/browser-worker.md" "${ROOT}/docs/xhs-browser.md" "${ROOT}/docs/browser-operation-framework.md" "${ROOT}/docs/quora-browser.md" "${ROOT}/docs/browser-lifecycle.md" "${UB}:${DIR}/docs/"
  exit 0
fi

# 独立浏览器服务仅同步自己的代码，不触碰 signsrv 进程、依赖或 .env。
if [[ "${1:-}" == "browser-worker" || "${1:-}" == "browser-xhs" || "${1:-}" == "browser-quora" || "${1:-}" == "browser-manual" || "${1:-}" == "browser-observe" ]]; then
  UNIT=mediacrawler-browser
  [[ "$1" == "browser-xhs" ]] && UNIT=mediacrawler-browser-xhs
  [[ "$1" == "browser-quora" ]] && UNIT=mediacrawler-browser-quora
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    rsync -azcn --delete --itemize-changes --exclude=__pycache__ "${ROOT}/browser_worker/" "${UB}:${DIR}/browser_worker/"
    rsync -azcn --itemize-changes "${ROOT}/deploy/ubuntu/${UNIT}.service" "${UB}:${DIR}/deploy/ubuntu/"
    rsync -azcn --itemize-changes "${ROOT}/CLAUDE.md" "${ROOT}/deploy-ubuntu.sh" "${UB}:${DIR}/"
    rsync -azcn --itemize-changes "${ROOT}/docs/browser-worker.md" "${ROOT}/docs/xhs-browser.md" "${ROOT}/docs/browser-operation-framework.md" "${ROOT}/docs/quora-browser.md" "${ROOT}/docs/browser-lifecycle.md" "${UB}:${DIR}/docs/"
    exit 0
  fi
  # 两种模式共用原专用 profile；不抢占对方窗口或日常 Chrome。
  OTHER=${UNIT}-manual
  [[ "$1" == "browser-manual" || "$1" == "browser-observe" ]] && OTHER=mediacrawler-browser
  ssh "${UB}" "if systemctl is-active --quiet ${OTHER}; then echo '${OTHER} 仍在运行，请先结束当前对照'; exit 1; fi"
  ssh "${UB}" "mkdir -p ${DIR}/browser_worker ${DIR}/deploy/ubuntu"
  rsync -az --delete --exclude=__pycache__ "${ROOT}/browser_worker/" "${UB}:${DIR}/browser_worker/"
  rsync -az "${ROOT}/deploy/ubuntu/${UNIT}.service" "${UB}:${DIR}/deploy/ubuntu/"
  rsync -az "${ROOT}/CLAUDE.md" "${ROOT}/deploy-ubuntu.sh" "${UB}:${DIR}/"
  rsync -az "${ROOT}/docs/browser-worker.md" "${ROOT}/docs/xhs-browser.md" "${ROOT}/docs/browser-operation-framework.md" "${ROOT}/docs/quora-browser.md" "${ROOT}/docs/browser-lifecycle.md" "${UB}:${DIR}/docs/"
  if [[ "$1" == "browser-manual" || "$1" == "browser-observe" ]]; then
    INSPECT=false
    [[ "$1" == "browser-observe" ]] && INSPECT=true
    ssh "${UB}" bash -s -- "$INSPECT" <<'MANUAL'
set -euo pipefail
test -f /etc/mediacrawler-browser.env
CHROME_ARGS=()
[[ "$1" == "true" ]] && CHROME_ARGS+=(--inspect)
sudo -n systemd-run --unit=mediacrawler-browser-manual --collect \
  --property=User=zhang --property=WorkingDirectory=/data/mediacrawler/MediaCrawlerPro-SignSrv \
  --property=EnvironmentFile=/etc/mediacrawler-browser.env --property=UMask=0077 \
  --property=KillMode=mixed --property=TimeoutStopSec=20 --property=Restart=no \
  /data/mediacrawler/MediaCrawlerPro-SignSrv/.venv/bin/python -m browser_worker.manual "${CHROME_ARGS[@]}"
systemctl is-active mediacrawler-browser-manual
MANUAL
    exit 0
  fi
  ssh "${UB}" bash -s -- "$UNIT" <<'BROWSER'
set -euo pipefail
cd /data/mediacrawler/MediaCrawlerPro-SignSrv
UNIT=$1
test -f "/etc/${UNIT}.env" || { echo "缺 /etc/${UNIT}.env：先配置 token 和桌面环境"; exit 1; }
.venv/bin/python -c 'import playwright, tornado, pydantic'
sudo -n cp "deploy/ubuntu/${UNIT}.service" "/etc/systemd/system/${UNIT}.service"
sudo -n systemctl daemon-reload
# 开机只启动轻量 worker；Chrome 由检索 / 浏览器详情任务按需启动。
sudo -n systemctl enable "$UNIT"
sudo -n systemctl restart "$UNIT"
systemctl is-active "$UNIT"
BROWSER
  exit 0
fi
[[ $# -eq 0 ]] || { echo '用法: bash deploy-ubuntu.sh [browser-worker|browser-xhs|browser-quora|browser-manual|browser-observe|docs]'; exit 2; }

echo "==> rsync → ${UB}:${DIR}（排除 venv / .venv / .env / __pycache__ / logs / dump.rdb）"
ssh "${UB}" "mkdir -p ${DIR}"
rsync -az --delete \
  --exclude=venv --exclude=.venv --exclude='venvSignSrv' --exclude='.env*' --exclude=__pycache__ --exclude='*.pyc' \
  --exclude=logs --exclude=.git --exclude=.pytest_cache --exclude=.idea --exclude=dump.rdb --exclude='*.log' --exclude=browser_data \
  "${ROOT}/" "${UB}:${DIR}/"

ssh "${UB}" bash -s <<'UBEOF'
set -e
cd /data/mediacrawler/MediaCrawlerPro-SignSrv
[ -f .env ] || { echo "缺 .env：先放到 /data/mediacrawler/MediaCrawlerPro-SignSrv/.env（APP_PORT=8991）再部署"; exit 1; }
UV=$HOME/.local/bin/uv
[ -x .venv/bin/python ] || "$UV" venv --python 3.12 -q .venv
"$UV" pip install -q --python .venv/bin/python -r requirements.txt
# 浏览器只在 SIGN_TYPE=playwright 时需要（javascript 模式启动不开浏览器，签名走 PyExecJS + node）。
# 注意：Playwright 1.42 的 install-deps 清单在 Ubuntu 26.04 上找不到 libasound2（已改名 libasound2t64），
# 真要用 playwright 模式得手动 apt 装依赖，不在本脚本范围。
if grep -qE '^SIGN_TYPE=playwright' .env; then
  .venv/bin/playwright install chromium >/tmp/signsrv-playwright.log 2>&1 || { tail -5 /tmp/signsrv-playwright.log; exit 1; }
else
  echo "  SIGN_TYPE=javascript：跳过 Playwright 浏览器安装"
fi
mkdir -p logs
if ! cmp -s deploy/ubuntu/signsrv.service /etc/systemd/system/signsrv.service; then
  sudo -n cp deploy/ubuntu/signsrv.service /etc/systemd/system/signsrv.service && sudo -n systemctl daemon-reload && sudo -n systemctl enable -q signsrv
fi
sudo -n systemctl restart signsrv
for i in $(seq 1 30); do curl -s -m 2 http://127.0.0.1:8991/signsrv/pong >/dev/null 2>&1 && break; sleep 1; done
echo "  signsrv: $(systemctl is-active signsrv)   python: $(.venv/bin/python --version)   node: $(node --version)"
printf "  /signsrv/pong: "; curl -s -m 5 http://127.0.0.1:8991/signsrv/pong; echo
UBEOF
echo "==> 本机经主机名探活（mac 侧 main.py / serve.py 用这个地址）"
curl -s -m 6 http://zhang-legion-y9000p-irx9.local:8991/signsrv/pong || echo "FAIL：本机解析不到 zhang-legion-y9000p-irx9.local"
echo
echo "完成"
