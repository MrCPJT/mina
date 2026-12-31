import argparse
import contextlib
import http.client
import io
import json
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
from unittest import mock

import fulltext
import scholar

from tests import SCRIPTS, FolderCase, run

TITLE = "Growing beans on a cold balcony"
WORDS = "Beans need light and water and a little patience. "
PAPER = f"{TITLE}\n\n1 Introduction\n{WORDS * 50}\n2 Methods\n{WORDS * 50}\n3 Results\n{WORDS * 5}"
ABSTRACT = f"This abstract is long enough to be saved on its own. {WORDS * 4}"
LANDING_PAGE = f"{TITLE}\n\nAbstract\n{WORDS * 80}"
KEY, WEB_KEY = "doi:10.1000/beans", "url:https://lab.example/post"
OPEN = ["https://a.example/1", "https://b.example/2", "https://c.example/3"]
CACHED = "https://content.openalex.org/works/W1.pdf"
DOWN = scholar.SourceDown("arxiv: skipped after recent failures; retry in 899s")


class HtmlTest(unittest.TestCase):
    def test_page_furniture_is_dropped(self) -> None:
        page = "<nav>Menu</nav><p>One</p><script>x()</script><p>Two</p>"
        self.assertEqual(fulltext.html_to_text(page), "One\n\nTwo")

    def test_a_formula_is_read_once(self) -> None:
        copies = '<annotation-xml><cn>43</cn></annotation-xml><annotation encoding="application/x-tex">43</annotation>'
        page = f"<p>value <math><semantics><mn>43</mn>{copies}</semantics></math> units</p>"
        self.assertEqual(fulltext.html_to_text(page), "value 43 units")

    def test_powers_and_fractions_keep_their_meaning(self) -> None:
        for page, text in (
            ("10<sup>6</sup>", "10^6"),
            ("<math><msup><mn>10</mn><mn>6</mn></msup></math>", "10^6"),
            ("<math><mfrac><mn>1</mn><mrow><mi>n</mi><mo>+</mo><mn>20</mn></mrow></mfrac></math>", "1/(n+20)"),
            ("<math><mo>&lt;</mo><msubsup><mi>s</mi><mn>0</mn><mn>2</mn></msubsup></math>", "<s0^2"),
            ("<math><mn>7</mn></mrow></math> ?id=1&amp;copy=3", "7 ?id=1&copy=3"),
        ):
            with self.subTest(page=page):
                self.assertEqual(fulltext.html_to_text(page), text)

    def test_a_page_keeps_its_own_encoding(self) -> None:
        page = "<!DOCTYPE html><html><article><p>Producción<br>de miel</article></html>".encode("latin-1")
        text = fulltext.bytes_to_text(page, "post", "text/html; Charset=ISO-8859-1")
        self.assertEqual(text, "Producción\nde miel")


class XmlTest(unittest.TestCase):
    def test_jats_keeps_powers_and_blank_cells(self) -> None:
        latex = "<tex-math>\\documentclass{minimal}$$p=0.04$$</tex-math>"
        formula = f"<alternatives><graphic/>{latex}<math><mi>p</mi><mo>=</mo><mn>0.04</mn></math></alternatives>"
        header = "<tr><th>Hive</th><th>2022</th><th>2023</th></tr>"
        table = f"<table>{header}<tr><td><p>North</p></td><td/><td>14<break/>kg</td></tr></table>"
        jats = f"<?xml version='1.0'?><article><p>Hives held 10<sup>6</sup>\n   cells ({formula}).{table}</p></article>"
        lines = ["Hives held 10^6 cells (p=0.04).", "Hive | 2022 | 2023", "North | | 14 kg"]
        self.assertEqual(fulltext.bytes_to_text(jats.encode(), "beans.xml").split("\n\n"), lines)

    def test_a_file_that_defines_its_own_entities_is_refused(self) -> None:
        for rule in ('<!ENTITY a "aaaa">', '<!ATTLIST p x CDATA "aaaa">'):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, "of its own"):
                fulltext.bytes_to_text(f"<!DOCTYPE article [{rule}]><article/>".encode(), "beans.xml")

    def test_tei_keeps_table_captions_and_rows(self) -> None:
        table = "<table><row><cell>North</cell><cell/><cell>14</cell></row></table>"
        tei = f"<TEI><figure><head>Table 1</head><figDesc>Honey</figDesc>{table}</figure></TEI>"
        lines = ["Table 1", "Honey", "North | | 14"]
        self.assertEqual(fulltext.bytes_to_text(tei.encode(), "beans.xml").split("\n\n"), lines)


