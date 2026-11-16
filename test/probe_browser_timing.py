"""人工启动的三词真实实验；不改生产间隔、不重试、不清空预算、不发消息。

Ubuntu：PYTHONPATH=. .venv/bin/python test/probe_browser_timing.py --confirm-live
需可读 /etc/mediacrawler-browser.env；仅输出数量、时间和错误分类。
首个等待固定 10 秒，第二个等待从 10–90 秒随机抽取；等待从上一词完成算起。
"""
import argparse
import asyncio
import json
import random
import time
import uuid
import traceback
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from playwright.async_api import async_playwright

from browser_worker.douyin import decode_frames, matches, parse_response
from browser_worker.models import WorkerError

ROOT = Path('/var/lib/mediacrawler-browser/dy')
QUERIES = ['自动驾驶 新闻', '智驾 OTA 更新', '辅助驾驶 实测']


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


async def run():
    cfg = dotenv_values('/etc/mediacrawler-browser.env')
    headers = {'Authorization': 'Bearer ' + cfg['BROWSER_WORKER_TOKEN']}
    report = {'started_at': datetime.now(timezone.utc).isoformat(),
              'idle_gaps_s': [10, random.SystemRandom().randint(10, 90)], 'results': [], 'external_events': []}
    target = ROOT / ('timing-probe-' + uuid.uuid4().hex[:12] + '.json')
    success = False
    paused_by_probe = False
    observe_task = None
    sample = None
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8992/browser/v1',
                                 headers=headers, trust_env=False, timeout=65) as client:
        async def status():
            response = await client.get('/status')
            response.raise_for_status()
            return response.json()

        async def budget(required):
            state = await status()
            hits = json.loads((ROOT / 'state.json').read_text())['hits']
            recent = sum(t > time.time() - 600 for t in hits)
            if state['requests_today'] + required > state['daily_limit'] or recent + required > state['window_limit']:
                raise WorkerError('local_budget', '本地预算不足，停止实验')
            return state

        try:
            initial = await budget(12)
            if initial['busy'] or initial['paused'] or not initial['browser_open']:
                raise WorkerError('precondition', '实验要求已就绪且空闲的原专用会话')
            report['requests_before'] = initial['requests_today']
            emit({'event': 'plan', 'queries': QUERIES, **report})
            # 已有窗口的 open 只暂停自动任务，不重开窗口。观察端点在每词期间占用 busy。
            opened = (await client.post('/session/open', json={'platform': 'dy'})).json()
            if not opened.get('ok'):
                raise WorkerError(opened.get('kind', 'network'), '无法准备观察窗口')
            paused_by_probe = True
            async with async_playwright() as playwright:
                browser = await playwright.chromium.connect_over_cdp('http://127.0.0.1:8993')
                context = browser.contexts[0]
                page = context.pages[-1]
                cdp = await context.new_cdp_session(page)
                await cdp.send('Page.enable')
                def navigation(event):
                    scheme = urlsplit(event.get('url', '')).scheme
                    if scheme and scheme not in ('http', 'https', 'about', 'chrome'):
                        item = {'scheme': scheme, 'reason': event.get('reason'), 'disposition': event.get('disposition')}
                        report['external_events'].append(item)
                        emit({'event': 'external_protocol', **item})
                cdp.on('Page.frameRequestedNavigation', navigation)
                previous_start = None
                for index, query in enumerate(QUERIES):
                    if index:
                        gap = report['idle_gaps_s'][index - 1]
                        emit({'event': 'waiting', 'seconds': gap, 'next_query': query})
                        await asyncio.sleep(gap)
                    before = await budget(4)
                    if before['busy']:
                        raise WorkerError('precondition', '出现其它在途任务，停止实验')
                    started = time.monotonic()
                    sample = {'query': query, 'started_at': datetime.now(timezone.utc).isoformat(),
                              'start_gap_s': round(started - previous_start, 2) if previous_start else None}
                    previous_start = started
                    report['attempted_query'] = query
                    observe_task = asyncio.create_task(client.post('/session/observe', json={
                        'platform': 'dy', 'request_id': 'timing-' + uuid.uuid4().hex,
                        'query': query, 'publish_days': 7, 'limit': 20, 'confirmed': True}))
                    for _ in range(30):
                        if (await status())['busy']:
                            break
                        if observe_task.done():
                            raise WorkerError('observe', '未取得观察窗口')
                        await asyncio.sleep(0.1)
                    else:
                        raise WorkerError('observe', '观察窗口未就绪')

                    async with asyncio.timeout(45):
                        report['phase'] = 'navigate'
                        # 与生产 search_input 保持一致：已在精选页时复用当前页面。
                        if urlsplit(page.url).path.rstrip('/') != '/jingxuan':
                            await page.goto('https://www.douyin.com/jingxuan', wait_until='domcontentloaded', timeout=15000)
                        await page.wait_for_function("""() => {
                            const e=document.querySelector('input[data-e2e="searchbar-input"]');
                            return e && Object.keys(e).some(k=>k.startsWith('__reactProps$') && typeof e[k].onChange==='function');
                        }""", timeout=10000)
                        report['phase'] = 'fill'
                        await page.locator('input[data-e2e="searchbar-input"]').fill(query, timeout=5000)
                        report['phase'] = 'submit'
                        async with context.expect_event('response', predicate=lambda r: matches(r.url, query, 0), timeout=25000) as pending:
                            await page.get_by_role('button', name='搜索', exact=True).click(delay=100, timeout=5000)
                        response = await pending.value
                        sample['first_http_status'] = response.status
                        if response.status != 200:
                            raise WorkerError('risk' if response.status in (401, 403, 412, 429) else 'network', '首屏 HTTP 异常')
                        raw = await response.body()
                        sample['verify_check'] = any(
                            (frame.get('search_nil_info') or {}).get('search_nil_type') == 'verify_check'
                            for frame in decode_frames(raw))
                        first = parse_response(raw, 20)
                        if not first['data']:
                            raise WorkerError('empty', '首屏空结果，停止实验，不据此认定风控')
                        page = response.frame.page
                        await budget(2)
                        report['phase'] = 'filter'
                        await page.mouse.move(0, 0)
                        await page.get_by_text('筛选', exact=True).hover(timeout=5000)
                        await page.get_by_text('一周内', exact=True).wait_for(state='visible', timeout=5000)
                        await page.get_by_text('一周内', exact=True).click(timeout=5000)
                        response = await observe_task
                        observe_task = None
                        response.raise_for_status()
                        result = response.json()
                        if result.get('ok') is not True:
                            raise WorkerError(result.get('kind', 'network'), '筛选响应失败')
                        parsed = result['result']
                        if not parsed['data']:
                            raise WorkerError('empty', '筛选空结果，停止实验，不据此认定风控')
                    await asyncio.sleep(1)  # 等本屏网页预取记账；不增加请求或主动翻页
                    after = await budget(0)
                    sample.update(ok=True, first_count=len(first['data']), filtered_count=len(parsed['data']),
                                  took_s=round(time.monotonic() - started, 2),
                                  search_requests=after['requests_today'] - before['requests_today'])
                    report['results'].append(sample)
                    emit({'event': 'result', **sample})
                    if sample['search_requests'] > 4:
                        raise WorkerError('prefetch', '额外预取超出计划，停止实验')
            success = True
        except Exception as error:
            report['error'] = {'kind': getattr(error, 'kind', 'network'), 'type': type(error).__name__}
            if sample is not None and not sample.get('ok'):
                report['failed_attempt'] = {**sample, 'phase': report.get('phase')}
            report['error']['stack'] = [{'file': Path(f.filename).name, 'line': f.lineno, 'fn': f.name} for f in traceback.extract_tb(error.__traceback__)[-8:]]
            emit({'event': 'stopped', **report['error']})
        finally:
            if observe_task:
                observe_task.cancel()
                await asyncio.gather(observe_task, return_exceptions=True)
            if success and paused_by_probe:
                restored = (await client.post('/session/resume', json={'platform': 'dy', 'confirmed': True})).json()
                if not restored.get('ok'):
                    success = False
                    report['error'] = {'kind': 'restore', 'type': 'WorkerError'}
            final = await status()
            report.update(ok=success, requests_after=final['requests_today'], paused=final['paused'],
                          ended_at=datetime.now(timezone.utc).isoformat())
            with target.open('x') as file:
                import os
                os.fchmod(file.fileno(), 0o600)
                json.dump(report, file, ensure_ascii=False, indent=2)
            emit({'event': 'finished', 'report': str(target), **report})
    return success


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirm-live', action='store_true', required=True)
    parser.parse_args()
    raise SystemExit(0 if asyncio.run(run()) else 1)
