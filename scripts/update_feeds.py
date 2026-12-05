#!/usr/bin/env python3
"""Build independent RSS feeds from public HTML and API listings; see feeds/README.md."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
from uuid import UUID
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("atom", ATOM)
USER_AGENT = "HomemadeRSS/1.0 (+https://shkku.github.io/feeds/)"


@dataclass(frozen=True)
class Item:
    title: str
    url: str
    published: datetime | None
    categories: tuple[str, ...] = ()
    guid: str | None = None


def http_url(url: str, *, keep_fragment=False) -> str:
    url = url if keep_fragment else urldefrag(url)[0]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Not an HTTP(S) URL: {url}")
    return url


def item_key(item: Item) -> str:
    return item.guid or item.url


def item_sort_key(item: Item):
    # Undated archived entries can still be ordered by their year category.
    year = next((int(c) for c in item.categories if re.fullmatch(r"\d{4}", c)), 1)
    return item.published or datetime(year, 1, 1, tzinfo=timezone.utc), item_key(item)


def fetch_document(url: str, media_type: str, method="GET", payload=None) -> str:
    for attempt in range(3):
        try:
            headers = {"User-Agent": USER_AGENT, "Accept": media_type}
            body = None
            if payload is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(payload).encode("utf-8")
            request = Request(http_url(url), data=body, headers=headers, method=method)
            with urlopen(request, timeout=30) as response:
                if not any(t.strip() in response.headers.get("Content-Type", "")
                           for t in media_type.split(",")):
                    raise ValueError(f"Expected {media_type} from {url}")
                return response.read().decode("utf-8")
        except (HTTPError, URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def fetch(url: str) -> str:
    return fetch_document(url, "text/html")


def fetch_json(url: str, method="GET", payload=None):
    return json.loads(fetch_document(url, "application/json", method, payload))


def fetch_rss(url: str) -> str:
    return fetch_document(url, "application/rss+xml, application/xml, text/xml")


def collect_rss(source: dict, fetch_page=fetch_rss) -> list[Item]:
    items = read_items(fetch_page(source["rss_url"]))
    category = source.get("required_category")
    if category:
        items = [item for item in items if category.casefold() in
                 {c.strip().casefold() for c in item.categories}]
    if not items or any(item.published is None for item in items):
        raise ValueError("Publisher RSS has no complete dated entries in the requested category")
    unique: dict[str, Item] = {}
    for item in items:
        key = item_key(item)
        if key in unique and unique[key] != item:
            raise ValueError(f"Conflicting publisher RSS identity: {key}")
        unique[key] = item
    return sorted(unique.values(), key=item_sort_key, reverse=True)


def collect_html(source: dict, fetch_page=fetch) -> list[Item]:
    """Treat missing cards, bad dates and incomplete pagination as errors."""
    selectors = source["selectors"]
    current = http_url(source["source_url"])
    origin = urlsplit(current)
    seen_pages: set[str] = set()
    items: dict[str, Item] = {}
    for _ in range(50):
        if current in seen_pages:
            raise ValueError(f"Pagination loop at {current}")
        seen_pages.add(current)
        soup = BeautifulSoup(fetch_page(current), "html.parser")
        cards = soup.select(selectors["item"])
        if not cards:
            raise ValueError(f"No research cards at {current}; check selectors")
        for card in cards:
            title = card.select_one(selectors["title"])
            date = card.select_one(selectors["date"])
            link = card.select_one(selectors["link"])
            if not title or not date or not link or not link.get("href"):
                raise ValueError(f"Incomplete research card at {current}")
            title_text = " ".join(title.get_text(" ", strip=True).split())
            if not title_text:
                raise ValueError(f"Empty research title at {current}")
            date_attr = source.get("date_attr")
            date_text = (
                (date.get(date_attr) or "").strip()
                if date_attr else date.get_text(" ", strip=True)
            )
            published = datetime.strptime(
                date_text, source["date_format"]
            ).replace(tzinfo=timezone.utc)
            url = http_url(urljoin(current, link["href"]))
            categories = tuple(dict.fromkeys(
                tag.get_text(" ", strip=True)
                for tag in card.select(selectors.get("category", ":not(*)"))
                if tag.get_text(" ", strip=True)
            ))
            item = Item(title_text, url, published, categories)
            if url in items and items[url] != item:
                raise ValueError(f"Conflicting duplicate article: {url}")
            items[url] = item
        next_link = soup.select_one(selectors["next"]) if selectors.get("next") else None
        if not next_link:
            return sorted(items.values(), key=lambda i: (i.published, i.url), reverse=True)
        if not next_link.get("href"):
            raise ValueError("Pagination link has no href")
        current = http_url(urljoin(current, next_link["href"]))
        parts = urlsplit(current)
        next_path_pattern = source.get("next_path_pattern")
        same_origin = (parts.scheme, parts.netloc) == (origin.scheme, origin.netloc)
        valid_path = (
            bool(re.fullmatch(next_path_pattern, parts.path))
            if next_path_pattern else parts.path == origin.path
        )
        if not same_origin or not valid_path:
            raise ValueError(f"Pagination left the source listing: {current}")
    raise ValueError("Pagination exceeded 50 pages")


def collect_after42(source: dict, fetch_page=fetch) -> list[Item]:
    """After42's listing omits dates; read each article's citation metadata."""
    selectors = source["selectors"]
    current = http_url(source["source_url"])
    origin = urlsplit(current)
    seen_pages: set[str] = set()
    items: dict[str, Item] = {}
    article_dates: dict[str, datetime] = {}
    for _ in range(50):
        if current in seen_pages:
            raise ValueError(f"Pagination loop at {current}")
        seen_pages.add(current)
        soup = BeautifulSoup(fetch_page(current), "html.parser")
        cards = soup.select(selectors["item"])
        if not cards:
            raise ValueError(f"No After42 research cards at {current}; check selectors")
        for card in cards:
            title_node = card.select_one(selectors["title"])
            link = card.select_one(selectors["link"])
            if title_node is None or link is None or not link.get("href"):
                raise ValueError(f"Incomplete After42 research card at {current}")
            for brand in title_node.select(".brand-wordmark"):
                brand.decompose()
            title = re.sub(r"^[:\s]+", "", title_node.get_text(" ", strip=True))
            if not title:
                raise ValueError(f"Empty After42 research title at {current}")
            url = http_url(urljoin(current, link["href"]))
            if url not in article_dates:
                article = BeautifulSoup(fetch_page(url), "html.parser")
                date_meta = source.get("date_meta", "citation_publication_date")
                date_node = article.select_one(f'meta[name="{date_meta}"]')
                if date_node is None or not date_node.get("content"):
                    raise ValueError(f"After42 article has no publication date: {url}")
                article_dates[url] = datetime.strptime(
                    date_node["content"].strip(), source.get("date_format", "%Y/%m/%d")
                ).replace(tzinfo=timezone.utc)
            item = Item(title, url, article_dates[url],
                        (source["category"],) if source.get("category") else ())
            if url in items and items[url] != item:
                raise ValueError(f"Conflicting After42 research entry: {url}")
            items[url] = item
        next_link = soup.select_one(selectors["next"]) if selectors.get("next") else None
        if not next_link:
            return sorted(items.values(), key=item_sort_key, reverse=True)
        if not next_link.get("href"):
            raise ValueError("Pagination link has no href")
        current = http_url(urljoin(current, next_link["href"]))
        parts = urlsplit(current)
        if (parts.scheme, parts.netloc, parts.path) != (origin.scheme, origin.netloc, origin.path):
            raise ValueError(f"Pagination left the source listing: {current}")
    raise ValueError("Pagination exceeded 50 pages")


def collect_pattern(source: dict, request_json=fetch_json, now=None) -> list[Item]:
    """Pattern's public articles and curated Complexity/AI+Science papers."""
    page_size = source.get("articles_page_size", 50)
    lookback = source.get("papers_lookback_days", 90)
    if not isinstance(page_size, int) or not 1 <= page_size <= 50:
        raise ValueError("Pattern article page size must be 1..50")
    if not isinstance(lookback, int) or not 1 <= lookback <= 365:
        raise ValueError("Pattern paper lookback must be 1..365 days")
    origin = "https://pattern.swarma.org"
    api = "https://api.swarma.org/api"
    items: dict[str, Item] = {}
    expected_total = None
    last_page = None
    for page in range(1, 51):
        response = request_json(
            f"{api}/index/learn_paths?serious=0&substr_len=140&page={page}&per_page={page_size}"
        )
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise ValueError("Pattern articles response has no data list")
        meta = response.get("meta", {})
        if (meta.get("current_page") != page
                or not isinstance(meta.get("last_page"), int)
                or not 1 <= meta["last_page"] <= 50
                or not isinstance(meta.get("total"), int)):
            raise ValueError("Invalid Pattern article pagination metadata")
        if page == 1:
            expected_total, last_page = meta["total"], meta["last_page"]
        if (meta["total"], meta["last_page"]) != (expected_total, last_page):
            raise ValueError("Pattern article listing changed during pagination")
        for row in response["data"]:
            article_id = row["id"]
            title = row["title"].strip()
            if not isinstance(article_id, int) or article_id < 1 or not title:
                raise ValueError("Invalid Pattern article id or title")
            url = f"{origin}/article/{article_id}"
            published = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S")
            published = published.replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
            item = Item(title, url, published, ("Article",))
            if url in items:
                raise ValueError(f"Repeated Pattern article across pages: {url}")
            items[url] = item
        if page == last_page:
            break
    if not items or len(items) != expected_total:
        raise ValueError("Incomplete Pattern article listing")

    today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Shanghai")).date()
    start = (today - timedelta(days=lookback)).isoformat()
    for category, label in (("complexity", "Complexity"), ("ai+science", "AI+Science")):
        # The website uses PUT for this read-only, date-filtered listing query.
        papers = request_json(f"{api}/express/top_issue", method="PUT", payload={
            "start": start, "end": today.isoformat(), "top_issue_category": category,
        })
        if not isinstance(papers, list):
            raise ValueError("Pattern papers response is not a list")
        for row in papers:
            paper_id = str(UUID(row["uuid"]))
            title = row["title"].strip()
            if not title:
                raise ValueError("Empty Pattern paper title")
            url = f"{origin}/paper/{paper_id}"
            published = datetime.strptime(row["submitTime"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            categories = ("Paper", label)
            if url in items:
                previous = items[url]
                if (previous.title, previous.published) != (title, published):
                    raise ValueError(f"Conflicting Pattern paper: {url}")
                categories = tuple(dict.fromkeys((*previous.categories, *categories)))
            items[url] = Item(title, url, published, categories)
    return sorted(items.values(), key=lambda i: (i.published, i.url), reverse=True)


def collect_levin(source: dict, fetch_page=fetch) -> list[Item]:
    soup = BeautifulSoup(fetch_page(source["source_url"]), "html.parser")
    content = soup.select_one(".content")
    if content is None or not content.find("h1", string="Peer-Reviewed Papers"):
        raise ValueError("Levin bibliography container or heading is missing")
    items: dict[str, Item] = {}
    year = None
    for node in content.children:
        if getattr(node, "name", None) == "h2":
            heading = node.get_text(strip=True)
            if not re.fullmatch(r"\d{4}", heading):
                if node.get("id") == "abstracts":
                    break
                raise ValueError(f"Unexpected Levin bibliography section: {heading}")
            year = heading
        if (not year or not getattr(node, "name", None)
                or (node.name != "p" and "paperwithcover" not in node.get("class", []))):
            continue
        card = node.select_one(".paper") if "paperwithcover" in node.get("class", []) else node
        if card is None:
            raise ValueError("Levin cover entry has no bibliography text")
        if not card.get_text(strip=True):
            continue
        title_node = card.select_one("strong, b") or card.select_one("u")
        if title_node is None:
            raise ValueError("Levin bibliography entry has no marked title")
        title = " ".join(title_node.get_text(" ", strip=True).split())
        if not title:
            raise ValueError("Empty Levin publication title")
        links = card.select("a[href]")
        preferred = next((a for a in links if a.get_text(strip=True).casefold() == "pdf"), None)
        candidates = ([preferred] if preferred is not None else []) + links
        url = f"{source['source_url']}#{year}"
        for link in candidates:
            try:
                url = http_url(urljoin(source["source_url"], link["href"]), keep_fragment=True)
                break
            except ValueError:
                # The live page contains malformed publisher URLs (e.g. hhttps:).
                continue
        # Some different citations share a publisher URL; identity must not rely on that URL.
        identity = unicodedata.normalize("NFC", f"{year}\n{title.casefold()}")
        guid = "urn:levin-publication:" + hashlib.sha256(identity.encode()).hexdigest()
        # RSS readers commonly sort by pubDate, rather than XML item order.
        # January 1 represents the known year; render() discloses its precision.
        published = datetime(int(year), 1, 1, tzinfo=timezone.utc)
        item = Item(title, url, published, ("Publication", year), guid)
        if guid in items and items[guid] != item:
            raise ValueError(f"Conflicting Levin publication: {title}")
        items[guid] = item
    if not items:
        raise ValueError("No Levin publications found")
    return sorted(items.values(), key=item_sort_key, reverse=True)


def collect_anthropic_alignment(source: dict, fetch_page=fetch) -> list[Item]:
    """Anthropic's Alignment Science Blog groups note/paper links under month headings."""
    base_url = http_url(source["source_url"])
    soup = BeautifulSoup(fetch_page(base_url), "html.parser")
    toc = soup.select_one(".toc")
    if toc is None:
        raise ValueError("Alignment Science Blog .toc container is missing")
    items: dict[str, Item] = {}
    current_date: datetime | None = None
    for node in toc.children:
        name = getattr(node, "name", None)
        if not name:
            continue
        classes = set(node.get("class", []))
        if name == "div" and "date" in classes:
            current_date = datetime.strptime(
                node.get_text(" ", strip=True), "%B %Y"
            ).replace(tzinfo=timezone.utc)
            continue
        if name != "a":
            continue
        if current_date is None:
            raise ValueError("Alignment Science Blog entry appeared before any month heading")
        href = node.get("href")
        title_node = node.select_one("h3")
        if not href or title_node is None:
            raise ValueError("Incomplete Alignment Science Blog entry")
        title = " ".join(title_node.get_text(" ", strip=True).split())
        if not title:
            raise ValueError("Empty Alignment Science Blog title")
        url = http_url(urljoin(base_url, href))
        categories = tuple(
            label for cls, label in (("paper", "Paper"), ("note", "Note")) if cls in classes
        )
        item = Item(title, url, current_date, categories)
        if url in items and items[url] != item:
            raise ValueError(f"Conflicting Alignment Science Blog entry: {url}")
        items[url] = item
    if not items:
        raise ValueError("No Alignment Science Blog entries found")
    return sorted(items.values(), key=item_sort_key, reverse=True)


def collect(source: dict, fetch_page=None) -> list[Item]:
    kind = source.get("kind", "html_listing")
    if kind == "html_listing":
        return collect_html(source, fetch_page or fetch)
    if kind == "after42_research":
        return collect_after42(source, fetch_page or fetch)
    if kind == "anthropic_alignment":
        return collect_anthropic_alignment(source, fetch_page or fetch)
    if kind == "pattern":
        return collect_pattern(source, fetch_page or fetch_json)
    if kind == "levin_publications":
        return collect_levin(source, fetch_page or fetch)
    if kind == "rss":
        return collect_rss(source, fetch_page or fetch_rss)
    raise ValueError(f"Unknown feed source kind: {kind}")


def read_items(data: bytes) -> list[Item]:
    root = ET.fromstring(data)
    if root.tag != "rss" or root.get("version") != "2.0":
        raise ValueError("Expected RSS 2.0")
    items = [Item(
        node.findtext("title") or "", http_url(node.findtext("link") or "", keep_fragment=True),
        parsedate_to_datetime(node.findtext("pubDate")) if node.findtext("pubDate") else None,
        tuple(tag.text or "" for tag in node.findall("category")),
        node.findtext("guid") if node.findtext("guid") != node.findtext("link") else None,
    ) for node in root.findall("./channel/item")]
    if not items or any(not i.title or (i.published is not None and i.published.tzinfo is None) for i in items):
        raise ValueError("Feed has no valid items")
    return items


def render(source: dict, items: list[Item], base_url: str, now: datetime) -> bytes:
    if source.get("kind") == "levin_publications":
        # Migrate retained entries from the earlier undated feed as well.
        items = [replace(item, published=datetime(
            int(next(c for c in item.categories if re.fullmatch(r"\d{4}", c))),
            1, 1, tzinfo=timezone.utc,
        )) for item in items]
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    for key, value in {
        "title": source["title"], "link": source["source_url"],
        "description": source["description"], "language": source.get("language", "en"),
        "lastBuildDate": format_datetime(now, usegmt=True),
        "ttl": "360", "generator": "HomemadeRSS",
    }.items():
        ET.SubElement(channel, key).text = value
    dated = [i.published for i in items if i.published is not None]
    if dated:
        ET.SubElement(channel, "pubDate").text = format_datetime(max(dated), usegmt=True)
    ET.SubElement(channel, f"{{{ATOM}}}link", {
        "href": f"{base_url.rstrip('/')}/feeds/{source['id']}.xml",
        "rel": "self", "type": "application/rss+xml",
    })
    for item in items:
        node = ET.SubElement(channel, "item")
        ET.SubElement(node, "title").text = item.title
        ET.SubElement(node, "link").text = item.url
        ET.SubElement(node, "guid", isPermaLink="false" if item.guid else "true").text = item_key(item)
        if item.published is not None:
            ET.SubElement(node, "pubDate").text = format_datetime(item.published, usegmt=True)
        if source.get("kind") == "levin_publications":
            ET.SubElement(node, "description").text = (
                f"Publication year: {item.published.year}. "
                "January 1 is a sorting placeholder; the source does not supply an exact publication date."
            )
        for category in item.categories:
            ET.SubElement(node, "category").text = category
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def update(source: dict, base_url: str, cache_dir: Path, keep_on_error: bool,
           fetch_page=None) -> dict:
    feed_id = source["id"]
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", feed_id):
        raise ValueError(f"Invalid feed id: {feed_id}")
    output = ROOT / "static" / "feeds" / f"{feed_id}.xml"
    cached = cache_dir / f"{feed_id}.xml"
    status_file = cache_dir / f"{feed_id}.json"
    previous = None
    history: dict[str, Item] = {}
    for candidate in (output, cached):
        if candidate.exists():
            try:
                data = candidate.read_bytes()
                candidate_items = read_items(data)
                history.update({item_key(item): item for item in candidate_items})
                previous = data
            except (ValueError, ET.ParseError, TypeError):
                print(f"Ignoring invalid previous feed: {candidate}", file=sys.stderr)
    old_items = list(history.values())
    now = datetime.now(timezone.utc).replace(microsecond=0)
    status = {
        "id": feed_id, "title": source["title"],
        "source_url": source["source_url"], "description": source["description"],
        "url": f"/feeds/{feed_id}.xml", "last_checked": now.isoformat(),
    }
    try:
        incoming = collect(source, fetch_page)
        merged = {item_key(item): item for item in old_items}
        merged.update({item_key(item): item for item in incoming})
        items = sorted(merged.values(), key=item_sort_key, reverse=True)
        data = render(source, items, base_url, now)
        # No artificial feed update when only the polling time changed.
        if previous is not None:
            old_tree, new_tree = ET.fromstring(previous), ET.fromstring(data)
            for tree in (old_tree, new_tree):
                tree.find("./channel/lastBuildDate").text = ""
            if ET.tostring(old_tree) == ET.tostring(new_tree):
                data = previous
        status.update(status="ok", last_successful=now.isoformat(), items=len(items))
    except Exception as error:
        if not keep_on_error or previous is None:
            raise
        data = previous
        last_successful = None
        if status_file.exists():
            last_successful = json.loads(status_file.read_text()).get("last_successful")
        status.update(status="stale", last_successful=last_successful,
                      items=len(read_items(previous)), error=str(error))
        print(f"::warning::{feed_id}: refresh failed; keeping previous feed: {error}", file=sys.stderr)
    # Commit outputs only after fetching and validating the entire listing.
    read_items(data)
    atomic_write(output, data)
    atomic_write(cached, data)
    atomic_write(status_file, (json.dumps(status, indent=2, ensure_ascii=False) + "\n").encode())
    print(f"{feed_id}: {status['items']} items ({status['status']})")
    return status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://shkku.github.io/")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".feed-cache")
    parser.add_argument("--keep-on-error", action="store_true")
    args = parser.parse_args()
    sources = json.loads((ROOT / "feeds" / "sources.json").read_text())
    ids = [source["id"] for source in sources]
    if len(ids) != len(set(ids)):
        raise ValueError("Feed ids must be unique")
    statuses = [update(source, args.base_url, args.cache_dir, args.keep_on_error) for source in sources]
    atomic_write(ROOT / "data" / "feeds.json", (json.dumps(statuses, indent=2, ensure_ascii=False) + "\n").encode())


if __name__ == "__main__":
    main()