class PdfTest(unittest.TestCase):
    def test_a_pdf_is_read_in_order_with_its_table_rows_at_the_end(self) -> None:
        layout = "Beans grew  in spring.\nTable 1. Yield\n North    14 kg    3 beds\n"
        with mock.patch.object(fulltext.shutil, "which", return_value="pdftotext"):
            with mock.patch.object(fulltext, "pdftotext", lambda _, *options: layout if options else "Beans grew\n"):
                text = fulltext.pdf_to_text(b"%PDF-")
        self.assertEqual(text, "Beans grew\n\nTables, row by row\nTable 1. Yield\nNorth | 14 kg | 3 beds")


class FetchCase(FolderCase):
    def setUp(self) -> None:
        super().setUp()
        self.pages: dict[str, object] = {}
        self.asked: list[str] = []
        self.copies = OPEN
        typed = {"title": TITLE, "abstract": f"An agent typed this. {ABSTRACT}"}
        papers = {KEY: {"key": KEY, **typed}, WEB_KEY: {"key": WEB_KEY, "url": WEB_KEY[4:], **typed}}
        self.ledger = self.write("ledger.json", json.dumps({"papers": papers}))
        for owner, name, value in (
            (fulltext, "download", self.download),
            (fulltext, "openalex_copies", lambda work: (self.copies, "", [CACHED])),
            (fulltext, "s2_copies", lambda key: []),
            (scholar, "paper", mock.Mock(return_value={"title": TITLE, "abstract": ABSTRACT})),
            (scholar, "secret", lambda service: ""),
        ):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def download(self, url: str) -> tuple[bytes, str]:
        self.asked.append(url)
        page = self.pages.get(url, OSError("no such page"))
        if isinstance(page, Exception):
            raise page
        return (page, "") if isinstance(page, bytes) else (page.encode(), "text/plain")

    def fulltext(self, *argv: object) -> tuple[int, str, str]:
        return run(fulltext, *argv, "--ledger", self.ledger, "--out", self.folder / "text")

    def saved(self) -> tuple[str, str]:
        (path,) = (self.folder / "text").glob("*.meta.json")
        meta = json.loads(path.read_text())
        return meta["access"], meta["source"]


