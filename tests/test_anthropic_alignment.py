"""Anthropic Alignment Science Blog listing structure, dates and outage behavior."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_feeds import feeds, ROOT

SOURCE = next(
    s for s in json.loads((ROOT / 'feeds/sources.json').read_text())
    if s['id'] == 'anthropic-alignment'
)
FIXTURE = (ROOT / 'tests/fixtures/anthropic-alignment.html').read_text()


class AnthropicAlignmentTests(unittest.TestCase):
    def test_parses_notes_papers_external_links_and_month_dates(self):
        items = feeds.collect(SOURCE, lambda url: FIXTURE)
        self.assertEqual(len(items), 3)
        self.assertEqual(
            [item.title for item in items],
            [
                'Helpful, Honest, and Harmless Robots',
                'Training a Misaligned Reward Seeker',
                'Discovering Language Model Behaviors with Model-Written Evaluations',
            ],
        )
        self.assertEqual(
            [item.url for item in items],
            [
                'https://alignment.anthropic.com/2026/hhh-robots/',
                'https://alignment.anthropic.com/2026/reward-seeker/',
                'https://www.anthropic.com/research/discovering-language-model-behaviors-with-model-written-evaluations',
            ],
        )
        self.assertEqual(
            [item.published for item in items],
            [
                datetime(2026, 12, 1, tzinfo=timezone.utc),
                datetime(2026, 8, 1, tzinfo=timezone.utc),
                datetime(2022, 12, 1, tzinfo=timezone.utc),
            ],
        )
        self.assertEqual([item.categories for item in items], [('Note',), ('Paper',), ('Paper',)])
        self.assertFalse(any('anthropic.com/alignment' in item.url for item in items))

    def test_malformed_listing_fails(self):
        cases = [
            '<html><body>No toc</body></html>',
            '<div class="toc"><a class="note" href="2026/x/"><h3>Before Date</h3></a></div>',
            '<div class="toc"><div class="date">Soon</div><a class="note" href="2026/x/"><h3>Bad Date</h3></a></div>',
            '<div class="toc"><div class="date">December 2026</div><a class="note" href="2026/x/">No h3</a></div>',
            '<div class="toc"><div class="date">December 2026</div></div>',
        ]
        for html in cases:
            with self.subTest(html=html[:45]), self.assertRaises(ValueError):
                feeds.collect(SOURCE, lambda url, body=html: body)

    def test_rendered_feed_uses_article_url_as_guid_and_round_trips(self):
        items = feeds.collect(SOURCE, lambda url: FIXTURE)
        data = feeds.render(
            SOURCE, items, 'https://shkku.github.io', datetime(2026, 12, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(feeds.read_items(data), items)
        root = feeds.ET.fromstring(data)
        self.assertEqual(root.findtext('channel/title'), 'Anthropic Alignment Science Blog feed')
        self.assertEqual(
            root.findtext('channel/item/guid'),
            'https://alignment.anthropic.com/2026/hhh-robots/',
        )
        self.assertEqual(root.find('channel/item/guid').get('isPermaLink'), 'true')
        self.assertEqual(
            root.find(f'channel/{{{feeds.ATOM}}}link').get('href'),
            'https://shkku.github.io/feeds/anthropic-alignment.xml',
        )

    def test_identical_poll_is_byte_stable(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(feeds, 'ROOT', Path(directory)):
            cache = Path(directory) / 'cache'
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, lambda url: FIXTURE)
            path = Path(directory) / 'static/feeds/anthropic-alignment.xml'
            before = path.read_bytes()
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, lambda url: FIXTURE)
            self.assertEqual(path.read_bytes(), before)

    def test_broken_listing_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(feeds, 'ROOT', Path(directory)):
            cache = Path(directory) / 'cache'
            feeds.update(SOURCE, 'https://shkku.github.io', cache, False, lambda url: FIXTURE)
            path = Path(directory) / 'static/feeds/anthropic-alignment.xml'
            before = path.read_bytes()
            status = feeds.update(
                SOURCE, 'https://shkku.github.io', cache, True, lambda url: '<html></html>'
            )
            self.assertEqual(status['status'], 'stale')
            self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
