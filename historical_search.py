"""Bounded discovery from publisher-owned dated sitemap archives.

Archive periods select discovery pages only. Neither an archive's name nor its
lastmod field establishes an article's original publication date.
"""

from __future__ import annotations

from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError
from datetime import date, datetime
import re
import time
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import requests

ARCHIVE_SOURCES = (
    ('cafef.vn', 'https://cafef.vn/sitemap.xml'),
    ('vietnamplus.vn', 'https://www.vietnamplus.vn/sitemap.xml'),
)
ARCHIVE_MAX_BYTES = 8_000_000
ARCHIVE_SECONDS = 30
MAX_PAGES_PER_SOURCE = 8
MAX_INDEX_ENTRIES = 10_000
MAX_CANDIDATES_PER_PAGE = 100


def _tag(element):
    return element.tag.rsplit('}', 1)[-1]


def _xml(raw, expected):
    from public_search import PublicSourceError

    if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise PublicSourceError('invalid_archive')
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise PublicSourceError('invalid_archive') from None
    if _tag(root) != expected:
        raise PublicSourceError('invalid_archive')
    return root


def _location(node):
    return next(((child.text or '').strip() for child in node if _tag(child) == 'loc'), '')


def _same_publisher(value, domain):
    from research import canonical, domain_of

    if not isinstance(value, str) or urlsplit(value).scheme != 'https':
        raise ValueError('Archive links must use HTTPS.')
    url = canonical(value)
    if domain_of(url) != domain:
        raise ValueError('Archive links must remain on the selected publisher.')
    return url


def archive_period(url, domain):
    """Recognize real publisher date formats; lastmod is deliberately ignored."""
    path = urlsplit(url).path
    if domain == 'cafef.vn':
        match = re.fullmatch(r'/sitemaps/sitemaps-(\d{4})-(\d{1,2})-(\d{1,2})-(\d{1,2})\.xml', path)
        if match:
            year, month, first, last = map(int, match.groups())
            try:
                start, end = date(year, month, first), date(year, month, last)
                return (start, end) if start <= end else None
            except ValueError:
                return None
    elif domain == 'vietnamplus.vn':
        match = re.fullmatch(r'/sitemaps/news-(\d{4})-(\d{1,2})\.xml', path)
        if match:
            year, month = map(int, match.groups())
            try:
                return date(year, month, 1), date(year, month, monthrange(year, month)[1])
            except ValueError:
                return None
    return None