class FetchTest(FetchCase):
    def test_the_first_good_copy_is_saved(self) -> None:
        self.pages[OPEN[0]] = PAPER
        self.assertEqual(self.fulltext("fetch", KEY)[0], 0)
        self.assertEqual((self.saved(), self.asked), (("full_text", OPEN[0]), OPEN[:1]))

    def test_a_page_that_is_not_the_paper_is_rejected(self) -> None:
        for page, problem in (
            (f"{TITLE}\n\nVerify you are human.\n{PAPER}", "looks like a block page: verify you are human"),
            (LANDING_PAGE, "no body sections found"),
            (PAPER.replace(TITLE, "Another work"), "title words mostly absent"),
            (f"{TITLE}. Not found.", "only 43 characters"),
        ):
            with self.subTest(problem=problem):
                self.pages = {OPEN[0]: page, OPEN[1]: PAPER}
                self.assertIn(f"rejected {OPEN[0]}: {problem}", self.fulltext("fetch", KEY)[2])
                self.assertEqual(self.saved(), ("full_text", OPEN[1]))

    def test_a_comment_needs_no_sections_when_it_is_a_pdf(self) -> None:
        papers = {KEY: {"key": KEY, "title": f"Comment on {TITLE}"}}
        self.ledger = self.write("ledger.json", json.dumps({"papers": papers}))
        self.pages = {OPEN[0]: LANDING_PAGE, OPEN[1]: b"%PDF-1.4"}
        with mock.patch.object(fulltext, "pdf_to_text", return_value=LANDING_PAGE):
            self.assertEqual(self.fulltext("fetch", KEY)[0], 0)
        self.assertEqual(self.saved(), ("full_text", OPEN[1]))

    def test_an_error_of_any_type_moves_on_to_the_next_copy(self) -> None:
        for page, error in (
            (http.client.BadStatusLine("run this"), "BadStatusLine\n"),
            (urllib.error.HTTPError("", 404, "run this", {}, None), "HTTP 404\n"),
            (ValueError("x" * 999), f"ValueError: {'x' * 200}\n"),
            (b"%PDF-1.4", "ValueError: reading PDFs needs pdftotext"),
        ):
            with self.subTest(error=error), mock.patch.object(fulltext.shutil, "which", return_value=None):
                self.pages = {OPEN[0]: page, OPEN[1]: PAPER}
                self.assertIn(f"{OPEN[0]} failed: {error}", self.fulltext("fetch", KEY)[2])
                self.assertEqual(self.saved(), ("full_text", OPEN[1]))

    def test_the_pdf_that_a_page_names_is_tried_before_the_page(self) -> None:
        for tag, asked in (
            ('<meta name="citation_pdf_url" content="/full.pdf">', ["https://a.example/full.pdf"]),
            ('<meta content="/full.pdf" name=citation_pdf_url>', ["https://a.example/full.pdf"]),
            ('<meta name="citation_pdf_url" content="file:///notes.txt">', []),
        ):
            with self.subTest(tag=tag):
                self.asked.clear()
                head = f"<head>{tag}</head>"
                self.pages = {OPEN[0]: f"<html>{head}<pre>{PAPER}</pre></html>".encode(), "file:///notes.txt": PAPER}
                self.assertEqual(self.fulltext("fetch", KEY)[0], 0)
                self.assertEqual((self.saved(), self.asked), (("full_text", OPEN[0]), [OPEN[0], *asked]))

    def test_a_chain_of_pdf_links_is_followed_once(self) -> None:
        for n in range(1, 9):
            self.pages[f"https://a.example/{n}"] = f'<meta name="citation_pdf_url" content="/{n + 1}">'
        self.fulltext("fetch", KEY)
        self.assertEqual(self.asked, ["https://a.example/1", "https://a.example/2", *OPEN[1:]])

    def test_a_copy_that_takes_too_long_is_given_up(self) -> None:
        self.pages = {OPEN[0]: b"%PDF-1.4", OPEN[1]: PAPER}
        slow = mock.patch.object(fulltext, "pdf_to_text", lambda _: time.sleep(9))
        with slow, mock.patch.object(fulltext, "COPY_SECONDS", 0.05):
            self.assertIn(f"{OPEN[0]} failed: SourceDown: a slow site: stopped after", self.fulltext("fetch", KEY)[2])
            self.assertEqual(self.saved(), ("full_text", OPEN[1]))
            del self.pages[OPEN[1]]
            code, _, err = self.fulltext("fetch", KEY)
        self.assertEqual((code, self.saved()[0]), (5, "abstract"))
        self.assertIn("no full text, and no answer from a slow site; fetch it again later", err)

    def test_an_address_is_quoted(self) -> None:
        self.copies = ["https://a.example/Übung 1"]
        self.fulltext("fetch", KEY)
        self.assertEqual(self.asked, ["https://a.example/%C3%9Cbung%201"])

    def test_the_saved_text_and_its_name_are_clean(self) -> None:
        key = f"url:https://lab.example/{'é' * 200}"
        for body, kept in (("Be\u200bans\xad", "Beans"), ("a\x01b\ud83d", "a b ")):
            with self.subTest(body=body), contextlib.redirect_stdout(io.StringIO()):
                fulltext.save(argparse.Namespace(key=key, out=self.folder), body, "full_text", "test")
                (path,) = self.folder.glob("url_*.txt")
                self.assertEqual((path.read_text(), len(path.stem.encode()) <= 200), (kept, True))

    def test_without_full_text_the_abstract_comes_from_a_source_and_not_the_ledger(self) -> None:
        self.pages[OPEN[0]] = LANDING_PAGE
        self.assertEqual(self.fulltext("fetch", KEY)[0], 0)
        self.assertEqual(self.saved(), ("abstract", "looked-up abstract"))
        self.assertEqual((self.folder / "text/doi_10.1000_beans.txt").read_text(), f"{TITLE}\n\n{ABSTRACT}")

    def test_nothing_is_saved_when_no_source_has_an_abstract(self) -> None:
        for answer in ({"return_value": {"title": TITLE, "abstract": ""}}, {"side_effect": SystemExit("not found")}):
            with self.subTest(answer=answer), mock.patch.object(scholar, "paper", **answer):
                code, _, err = self.fulltext("fetch", KEY)
                self.assertEqual(code, 2)
                self.assertIn(f"NOTHING SAVED for {KEY}", err)

    def test_a_paper_in_no_ledger_is_looked_up_by_the_key_that_was_given(self) -> None:
        self.pages = {OPEN[0]: PAPER, WEB_KEY[4:]: PAPER}
        for argv, source in (((KEY,), OPEN[0]), ((WEB_KEY, "--title", TITLE), WEB_KEY[4:])):
            with self.subTest(argv=argv):
                out = run(fulltext, "fetch", *argv, "--out", self.folder)[1]
                self.assertIn(f"access full_text, {len(PAPER)} characters, from {source}\n", out)

    def test_a_site_that_bars_scripts_is_left_alone(self) -> None:
        self.copies = ["https://pmc.ncbi.nlm.nih.gov/articles/PMC1/", "https://www.semanticscholar.org/reader/1"]
        self.assertEqual(self.fulltext("fetch", KEY)[0], 0)
        self.assertEqual((self.saved()[0], self.asked), ("abstract", []))

    def test_the_paid_copy_comes_last_and_needs_a_key(self) -> None:
        self.pages[CACHED] = PAPER
        self.fulltext("fetch", KEY)
        self.assertEqual((self.saved()[0], self.asked), ("abstract", OPEN))
        self.asked.clear()
        with mock.patch.object(scholar, "secret", return_value="key"):
            self.fulltext("fetch", KEY)
        self.assertEqual((self.saved(), self.asked), (("full_text", CACHED), [*OPEN, CACHED]))

    def test_a_web_page_needs_no_sections_and_has_no_abstract_to_fall_back_on(self) -> None:
        code, out, err = self.fulltext("fetch", WEB_KEY)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(f"NOTHING SAVED for {WEB_KEY}", err)
        self.pages[WEB_KEY[4:]] = LANDING_PAGE
        self.assertEqual(self.fulltext("fetch", WEB_KEY)[0], 0)
        self.assertEqual(self.saved(), ("full_text", WEB_KEY[4:]))


