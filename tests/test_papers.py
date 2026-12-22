"""问道 paper pool: whitelisted fields, cached, and an old pool beats an empty page."""
from pathlib import Path
import tempfile
import unittest

from campus_agent import papers
from campus_agent.storage import reset_db_for_tests


NOW = 1798000000.0  # 2026-12-23


def feed(*rows):
    """OAI-PMH, the everyday source."""
    records = "".join(
        f"""<record><header><datestamp>{day}</datestamp></header><metadata><arXiv xmlns="http://arxiv.org/OAI/arXiv/"><id>{pid}</id>
        <created>{day}</created><authors><author><keyname>One</keyname><forenames>A</forenames></author></authors><title>{title}</title>
        <categories>cs.RO cs.LG</categories><abstract>  A
        summary. </abstract></arXiv></metadata></record>""" for pid, title, day in rows)
    return f'<?xml version="1.0"?><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><ListRecords>{records}</ListRecords></OAI-PMH>'


def atom(pid):
    return f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom"><entry>
        <id>http://arxiv.org/abs/{pid}v2</id><title>Fallback</title><summary>S</summary><published>2026-12-20T01:00:00Z</published></entry></feed>"""


class PaperPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        reset_db_for_tests(Path(self.tmpdir.name) / "papers.db")
        papers.reset_cache()
        self.calls = []

    def tearDown(self):
        papers.reset_cache()
        reset_db_for_tests(None)
        self.tmpdir.cleanup()

    def fetcher(self, url):
        self.calls.append(url)
        if "cs:CV" in url:
            return feed(("2612.00002", "Shared", "2026-12-21"), ("2612.00003", "Vision", "2026-12-19"))
        return feed(("2612.00001", "Robot  policy", "2026-12-20"), ("2612.00002", "Shared", "2026-12-21"))

    def test_merges_fields_without_duplicates_newest_first(self):
        pool = papers.paper_pool("cs.RO,cs.CV", fetcher=self.fetcher, now=NOW)
        self.assertEqual([paper["id"] for paper in pool["papers"]], ["2612.00002", "2612.00001", "2612.00003"])
        self.assertEqual(pool["papers"][1]["title"], "Robot policy")
        self.assertEqual(pool["papers"][1]["summary"], "A summary.")
        self.assertEqual(pool["papers"][1]["url"], "https://arxiv.org/abs/2612.00001")
        self.assertFalse(pool["stale"])

    def test_cache_bounds_outbound_calls_and_survives_a_restart(self):
        for _ in range(5):
            papers.paper_pool("cs.RO", fetcher=self.fetcher, now=NOW)
        self.assertEqual(len(self.calls), 1)
        papers.reset_cache()
        papers.paper_pool("cs.RO", fetcher=self.fetcher, now=NOW + 1000)
        self.assertEqual(len(self.calls), 1)
        papers.paper_pool("cs.RO", fetcher=self.fetcher, now=NOW + papers.FRESH_SECONDS + 1)
        self.assertEqual(len(self.calls), 2)

    def test_failure_serves_the_old_pool_and_backs_off(self):
        papers.paper_pool("cs.RO", fetcher=self.fetcher, now=NOW)
        attempts = []

        def broken(url):
            attempts.append(url)
            raise OSError("down")

        later = NOW + papers.FRESH_SECONDS + 1
        for step in range(4):
            pool = papers.paper_pool("cs.RO", fetcher=broken, now=later + step)
            self.assertTrue(pool["stale"])
            self.assertEqual(len(pool["papers"]), 2)
        self.assertEqual(len(attempts), 1)
        empty = papers.paper_pool("cs.HC", fetcher=broken, now=later)
        self.assertEqual((empty["papers"], empty["missing"]), ([], ["cs.HC"]))

    def test_query_api_is_only_a_fallback_and_old_revisions_are_skipped(self):
        def flaky(url):
            self.calls.append(url)
            if "oaipmh" in url:
                raise OSError("down")
            return atom("2612.00009")

        pool = papers.paper_pool("cs.RO", fetcher=flaky, now=NOW)
        self.assertEqual([paper["id"] for paper in pool["papers"]], ["2612.00009"])
        self.assertEqual(["oaipmh" in url for url in self.calls], [True, False])
        self.assertIn("set=cs:cs:RO&from=2026-12-19", self.calls[0])
        self.assertIn("set=physics:physics:soc-ph", papers.oai_url("physics.soc-ph", NOW))
        listed = papers.parse_oai(feed(("2505.06832", "Revised", "2026-12-17"), ("2612.00001", "New", "2026-12-20")), NOW)
        self.assertEqual([paper["title"] for paper in listed], ["New"])

    def test_only_whitelisted_fields_reach_the_network(self):
        for bad in ["cs.RO&start=9", "http://169.254.169.254/", "cs.RO,cs.CV,cs.LG,cs.AI,cs.MA"]:
            with self.assertRaises(ValueError):
                papers.paper_pool(bad, fetcher=self.fetcher, now=1.0)
        self.assertEqual(self.calls, [])

    def test_entity_bombs_and_html_are_refused(self):
        for text in ['<!DOCTYPE lolz [<!ENTITY a "b">]><feed/>', "<html>busy", ""]:
            with self.assertRaises(ValueError):
                papers.parse_arxiv(text)
            with self.assertRaises(ValueError):
                papers.parse_oai(text, NOW)


if __name__ == "__main__":
    unittest.main()
