"""Offline tests for `feed.py watch`."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
import feed
import sources

TODAY = datetime.now(timezone.utc).date()


def rss(*items):
    return "<rss><channel>" + "".join(
        f"<item><title>{t}</title><link>{u}</link><pubDate>{TODAY - timedelta(days=d)}</pubDate></item>"
        for t, u, d in items) + "</channel></rss>"


def page(title, days_ago=None):
    pub = f'<meta property="article:published_time" content="{TODAY - timedelta(days=days_ago)}">' if days_ago is not None else ""
    return f'<meta property="og:title" content="{title}"><meta property="og:description" content="It\'s &amp; new">{pub}'


class WatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.web = {}
        for target, fn in ((f"{sources.__name__}.fetch", self.fetch), ("feed.fetch_og_image", lambda url: None)):
            patcher = mock.patch(target, fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fetch(self, url):
        if url not in self.web:
            raise OSError("unreachable")
        return self.web[url]

    def watch(self, *srcs, **topic):
        settings = {"daily_picks": topic.pop("picks")} if "picks" in topic else {}
        config = {"settings": settings, "topics": [{"id": "t", "name": "T", "sources": list(srcs), **topic}],
                  "feeds": [{"id": "f", "combined_feed": "f", "feed_name": "F", "topics": ["t"]}]}
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            feed.init_feed("F", "", self.dir, "f")
            ok = feed.watch(config, self.dir, self.dir)
        state = json.loads((self.dir / "t.json").read_text()) if (self.dir / "t.json").exists() else {}
        return ok, [e["title"] for e in state.get("entries", [])]

    def test_new_items_are_added_once_and_backlog_is_skipped(self):
        src = {"type": "feed", "url": "rss"}
        self.web["rss"] = rss(("New", "u1", 1), ("Old", "u2", 20))
        self.assertEqual(self.watch(src), (True, ["New"]))
        self.assertEqual(self.watch(src), (True, ["New"]))
        # Same title at a new URL in the same source is a different post
        self.web["rss"] = rss(("New", "u3", 0), ("Late", "u4", 20), ("Old", "u2", 20), ("Ancient", "u5", 90))
        self.assertEqual(self.watch(src)[1], ["New", "Late", "New"])

    def fake_claude(self, stdout, code=0):
        path = self.dir / "claude"
        path.write_text(f"#!/bin/sh\ncat > {self.dir}/prompt\ncat <<'EOF'\n{stdout}\nEOF\nexit {code}\n")
        path.chmod(0o755)
        patcher = mock.patch.dict("os.environ", {"CLAUDE_BIN": str(path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_daily_picks_are_capped_ranked_and_final(self):
        self.web["rss"] = rss(*((f"P{n}", f"u{n}", 1) for n in range(6)))
        ids = [4, 99, 2, 0, 1]
        self.fake_claude(json.dumps({"structured_output": {"picks": [{"id": i, "why": "w"} for i in ids]}}))
        args = {"type": "feed", "url": "rss"}, {"limit": 2, "brief": "models only"}
        self.assertEqual(self.watch(args[0], picks=args[1]), (True, ["P2", "P4"]))  # top pick last = newest
        self.assertIn("models only", (self.dir / "prompt").read_text())
        self.assertEqual(self.watch(args[0], picks=args[1]), (True, ["P2", "P4"]))  # the rest don't come back

    def test_failed_picks_add_nothing_and_are_retried(self):
        src, picks = {"type": "feed", "url": "rss"}, {"brief": "b"}
        self.web["rss"] = rss(("New", "u1", 1))
        self.fake_claude('{"is_error": true, "result": "login expired"}', 1)
        self.assertEqual(self.watch(src, picks=picks), (False, []))
        self.assertTrue((self.dir / feed.PICKS_FAILED).exists())
        self.fake_claude('{"structured_output": {"picks": [{"id": 0, "why": "w"}]}}')
        self.assertEqual(self.watch(src, picks=picks), (True, ["New"]))
        self.assertFalse((self.dir / feed.PICKS_FAILED).exists())

    def test_bricks_escape_web_text(self):
        entry = {"title": "[Models] A <b> & c", "category": "t", "link": "https://x.com/?a=1&b=2", "article_date": "2026-12-21", "why": "x < y"}
        out = feed.render_bricks([entry, entry], [{"id": "t", "name": "T"}])
        self.assertIn("T &middot; Models &middot; Dec&nbsp;21", out)
        self.assertIn("A &lt;b&gt; &amp; c", out)
        self.assertEqual(out.count("x &lt; y"), 1)  # only the big brick explains itself

    def test_anthropic_posts_with_special_addresses(self):
        def site(*posts):
            return "<script>self.__next_f.push([1," + json.dumps('x:{"posts":' + json.dumps(list(posts)) + "}") + "])</script>"
        post = {"publishedOn": str(TODAY), "summary": "$1a", "seoDescription": "Short"}
        self.web["https://www.anthropic.com/news"] = site(
            {**post, "title": "Launch", "slug": {"current": "l"}, "linkedUrl": "/claude-x", "newsCategories": ["announcements", "models"]})
        self.web["https://www.anthropic.com/research"] = site(
            {**post, "title": "Study", "slug": {"current": "s"}, "cardTeams": [{"title": "Alignment"}]})
        items = sources.read_source({"type": "anthropic"})
        self.assertEqual([(i["url"], i["label"], i["summary"]) for i in items], [
            ("https://www.anthropic.com/claude-x", "Models", "Short"),
            ("https://www.anthropic.com/research/s", "Alignment", "Short")])

    def test_excluded_labels_are_skipped(self):
        self.web["rss"] = rss(("Paper", "u1", 1), ("Ad", "u2", 1)).replace(
            "<link>u1", "<category>Research</category><link>u1").replace("<link>u2", "<category>Product</category><link>u2")
        self.assertEqual(self.watch({"type": "feed", "url": "rss", "exclude_labels": ["Product"]}), (True, ["[Research] Paper"]))
        self.web["rss2"] = rss(("Post", "https://x.com/index/a", 1), ("Story", "https://x.com/customer-stories/b", 1))
        self.assertEqual(self.watch({"type": "feed", "url": "rss2", "exclude_urls": "/customer-stories/"})[1][1:], ["Post"])

    def test_links_use_page_metadata_and_retry_failures(self):
        src = {"type": "links", "url": "https://x.com/", "match": r"/blog/", "label": "Blog"}
        self.web["https://x.com/"] = '<a href="/blog/a">a</a><a href="/about">about</a>'
        self.assertEqual(self.watch(src), (True, []))  # undated backlog
        self.web["https://x.com/"] += '<a class="c" href="/blog/b">b</a>'
        self.assertEqual(self.watch(src), (False, []))  # page is down
        self.web["https://x.com/blog/b"] = page("B&#39;s post")
        self.assertEqual(self.watch(src), (True, ["[Blog] B's post"]))

    def test_sitemap_edits_to_old_posts_are_not_new(self):
        self.web["map"] = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                           f"<url><loc>https://x.com/a</loc><lastmod>{TODAY}T01:02:03.000Z</lastmod></url>"
                           f"<url><loc>https://x.com/b</loc><lastmod>{TODAY}</lastmod></url></urlset>")
        self.web["https://x.com/a"] = page("Edited old post", 400)
        self.web["https://x.com/b"] = page("Fresh", 1)
        self.assertEqual(self.watch({"type": "links", "url": "map", "match": "x.com"}), (True, ["Fresh"]))

    def test_one_broken_source_does_not_stop_the_rest(self):
        self.web["rss"] = rss(("New", "u1", 1))
        self.assertEqual(self.watch({"type": "feed", "url": "down"}, {"type": "feed", "url": "rss"}), (False, ["New"]))

    def test_sole_author_and_cross_source_dedup(self):
        def paper(pid, title, *authors):
            return {"ArticleMeta": {"ArticleID": pid, "Author": ", ".join(authors),
                                    "PublishDate": datetime.now(timezone.utc).timestamp() * 1000,
                                    "ExternalLinks": [{"Link": f"https://arxiv.org/pdf/2607.0000{pid}v2"}]},
                    "ArticleSubContentEn": {"Title": title, "Abstract": ""}}
        listing = json.dumps([paper(1, "Team paper", "Bytedance Seed"),
                              paper(2, "People paper", "ByteDance Seed", "A. Person"),
                              paper(3, "Other", "A. Person")])
        for offset in (0, 20, 40):
            self.web[f"{sources.SEED_PAPERS_URL}?offset={offset}"] = f'x = {{"article_list":{listing},"total":3}}'
        self.web["arxiv"] = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Team\n paper</title>'
                             f'<published>{TODAY}T00:00:00Z</published><author><name>ByteDance Seed</name></author>'
                             '<link href="http://arxiv.org/abs/2699.00001v1" rel="alternate"/></entry></feed>')
        who = "bytedance seed( team)?"
        self.assertEqual(self.watch({"type": "bytedance-seed", "sole_author": who},
                                    {"type": "feed", "url": "arxiv", "sole_author": who}), (True, ["Team paper"]))
        self.assertEqual(sources.canonical("http://arxiv.org/pdf/2607.00001v2"), "https://arxiv.org/abs/2607.00001")


if __name__ == "__main__":
    unittest.main()