class OutageTest(FetchCase):
    def test_an_abstract_saved_during_an_outage_exits_5(self) -> None:
        self.pages[OPEN[0]] = DOWN
        code, _, err = self.fulltext("fetch", KEY)
        self.assertEqual((code, self.saved()[0]), (5, "abstract"))
        self.assertIn(f"UNAVAILABLE {KEY}: no full text, and no answer from arxiv; fetch it again later\n", err)

    def test_a_lookup_that_was_down_counts_too(self) -> None:
        with mock.patch.object(fulltext, "openalex_copies", side_effect=scholar.SourceDown("openalex: gave up")):
            code, _, err = self.fulltext("fetch", KEY)
        self.assertEqual(code, 5)
        self.assertIn("no answer from openalex;", err)

    def test_a_site_that_never_answers_counts_too(self) -> None:
        for error, expected in (
            (socket.timeout("timed out"), 5),
            (urllib.error.URLError(socket.timeout("timed out")), 5),
            (urllib.error.URLError("no route"), 0),
            (subprocess.TimeoutExpired("pdftotext", 15), 0),
        ):
            with self.subTest(error=error):
                self.pages[OPEN[0]] = error
                self.assertEqual(self.fulltext("fetch", KEY)[0], expected)

    def test_full_text_from_another_source_exits_0(self) -> None:
        self.pages = {OPEN[0]: DOWN, OPEN[1]: PAPER}
        self.assertEqual(self.fulltext("fetch", KEY)[0], 0)

    def test_an_outage_without_a_ledger_exits_5(self) -> None:
        with mock.patch.object(scholar, "paper", side_effect=DOWN):
            code, _, err = run(fulltext, "fetch", KEY, "--out", self.folder)
        self.assertEqual((code, err), (5, f"UNAVAILABLE {KEY}: {DOWN}\n"))


