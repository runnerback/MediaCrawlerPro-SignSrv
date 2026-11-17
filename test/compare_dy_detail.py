"""离线比较人工受控采样记录，不请求平台；python test/compare_dy_detail.py samples.json。"""
import json
import statistics
import sys


def compare(rows):
    result = {"decision": "manual_review_required", "risk_seen": any(r.get("kind") in ("login", "risk", "session") for r in rows), "backends": {}, "pairs": []}
    for backend in ("legacy", "browser"):
        group = [r for r in rows if r["backend"] == backend]
        ok = [r for r in group if r.get("ok")]
        times = [r['elapsed_ms'] for r in group if isinstance(r.get('elapsed_ms'), (int, float))]
        delta = [r['rss_after_kib'] - r['rss_before_kib'] for r in group if isinstance(r.get('rss_after_kib'), int) and isinstance(r.get('rss_before_kib'), int)]
        result['backends'][backend] = {'samples': len(group), 'success_rate': len(ok) / len(group) if group else None,
            'median_elapsed_ms': statistics.median(times) if times else None,
            'median_rss_delta_kib': statistics.median(delta) if delta else None,
            'text_present': sum(bool(r.get('content', {}).get('title')) for r in ok),
            'video_url_present': sum(bool(r.get('content', {}).get('video_url')) for r in ok),
            'av_verified': sum(r.get('media_probe', {}).get('video') is True and r.get('media_probe', {}).get('audio') is True for r in ok)}
    by_id = {}
    for row in rows:
        by_id.setdefault(row['content_id'], {})[row['backend']] = row
    for content_id, pair in by_id.items():
        if all(pair.get(b, {}).get('ok') for b in ('legacy', 'browser')):
            result['pairs'].append({'content_id': content_id, 'text_equal': pair['legacy']['content'].get('title') == pair['browser']['content'].get('title')})
    return result


if __name__ == '__main__':
    print(json.dumps(compare(json.load(open(sys.argv[1], encoding='utf-8'))), ensure_ascii=False, indent=2))
