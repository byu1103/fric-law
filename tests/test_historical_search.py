"""Historical discovery stays bounded and never proves publication by sitemap."""

from datetime import date
import time
import unittest
from unittest.mock import Mock, patch

import historical_search as history
import public_search


def index_xml(*rows):
    return (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + ''.join(
            f'<sitemap><loc>{url}</loc><lastmod>{modified}</lastmod></sitemap>' for url, modified in rows
        )
        + '</sitemapindex>'
    ).encode()


def articles_xml(*urls):
    return (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + ''.join(f'<url><loc>{url}</loc><lastmod>2026-12-03</lastmod></url>' for url in urls)
        + '</urlset>'
    ).encode()


class HistoricalSearchTests(unittest.TestCase):
    start, end = date(2026, 11, 4), date(2026, 12, 3)
    cafe_page = 'https://cafef.vn/sitemaps/sitemaps-2026-11-16-20.xml'
    plus_page = 'https://vietnamplus.vn/sitemaps/news-2026-11.xml'
    cafe_article = 'https://cafef.vn/trung-quoc-dau-tu-nha-may-viet-nam-18826111910073784.chn'

    def run_history(self, responses, *, domains=None, limit=20):
        calls = []

        def read(url, deadline, **kwargs):
            calls.append((url, kwargs))
            value = responses[url]
            if isinstance(value, Exception):
                raise value
            return value, url

        with patch('public_search._request', side_effect=read):
            result = history.discover_historical(
                'đầu tư Trung Quốc', self.start, self.end, domains or ['cafef.vn'], limit
            )
        return result, calls

    def test_month_finds_old_article_and_sitemap_lastmod_never_becomes_publication(self):
        responses = {
            'https://cafef.vn/sitemap.xml': index_xml((self.cafe_page, '2026-12-03')),
            self.cafe_page: articles_xml(self.cafe_article),
        }
        result, calls = self.run_history(responses)
        hit = result['candidates'][0]
        self.assertEqual(hit['url'], self.cafe_article)
        self.assertEqual(hit['archive_period'], ['2026-11-16', '2026-11-20'])
        self.assertIsNone(hit['provider_date_hint'])
        self.assertNotIn('date_verified', hit)
        self.assertNotIn('published', hit)
        self.assertEqual(hit['discovery_provider'], 'publisher_archive')
        self.assertEqual(dict(calls)[self.cafe_page], {'max_bytes': 8_000_000})

    def test_selects_archive_period_not_recent_lastmod_of_old_month(self):
        old = 'https://vietnamplus.vn/sitemaps/news-2020-11.xml'
        december = 'https://vietnamplus.vn/sitemaps/news-2026-12.xml'
        responses = {
            'https://www.vietnamplus.vn/sitemap.xml': index_xml(
                (old, '2026-12-03'), (self.plus_page, '2026-12-02'), (december, '2026-12-03')
            ),
            self.plus_page: articles_xml('https://vietnamplus.vn/trung-quoc-dau-tu-nha-may-post1234567.vnp'),
            december: articles_xml(),
        }
        result, calls = self.run_history(responses, domains=['vietnamplus.vn'])
        self.assertEqual(result['diagnostics']['archive_pages_attempted'], 2)
        self.assertNotIn(old, [url for url, _ in calls])
        self.assertEqual(result['candidates'][0]['archive_period'], ['2026-11-01', '2026-11-30'])

    def test_unselected_domains_are_not_contacted(self):
        with patch('public_search._request') as read:
            result = history.discover_historical('đầu tư Trung Quốc', self.start, self.end, ['vnexpress.net'])
        read.assert_not_called()
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['diagnostics']['archive_supported_domains'], [])
        self.assertTrue(result['diagnostics']['warnings'])

    def test_injected_private_cross_publisher_and_downgrade_children_are_not_fetched(self):
        responses = {
            'https://cafef.vn/sitemap.xml': index_xml(
                ('https://127.0.0.1/sitemaps/sitemaps-2026-11-1-5.xml', ''),
                ('https://localhost/sitemaps/sitemaps-2026-11-1-5.xml', ''),
                ('https://vietnamplus.vn/sitemaps/news-2026-11.xml', ''),
                ('http://cafef.vn/sitemaps/sitemaps-2026-11-1-5.xml', ''),
                ('https://user:password@cafef.vn/sitemaps/sitemaps-2026-11-1-5.xml', ''),
                (self.cafe_page, ''),
            ),
            self.cafe_page: articles_xml(
                'https://127.0.0.1/trung-quoc-dau-tu.html',
                'https://cafef.vn.evil.invalid/trung-quoc-dau-tu.html',
                self.cafe_article,
            ),
        }
        result, calls = self.run_history(responses)
        self.assertEqual(len(calls), 2)
        self.assertEqual([hit['url'] for hit in result['candidates']], [self.cafe_article])

    def test_entities_and_html_error_shells_are_rejected(self):
        for payload in (
            b'<!DOCTYPE urlset [<!ENTITY x "example">]><urlset>&x;</urlset>',
            b'<html><body>Not found act function sitemap_month</body></html>',
            b'not XML',
        ):
            with self.subTest(payload=payload[:20]):
                result, _ = self.run_history({'https://cafef.vn/sitemap.xml': payload})
                self.assertEqual(result['candidates'], [])
                failure = result['diagnostics']['archive_failed_sources'][0]
                self.assertEqual(failure['reason'], 'invalid_archive')
                self.assertNotIn('act function', failure['message'])

    def test_pages_are_capped_and_spread_over_requested_interval(self):
        pages = [f'https://cafef.vn/sitemaps/sitemaps-2026-11-{day}-{day}.xml' for day in range(4, 30)]
        responses = {'https://cafef.vn/sitemap.xml': index_xml(*[(url, '') for url in pages])}
        responses.update({url: articles_xml() for url in pages})
        result, calls = self.run_history(responses)
        fetched = [url for url, _ in calls if url != 'https://cafef.vn/sitemap.xml']
        self.assertEqual(len(fetched), history.MAX_PAGES_PER_SOURCE)
        self.assertIn(pages[0], fetched)
        self.assertIn(pages[-1], fetched)
        self.assertTrue(result['diagnostics']['archive_truncated'])
        self.assertEqual(result['diagnostics']['archive_pages_available'], 26)

    def test_partial_publisher_failure_keeps_other_archive_candidates(self):
        responses = {
            'https://cafef.vn/sitemap.xml': index_xml((self.cafe_page, '')),
            self.cafe_page: articles_xml(self.cafe_article),
            'https://www.vietnamplus.vn/sitemap.xml': public_search.PublicSourceError('access_blocked', 403),
        }
        result, _ = self.run_history(responses, domains=['cafef.vn', 'vietnamplus.vn'])
        self.assertEqual(len(result['candidates']), 1)
        self.assertEqual(result['diagnostics']['archive_pages_read'], 1)
        self.assertEqual(result['diagnostics']['archive_failed_sources'][0]['status_code'], 403)

    def test_candidate_round_robin_keeps_earlier_partition(self):
        early = ('cafef.vn', 'https://cafef.vn/early', date(2026, 11, 1), date(2026, 11, 5))
        late = ('cafef.vn', 'https://cafef.vn/late', date(2026, 11, 26), date(2026, 11, 30))
        result = history._balanced(
            [
                (late, [{'url': f'https://cafef.vn/late-{i}'} for i in range(20)]),
                (early, [{'url': 'https://cafef.vn/early-1'}]),
            ],
            3,
        )
        self.assertEqual(result[0]['url'], 'https://cafef.vn/early-1')
        self.assertEqual(len(result), 3)

    def test_archive_period_validation_ignores_undated_or_impossible_files(self):
        for value, domain in (
            ('https://cafef.vn/google-news-sitemap.xml', 'cafef.vn'),
            ('https://cafef.vn/sitemaps/sitemaps-2026-2-26-31.xml', 'cafef.vn'),
            ('https://vietnamplus.vn/sitemaps/news-2026-13.xml', 'vietnamplus.vn'),
            ('https://vietnamplus.vn/sitemaps/categories.xml', 'vietnamplus.vn'),
        ):
            self.assertIsNone(history.archive_period(value, domain))

    def test_archive_oversize_fails_safely_and_does_not_drop_other_pages(self):
        second = 'https://cafef.vn/sitemaps/sitemaps-2026-11-21-25.xml'
        responses = {
            'https://cafef.vn/sitemap.xml': index_xml((self.cafe_page, ''), (second, '')),
            self.cafe_page: public_search.PublicSourceError('oversized'),
            second: articles_xml(self.cafe_article),
        }
        result, _ = self.run_history(responses)
        self.assertEqual(len(result['candidates']), 1)
        self.assertEqual(result['diagnostics']['archive_failed_sources'][0]['reason'], 'oversized')

    def test_public_month_merges_archive_and_latest_rss_without_latest_starvation(self):
        rss = ('cafef.vn', 'rss', 'https://cafef.vn/vi-mo-dau-tu.rss')
        latest = [
            {
                'url': f'https://cafef.vn/trung-quoc-dau-tu-viet-nam-moi-{i}.chn',
                'title': 'Trung Quốc đầu tư Việt Nam mới',
                'provider_date_hint': '2026-12-03',
            }
            for i in range(20)
        ]
        archive = {
            'candidates': [
                {
                    'url': self.cafe_article,
                    'title': 'Trung Quốc đầu tư nhà máy Việt Nam',
                    'provider_score': 0.7,
                    'discovery_provider': 'publisher_archive',
                    'provider_date_hint': None,
                    '_match_score': 10.7,
                }
            ],
            'diagnostics': {
                'archive_pages_read': 1,
                'archive_coverage_note': 'Archive coverage',
                'warnings': [],
            },
        }
        with (
            patch('public_search.PUBLIC_SOURCES', (rss,)),
            patch('public_search._read_source', return_value=(rss, latest)),
            patch('historical_search.discover_historical', return_value=archive) as historical,
        ):
            result = public_search.discover_public('đầu tư Trung Quốc', self.start, self.end, ['cafef.vn'], 4)
        self.assertEqual(historical.call_count, 1)
        self.assertEqual(len(result['candidates']), 4)
        self.assertIn(self.cafe_article, [hit['url'] for hit in result['candidates']])
        self.assertEqual(result['diagnostics']['archive_pages_read'], 1)
        self.assertFalse(any('_match_score' in hit for hit in result['candidates']))

    def test_default_seven_days_never_calls_history_and_failed_history_keeps_rss(self):
        rss = ('cafef.vn', 'rss', 'https://cafef.vn/vi-mo-dau-tu.rss')
        entries = [{'url': self.cafe_article, 'title': 'Trung Quốc đầu tư Việt Nam'}]
        with (
            patch('research.today_vn', return_value=self.end),
            patch('public_search.PUBLIC_SOURCES', (rss,)),
            patch('public_search._read_source', return_value=(rss, entries)),
            patch(
                'historical_search.discover_historical', side_effect=OSError('internal detail')
            ) as historical,
        ):
            recent = public_search.discover_public(
                'đầu tư Trung Quốc', date(2026, 11, 27), self.end, ['cafef.vn']
            )
            historical.assert_not_called()
            month = public_search.discover_public('đầu tư Trung Quốc', self.start, self.end, ['cafef.vn'])
        self.assertEqual(len(recent['candidates']), 1)
        self.assertEqual(len(month['candidates']), 1)
        self.assertTrue(any('Kho lưu trữ chưa hoàn tất' in note for note in month['diagnostics']['warnings']))
        self.assertFalse(any('internal detail' in note for note in month['diagnostics']['warnings']))

    def test_archive_request_cap_and_redirect_dns_guards_use_existing_transport(self):
        response = Mock(status_code=200, is_redirect=False, is_permanent_redirect=False)
        response.iter_content.return_value = [b'1234', b'5678']
        with (
            patch('research._assert_public_dns') as dns,
            patch('public_search.requests.get', return_value=response) as get,
        ):
            with self.assertRaises(public_search.PublicSourceError) as error:
                public_search._request('https://cafef.vn/sitemap.xml', time.monotonic() + 10, max_bytes=7)
        self.assertEqual(error.exception.reason, 'oversized')
        dns.assert_called_once_with('cafef.vn')
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        self.assertNotEqual(get.call_args.kwargs.get('verify'), False)
        response.close.assert_called_once()

    def test_expired_global_deadline_never_starts_network_or_dns_checks(self):
        with patch('public_search._request') as read:
            result = history.discover_historical(
                'đầu tư Trung Quốc', self.start, self.end, ['cafef.vn'], deadline=time.monotonic() - 1
            )
        read.assert_not_called()
        self.assertEqual(result['candidates'], [])
        self.assertTrue(result['diagnostics']['archive_truncated'])

    def test_month_pipeline_verifies_original_old_article_instead_of_sitemap_lastmod(self):
        import research

        rss = ('cafef.vn', 'rss', 'https://cafef.vn/vi-mo-dau-tu.rss')
        responses = {
            'https://cafef.vn/sitemap.xml': index_xml((self.cafe_page, '2026-12-03')),
            self.cafe_page: articles_xml(self.cafe_article),
        }

        def read(url, deadline, **kwargs):
            return responses[url], url

        with (
            patch('public_search.PUBLIC_SOURCES', (rss,)),
            patch('public_search._read_source', return_value=(rss, [])),
            patch('public_search._request', side_effect=read),
            patch(
                'research.fetch_evidence',
                return_value={
                    'title': 'Trung Quốc đầu tư nhà máy Việt Nam',
                    'published': '2026-11-19',
                    'date_verified': True,
                    'date_evidence': {'date': '2026-11-19', 'selector': 'meta:datePublished'},
                    'text': 'Synthetic original article evidence. ' * 20,
                },
            ),
        ):
            result = research.search_news(
                'đầu tư Trung Quốc', self.start, self.end, ['cafef.vn'], provider='public'
            )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['published'], '2026-11-19')
        self.assertEqual(result[0]['date_status'], 'in_range')
        self.assertTrue(result[0]['date_verified'])


if __name__ == '__main__':
    unittest.main()