class SourceTest(unittest.TestCase):
    def test_a_publisher_is_sent_the_name_of_the_tool_and_no_key(self) -> None:
        for url in ("https://publisher.example/1", "https://eartharxiv.org/1", f"{fulltext.PMC}.lab.example/1"):
            with (
                self.subTest(url=url),
                mock.patch.object(scholar, "secret", return_value="key"),
                mock.patch.object(fulltext.OPENER, "open", side_effect=OSError) as opened,
            ):
                self.assertRaises(OSError, fulltext.download, url)
                request = opened.call_args.args[0]
                self.assertEqual(request.full_url, url)
                self.assertEqual(request.header_items(), [("User-agent", scholar.USER_AGENT)])

    def test_only_the_web_is_asked_or_the_stand_in_address_of_a_vpn(self) -> None:
        for peer, proxies, refused in (
            ("127.0.0.1", {}, True),
            ("10.0.0.1", {"https": "http://127.0.0.1:9"}, True),
            ("198.18.0.7", {}, False),
            ("8.8.8.8", {}, False),
        ):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), fulltext.PublicWeb)
            wire = mock.Mock(**{"getpeername.return_value": (peer, 80)})
            wire.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\n\r\nBeans")
            with (
                self.subTest(peer=peer, proxies=proxies),
                mock.patch.object(fulltext, "OPENER", opener),
                mock.patch.object(socket, "create_connection", return_value=wire),
            ):
                if refused:
                    self.assertRaisesRegex(ValueError, "on this computer", fulltext.download, "http://lab.example/")
                    wire.sendall.assert_not_called()
                else:
                    self.assertEqual(fulltext.download("http://lab.example/"), (b"Beans", ""))

    def test_a_proxy_is_asked_only_for_names_that_lead_to_the_web_or_are_unknown_here(self) -> None:
        for ip, refused in (("127.0.0.1", True), ("::1", True), ("8.8.8.8", False), (None, False)):
            known = {"return_value": [(0, 0, 0, "", (ip, 0))]} if ip else {"side_effect": socket.gaierror}
            for url in ("http://lab.example:8080/", "https://lab.example:8080/"):
                request = scholar.request(url)
                request.set_proxy("127.0.0.1:9", "http")
                with (
                    self.subTest(ip=ip, url=url),
                    mock.patch.object(socket, "getaddrinfo", **known) as lookup,
                    mock.patch.object(urllib.request.AbstractHTTPHandler, "do_open") as opened,
                ):
                    if refused:
                        with self.assertRaisesRegex(ValueError, "on this computer"):
                            fulltext.PublicWeb().do_open(http.client.HTTPConnection, request)
                        opened.assert_not_called()
                    else:
                        fulltext.PublicWeb().do_open(http.client.HTTPConnection, request)
                        opened.assert_called_once_with(http.client.HTTPConnection, request)
                    self.assertEqual(lookup.call_args.args[0], "lab.example")

    def test_an_address_names_its_host_in_plain_letters(self) -> None:
        plain = ("https://lab-1.example:8080/1", "HTTP://Papers.Lab_1.Example/1", "http://lab.example")
        for url in plain:
            with self.subTest(url=url):
                self.assertTrue(fulltext.may_open(url))
        for url in (
            "http://localhost/1",
            "http://%6cab.example/1",
            "http://:4000/1",
            "http:///1",
            "http://127.0.0.1/1",
            "http://0177.0.0.01/1",
            "http://[::1]/1",
            "http://lab.example./1",
            "http://lab.example:x/1",
            "http://lab.exämple/1",
            "http://127.0.0.1@lab.example/1",
            "http://127.0.0.1\\@lab.example/1",
            "http://lab.example?@127.0.0.1/1",
            "http://lab.example#@127.0.0.1/1",
            "ftp://lab.example/1",
            "see http://lab.example/1",
        ):
            with self.subTest(url=url):
                self.assertFalse(fulltext.may_open(url))

    def test_a_redirect_leads_only_where_scripts_may_go(self) -> None:
        for url in ("ftp://lab.example/1", "https://www.ncbi.nlm.nih.gov/pmc/1", "https://doi.org/10.48550/arxiv.1"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "scripts may not open"):
                request = scholar.request("https://lab.example/")
                fulltext.Redirects().http_error_308(request, None, 308, "", {"location": url})

    def test_arxiv_and_pmc_share_the_cache_and_the_breaker(self) -> None:
        xml = f"{fulltext.PMC}/PMC1.1/PMC1.1.xml"
        for url, asked, source in (
            ("http://arXiv.org:80/html/2401.00001", "https://export.arxiv.org/html/2401.00001", "arxiv"),
            (xml, xml, "pmc"),
        ):
            with self.subTest(source=source), mock.patch.object(scholar, "get", return_value=b"text") as get:
                self.assertEqual(fulltext.download(url), (b"text", ""))
                get.assert_called_with(asked, source)

    def test_openalex_gives_the_copies_it_lists_as_open_and_the_pmc_number(self) -> None:
        for number, copy, pmcid in (
            ("https://www.ncbi.nlm.nih.gov/pmc/articles/123/", "https://lab.example/1", "PMC123"),
            (None, "https://pmc.ncbi.nlm.nih.gov/articles/PMC456/", "PMC456"),
            (None, "https://lab.example/articles/789", ""),
        ):
            places = [{"is_oa": True, "pdf_url": copy}, {"is_oa": False, "pdf_url": "https://closed.example/1"}]
            work = {"locations": places, "ids": {"pmcid": number}}
            with self.subTest(copy=copy), mock.patch.object(scholar, "ask_openalex", return_value=work):
                self.assertEqual(fulltext.openalex_copies("W1"), ([copy], pmcid, []))

    def test_the_newest_version_on_pmc_comes_first(self) -> None:
        listing = b"<Prefix>PMC1.</Prefix><Prefix>PMC1.1/</Prefix><Prefix>PMC1.2/</Prefix>"
        with mock.patch.object(scholar, "get", return_value=listing):
            names = [url.rsplit("/", 1)[1] for url in fulltext.pmc_copies("PMC1")]
        self.assertEqual(names, ["PMC1.2.xml", "PMC1.1.xml"])


