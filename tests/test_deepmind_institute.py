"""DeepMind Institute essays listing structure, pagination, dates and outage behavior."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_feeds import feeds, ROOT

SOURCE = next(
    s for s in json.loads((ROOT / 'feeds/sources.json').read_text())
    if s['id'] == 'deepmind-institute'
)
PAGE1 = (ROOT / 'tests/fixtures/deepmind-institute-page1.html').read_text()
PAGE2 = (ROOT / 'tests/fixtures/deepmind-institute-page2.html').read_text()
PAGE2_URL = 'https://institute.deepmind.com/essays/page/2/'


def multi_page_fetch(page1=PAGE1, page2=PAGE2):
    pages = {
        SOURCE['source_url']: page1,
        PAGE2_URL: page2,
    }
    calls = []

    def fetch(url):
        calls.append(url)
        return pages[url]

    return fetch, calls


class DeepMindInstituteTests(unittest.TestCase):
    def test_parses_paginated_essays_dates_and_categories(self):
        fetch, calls = multi_page_fetch()
        items = feeds.collect(SOURCE, fetch)
        self.assertEqual(calls, [SOURCE['source_url'], PAGE2_URL])
        self.assertEqual(len(items), 3)
        self.assertEqual(
            [item.title for item in items],
            [
                'What comes after AGI?',
                'Consider the agent: Pity, persuasion and selection in an emerging AI ecology',
                'A framework for frontier AI and the dawning of a new age',
            ],
        )
        self.assertEqual(
            [item.url for item in items],
            [
                'https://institute.deepmind.com/essays/what-comes-after-agi/',
                'https://institute.deepmind.com/essays/consider-the-agent/',
                'https://institute.deepmind.com/essays/a-framework-for-frontier-ai-and-the-dawning-of-a-new-age/',
            ],
        )
        self.assertEqual(
            [item.published for item in items],
            [
                datetime(2026, 11, 19, tzinfo=timezone.utc),
                datetime(2026, 11, 4, tzinfo=timezone.utc),
                datetime(2026, 7, 14, tzinfo=timezone.utc),
            ],
        )
        self.assertEqual(
            [item.categories for item in items],
            [
                ('AI development',),
                ('Ethics, philosophy and society',),
                ('Policy and governance',),
            ],
        )

    def test_malformed_listing_and_invalid_pagination_fail(self):
        cases = [
            '<html><body>No essays</body></html>',
            PAGE1.replace('datetime="2026-11-19"', ''),
            PAGE1.replace('datetime="2026-11-19"', 'datetime="Nov 19, 2026"'),
            PAGE1.replace('href="/essays/page/2/"', 'href="https://example.com/essays/page/2/"'),
            PAGE1.replace('href="/essays/page/2/"', 'href="/essays/what-comes-after-agi/"'),
            PAGE1.replace('href="/essays/page/2/"', 'href="/essays/"'),
        ]
        for html in cases:
            with self.subTest(case=html[:60]), self.assertRaises(ValueError):
                feeds.collect(SOURCE, lambda url, body=html: body)

    def test_rendered_feed_uses_essay_url_as_guid_and_round_trips(self):
        fetch, _ = multi_page_fetch()
        items = feeds.collect(SOURCE, fetch)
        data = feeds.render(
            SOURCE, items, 'https://shkku.github.io', datetime(2026, 12, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(feeds.read_items(data), items)
        root = feeds.ET.fromstring(data)
        self.assertEqual(root.findtext('channel/title'), 'DeepMind Institute essays feed')
        self.assertEqual(
            root.findtext('channel/item/guid'),
            'https://institute.deepmind.com/essays/what-comes-after-agi/',
        )
        self.assertEqual(root.find('channel/item/guid').get('isPermaLink'), 'true')
        self.assertEqual(
            root.find(f'channel/{{{feeds.ATOM}}}link').get('href'),
            'https://shkku.github.io/feeds/deepmind-institute.xml',
        )

    def test_identical_poll_is_byte_stable(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(feeds, 'ROOT', Path(directory)):
            cache = Path(directory) / 'cache'
            fetch, _ = multi_page_fetch()
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, fetch)
            path = Path(directory) / 'static/feeds/deepmind-institute.xml'
            before = path.read_bytes()
            fetch2, _ = multi_page_fetch()
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, fetch2)
            self.assertEqual(path.read_bytes(), before)

    def test_failed_second_page_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(feeds, 'ROOT', Path(directory)):
            cache = Path(directory) / 'cache'
            fetch, _ = multi_page_fetch()
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, fetch)
            path = Path(directory) / 'static/feeds/deepmind-institute.xml'
            before = path.read_bytes()

            def broken_page2(url):
                if url == PAGE2_URL:
                    raise TimeoutError('page 2 timed out')
                return PAGE1

            status = feeds.update(SOURCE, 'https://shkku.github.io', cache, True, broken_page2)
            self.assertEqual(status['status'], 'stale')
            self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
