"""After42 listing structure, article citation dates and outage behavior."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_feeds import feeds, ROOT

SOURCE = next(s for s in json.loads((ROOT / 'feeds/sources.json').read_text()) if s['id'] == 'after42-research')
LISTING = (ROOT / 'tests/fixtures/after42-listing.html').read_text()
ARTICLE = (ROOT / 'tests/fixtures/after42-article.html').read_text()
ARTICLE_URL = 'https://after42.org/research/can-ai-propose-interesting-research-questions/'


def article_fetch(listing=LISTING, article=ARTICLE):
    calls = []
    def fetch(url):
        calls.append(url)
        return article if url == ARTICLE_URL else listing
    return fetch, calls


class After42Tests(unittest.TestCase):
    def test_brand_free_title_and_article_citation_date(self):
        fetch, calls = article_fetch()
        items = feeds.collect(SOURCE, fetch)
        self.assertEqual(calls, [SOURCE['source_url'], ARTICLE_URL])
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.title, 'Can AI Propose Interesting Research Questions?')
        self.assertEqual(item.url, ARTICLE_URL)
        self.assertEqual(item.published, datetime(2026, 10, 24, tzinfo=timezone.utc))
        self.assertEqual(item.categories, ('Research',))

    def test_missing_listing_or_article_date_fails(self):
        for listing, article in (
            ('<html><body>No posts</body></html>', ARTICLE),
            (LISTING, ARTICLE.replace('<meta name="citation_publication_date" content="2026/10/24">', '')),
        ):
            fetch, _ = article_fetch(listing, article)
            with self.subTest(listing=listing[:40]), self.assertRaises(ValueError):
                feeds.collect(SOURCE, fetch)

    def test_optional_pagination_follows_same_host_next_links(self):
        source = dict(SOURCE, selectors={**SOURCE['selectors'], 'next': 'a.next'})

        def listing_page(title, href, next_href=None):
            page = ('<div class="post-list"><div class="post-item"><h3>'
                    f'<a href="{href}"><span class="brand-wordmark">'
                    f'<span class="sr-only">After42</span></span>: {title}</a>'
                    '</h3></div></div>')
            return page + (f'<a class="next" href="{next_href}">Next</a>' if next_href else '')

        pages = {
            source['source_url']: listing_page('First', 'first/', '?page=2'),
            source['source_url'] + '?page=2': listing_page('Second', 'second/'),
        }
        def fetch(url):
            return pages.get(url, ARTICLE)
        items = feeds.collect(source, fetch)
        self.assertEqual({item.title for item in items}, {'First', 'Second'})
        self.assertEqual({item.url for item in items}, {
            'https://after42.org/research/first/',
            'https://after42.org/research/second/',
        })

    def test_rendered_feed_is_valid_and_uses_article_url_as_guid(self):
        fetch, _ = article_fetch()
        items = feeds.collect(SOURCE, fetch)
        data = feeds.render(SOURCE, items, 'https://shkku.github.io', datetime(2026, 11, 5, tzinfo=timezone.utc))
        self.assertEqual(feeds.read_items(data), items)
        root = feeds.ET.fromstring(data)
        self.assertEqual(root.findtext('channel/title'), 'After42 research feed')
        self.assertEqual(root.findtext('channel/item/guid'), ARTICLE_URL)
        self.assertEqual(root.find('channel/item/guid').get('isPermaLink'), 'true')
        self.assertEqual(root.find(f'channel/{{{feeds.ATOM}}}link').get('href'),
                         'https://shkku.github.io/feeds/after42-research.xml')

    def test_broken_article_page_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(feeds, 'ROOT', Path(directory)):
            cache = Path(directory) / 'cache'
            fetch, _ = article_fetch()
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, fetch)
            path = Path(directory) / 'static/feeds/after42-research.xml'
            before = path.read_bytes()
            broken, _ = article_fetch(article='<html><head></head></html>')
            status = feeds.update(SOURCE, 'https://shkku.github.io', cache, True, broken)
            self.assertEqual(status['status'], 'stale')
            self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