def _spread(values, limit):
    """Sample the whole requested interval rather than silently taking latest."""
    if len(values) <= limit:
        return values
    if limit == 1:
        return values[:1]
    return [values[(len(values) - 1) * index // (limit - 1)] for index in range(limit)]


def _read_index(source, start, end, deadline):
    from public_search import PublicSourceError, _request

    if time.monotonic() >= deadline:
        raise PublicSourceError('timeout')
    domain, url = source
    raw, _ = _request(url, deadline)
    root = _xml(raw, 'sitemapindex')
    pages = {}
    for index, node in enumerate(root):
        if index >= MAX_INDEX_ENTRIES:
            break
        try:
            child_url = _same_publisher(_location(node), domain)
        except ValueError:
            continue
        period = archive_period(child_url, domain)
        if period and period[0] <= end and period[1] >= start:
            pages[child_url] = (domain, child_url, *period)
    ordered = sorted(pages.values(), key=lambda row: (row[2], row[1]))
    return _spread(ordered, MAX_PAGES_PER_SOURCE), len(ordered), len(root) > MAX_INDEX_ENTRIES


def _slug_title(url):
    slug = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
    slug = re.sub(r'\.(?:chn|vnp|html?)$', '', slug, flags=re.IGNORECASE)
    slug = re.sub(r'(?:-post\d+|-\d{8,})$', '', slug)
    return slug.replace('-', ' ').replace('_', ' ').strip()[:400]


def _read_page(page, query, deadline):
    from public_search import PublicSourceError, _request, relevance_score

    if time.monotonic() >= deadline:
        raise PublicSourceError('timeout')
    domain, url, period_start, period_end = page
    raw, _ = _request(url, deadline, max_bytes=ARCHIVE_MAX_BYTES)
    root = _xml(raw, 'urlset')
    found = {}
    for node in root:
        try:
            article_url = _same_publisher(_location(node), domain)
        except ValueError:
            continue
        title = _slug_title(article_url)
        score, matches = relevance_score(query, title)
        if score <= 0:
            continue
        found.setdefault(
            article_url,
            {
                'url': article_url,
                'title': title,
                'summary': 'URL phát hiện từ kho lưu trữ; cần đối chiếu ngày đăng và nội dung tại bản gốc.',
                'provider_date_hint': None,
                'provider_score': round(min(score / 15, 1), 4),
                'discovery_provider': 'publisher_archive',
                'discovery_source': url,
                'discovery_matches': matches,
                'archive_period': [period_start.isoformat(), period_end.isoformat()],
                '_match_score': score,
            },
        )
    ordered = sorted(found.values(), key=lambda row: (-row['_match_score'], row['url']))
    return ordered[:MAX_CANDIDATES_PER_PAGE], len(found)


def _balanced(pages, limit):
    """Round-robin dated pages so one busy/latest partition cannot fill slots."""
    result, seen = [], set()
    rows = [items for _, items in sorted(pages, key=lambda pair: (pair[0][2], pair[0][1]))]
    offset = 0
    while len(result) < limit and any(offset < len(items) for items in rows):
        for items in rows:
            if offset < len(items) and items[offset]['url'] not in seen:
                result.append(items[offset])
                seen.add(items[offset]['url'])
                if len(result) == limit:
                    break
        offset += 1
    return result


def discover_historical(query, start, end, domains, max_results=20, deadline=None):
    """Return bounded dated-archive candidates, never publication verification."""
    from public_search import PublicSourceError, _failure
    from research import _allowed_host, _normalise_domains

    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 500 or '\x00' in query:
        raise ValueError('Từ khóa cần từ 2 đến 500 ký tự.')
    if (
        any(not isinstance(value, date) or isinstance(value, datetime) for value in (start, end))
        or start > end
    ):
        raise ValueError('Khoảng ngày không hợp lệ.')
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
        raise ValueError('Số kết quả phải là số nguyên dương.')
    selected = _normalise_domains(domains)
    sources = [source for source in ARCHIVE_SOURCES if _allowed_host(source[0], selected)]
    deadline = min(deadline or float('inf'), time.monotonic() + ARCHIVE_SECONDS)
    diagnostics = {
        'archive_providers_attempted': [source[1] for source in sources],
        'archive_providers_succeeded': [],
        'archive_failed_sources': [],
        'archive_pages_available': 0,
        'archive_pages_attempted': 0,
        'archive_pages_read': 0,
        'archive_matched_before_limit': 0,
        'archive_truncated': False,
        'archive_supported_domains': [source[0] for source in sources],
        'archive_coverage_note': (
            'Kho lưu trữ theo ngày hiện hỗ trợ CafeF và VietnamPlus, đọc có giới hạn; '
            'không phải toàn bộ kho của mọi nguồn. Ngày trong tên sitemap/lastmod không phải chứng cứ ngày đăng.'
        ),
        'warnings': [],
    }
    if not sources:
        diagnostics['warnings'].append(
            'Nguồn đã chọn chưa có bộ đọc kho lưu trữ theo ngày; RSS/mục tin chỉ bao phủ tin đang được công bố.'
        )
        return {'candidates': [], 'diagnostics': diagnostics}
    if deadline <= time.monotonic():
        diagnostics['archive_truncated'] = True
        diagnostics['warnings'].append('Đã hết thời gian đọc kho lưu trữ; không bắt đầu yêu cầu mới.')
        return {'candidates': [], 'diagnostics': diagnostics}
    pages, completed = [], []
    pool = ThreadPoolExecutor(max_workers=4)
    jobs = {pool.submit(_read_index, source, start, end, deadline): source for source in sources}
    try:
        for future in as_completed(jobs, timeout=max(0.01, deadline - time.monotonic())):
            source = jobs[future]
            try:
                chosen, available, index_capped = future.result()
                pages.extend(chosen)
                diagnostics['archive_pages_available'] += available
                diagnostics['archive_truncated'] |= index_capped or len(chosen) < available
            except (ValueError, OSError, requests.RequestException) as error:
                diagnostics['archive_failed_sources'].append(
                    _failure((source[0], 'archive', source[1]), error)
                )
    except TimeoutError:
        diagnostics['archive_truncated'] = True
    finally:
        for future, source in jobs.items():
            if not future.done():
                future.cancel()
                diagnostics['archive_failed_sources'].append(
                    _failure((source[0], 'archive', source[1]), PublicSourceError('timeout'))
                )
    diagnostics['archive_pages_attempted'] = len(pages)
    page_jobs = {pool.submit(_read_page, page, query, deadline): page for page in pages}
    try:
        for future in as_completed(page_jobs, timeout=max(0.01, deadline - time.monotonic())):
            page = page_jobs[future]
            try:
                items, matched = future.result()
                completed.append((page, items))
                diagnostics['archive_pages_read'] += 1
                diagnostics['archive_providers_succeeded'].append(page[1])
                diagnostics['archive_matched_before_limit'] += matched
                diagnostics['archive_truncated'] |= matched > len(items)
            except (ValueError, OSError, requests.RequestException) as error:
                diagnostics['archive_failed_sources'].append(_failure((page[0], 'archive', page[1]), error))
    except TimeoutError:
        diagnostics['archive_truncated'] = True
    finally:
        for future, page in page_jobs.items():
            if not future.done():
                future.cancel()
                diagnostics['archive_failed_sources'].append(
                    _failure((page[0], 'archive', page[1]), PublicSourceError('timeout'))
                )
        pool.shutdown(wait=False, cancel_futures=True)
    if diagnostics['archive_failed_sources']:
        diagnostics['warnings'].append(
            'Một phần kho lưu trữ chưa đọc được; vẫn giữ tin từ RSS và các kho đã đọc.'
        )
    if diagnostics['archive_truncated']:
        diagnostics['warnings'].append(
            'Khoảng ngày/kho lưu trữ vượt giới hạn lượt đọc; kết quả lịch sử chưa đầy đủ.'
        )
    candidates = _balanced(completed, min(max_results, 40))
    diagnostics['archive_candidate_count'] = len(candidates)
    diagnostics['archive_providers_succeeded'].sort()
    return {'candidates': candidates, 'diagnostics': diagnostics}