class AddTest(FetchCase):
    def test_a_good_file_is_saved(self) -> None:
        self.assertEqual(self.fulltext("add", KEY, self.write("beans.txt", PAPER))[0], 0)
        self.assertEqual(self.saved(), ("full_text", "user file beans.txt"))

    def test_a_wrong_or_damaged_file_is_rejected(self) -> None:
        for name, body, problem in (
            ("beans.txt", "short", "only 5 characters"),
            ("beans.xml", "<?xml version='1.0'?><article><p>Beans", "ParseError: "),
            ("beans.pdf", "%PDF-1.4 bytes", "ValueError: pdftotext could not read this PDF\n"),
        ):
            with self.subTest(name=name), mock.patch.object(fulltext.shutil, "which", return_value="pdftotext"):
                with mock.patch.object(fulltext.subprocess, "run", return_value=mock.Mock(returncode=1)):
                    path = self.write(name, body)
                    code, _, err = self.fulltext("add", KEY, path)
                self.assertEqual(code, 2)
                self.assertIn(f"REJECTED {path}: {problem}", err)


class ScriptTest(unittest.TestCase):
    def test_every_script_starts_in_isolated_mode(self) -> None:
        for script in SCRIPTS.glob("*.py"):
            with self.subTest(script=script.name):
                done = subprocess.run([sys.executable, "-I", "-B", script, "-h"], capture_output=True)
                self.assertEqual(done.returncode, 0, done.stderr)
