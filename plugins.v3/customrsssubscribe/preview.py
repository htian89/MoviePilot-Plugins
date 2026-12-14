"""Read-only projection of RSS entries using the subscription engine's rules."""
from datetime import datetime
from email.utils import parsedate_to_datetime

from .engine import _download_url, _http_url, _matches, _string, _words


def preview_source(payload):
    url = _string(payload.get('url', ''), 'RSS 地址', required=True)
    if not _http_url(url):
        raise ValueError('请输入有效的 HTTP 或 HTTPS 订阅地址')
    proxy = payload.get('proxy', False)
    if not isinstance(proxy, bool):
        raise ValueError('代理设置无效')
    use_site_ua = payload.get('use_site_ua', False)
    if not isinstance(use_site_ua, bool):
        raise ValueError('使用站点 UA 开关无效')
    return {
        'url': url, 'proxy': proxy, 'use_site_ua': use_site_ua,
        'whitelist': _words(payload.get('whitelist', []), '包含词'),
        'blacklist': _words(payload.get('blacklist', []), '排除词'),
    }


def _published_at(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            try:
                return parsedate_to_datetime(value).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
    return ''


def preview_entries(feed, entries):
    items = []
    total = matched = 0
    for entry in entries:
        title = entry.get('title') if isinstance(entry, dict) else None
        if not isinstance(title, str) or not title.strip():
            continue
        downloadable = bool(_download_url(entry))
        matches = downloadable and _matches(feed, entry)
        total += 1
        matched += int(matches)
        if len(items) < 50:
            size = entry.get('size')
            items.append({
                'title': title.strip(), 'size': size if type(size) is int and size > 0 else 0,
                'published_at': _published_at(entry.get('pubdate')),
                'matched': matches, 'downloadable': downloadable,
            })
    return {'items': items, 'total': total, 'matched': matched}
