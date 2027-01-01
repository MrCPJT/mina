import contextlib
import fcntl
import http.client
import io
import json
import os
import socket
import stat
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import scholar

from tests import FolderCase, run

SEED = "arxiv:1706.03762"
URL = "https://api.semanticscholar.org/a?b=1"
ATOM = '<feed xmlns="http://www.w3.org/2005/Atom">{}</feed>'
ENTRY = "<entry><id>http://arxiv.org/abs/{}</id><title>Beans</title><published>{}-01-01</published>{}</entry>"
PAPER = {
    "paperId": "bea1",
    "externalIds": {"ArXiv": "2401.99901", "DOI": "10.48550/arXiv.2401.99901"},
    "url": "https://s2.example/bea1",
    "title": "Growing Beans  on a Cold Balcony",
    "venue": "Conference on Balcony Gardening",
    "year": 2024,
    "citationCount": 35,
    "authors": [{"name": "Ada Okafor"}, {"name": "B. Lee"}, {"name": "C. Moss"}, {"name": "D. Sands"}],
    "abstract": "Beans grew in boxes.\nYield rose  once they were covered.",
}
PRINTED = {
    "key": "arxiv:2401.99901",
    "title": "Growing Beans on a Cold Balcony",
    "year": 2024,
    "venue": "Conference on Balcony Gardening",
    "authors": "Ada Okafor, B. Lee, C. Moss et al.",
    "citations": 35,
    "arxiv": "2401.99901",
    "doi": "10.48550/arxiv.2401.99901",
    "s2": "bea1",
    "openalex": None,
    "url": "https://s2.example/bea1",
    "source": "s2",
    "abstract": "Beans grew in boxes. Yield rose once they were covered.",
}


def refused(code: int, **headers: str) -> urllib.error.HTTPError:
    error = urllib.error.HTTPError(URL, code, "refused", headers, io.BytesIO())
    error.close()
    return error


def reply(**fields) -> bytes:
    return json.dumps(fields).encode()


def work(n: int, cites: tuple = (), **fields) -> dict:
    address = "https://openalex.org/W{}".format
    return {"id": address(n), "display_name": f"Paper {n}", "referenced_works": [*map(address, cites)], **fields}


def page(*works: dict, count: int = 1) -> bytes:
    return reply(results=works, meta={"count": count})


class BrokenBody(io.BytesIO):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def read(self, *_) -> bytes:
        raise self.error


class ScholarCase(FolderCase):
    KEYS = {"s2-api-key": "test-key"}

    def setUp(self) -> None:
        super().setUp()
        self.requests, self.replies = [], []
        for owner, name, value in (
            (scholar, "CACHE", self.folder),
            (scholar, "secret", lambda service: self.KEYS.get(service, "")),
            (scholar.time, "sleep", mock.Mock()),
            (scholar.urllib.request, "urlopen", self.urlopen),
        ):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def urlopen(self, request: object, timeout: int) -> io.BytesIO:
        self.requests.append(request)
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer) if isinstance(answer, bytes) else answer

    def lock_out(self, breaker: str) -> None:
        self.write(f"down-{breaker}", str(time.time() + 900))

    def rows(self, *argv: object) -> tuple[list[dict], str]:
        code, out, err = run(scholar, *argv)
        self.assertEqual(code, 0, err)
        return [json.loads(line) for line in out.splitlines()], err

    def query(self, index: int = -1) -> dict:
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.requests[index].full_url).query))


class SecretTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(scholar.secret.cache_clear)

    def test_a_key_comes_from_the_environment_and_then_the_keychain(self) -> None:
        stored = mock.patch.object(scholar.subprocess, "run", return_value=mock.Mock(stdout="from-keychain\n"))
        for environment, tool, expected in (
            ({"S2_API_KEY": " from-\nenv\u2019 "}, "/usr/bin/security", "from-env"),
            ({}, "/usr/bin/security", "from-keychain"),
            ({}, None, ""),
        ):
            with self.subTest(expected=expected):
                scholar.secret.cache_clear()
                tools = mock.patch.object(scholar.shutil, "which", return_value=tool)
                with stored, tools, mock.patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(scholar.secret("s2-api-key"), expected)

    def test_a_key_goes_only_to_its_own_service_and_never_on_to_a_redirect(self) -> None:
        s2, openalex = {"X-api-key": "s2-api-key!"}, {"Authorization": "Bearer openalex-api-key!"}
        for url, private in (
            ("https://api.semanticscholar.org/graph/v1/paper/x", s2),
            ("https://api.openalex.org/works/W1", openalex),
            ("https://content.openalex.org/works/W1.pdf", openalex),
            ("http://content.openalex.org/works/W1.pdf", {}),
            ("https://api.openalex.org.example/works/W1", {}),
            ("https://api.openalex.org@lab.example/", {}),
            ("https://lab.example/https://api.openalex.org/", {}),
        ):
            with self.subTest(url=url), mock.patch.object(scholar, "secret", "{}!".format):
                request = scholar.request(url)
                self.assertEqual((request.full_url, request.unredirected_hdrs), (url, private))
                self.assertEqual(request.headers, {"User-agent": scholar.USER_AGENT})


class TurnTest(FolderCase):
    def test_calls_to_one_source_are_spaced_and_arxiv_gets_one_at_a_time(self) -> None:
        cache = self.folder / "cache"
        with (
            mock.patch.object(scholar, "CACHE", cache),
            mock.patch.object(scholar.time, "time", return_value=9.0),
            mock.patch.object(scholar.time, "sleep") as sleep,
        ):
            for source in ("arxiv", "arxiv", "s2", "s2"):
                answer = self.assertRaises(BlockingIOError) if source == "arxiv" else contextlib.nullcontext()
                with scholar.turn(source, "down"), (cache / f"rate-{source}").open() as other, answer:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (cache / "rate-s2").write_text("7200")
            with scholar.turn("s2", "down"):
                pass
        self.assertEqual([round(call.args[0], 1) for call in sleep.call_args_list], [0, 3.1, 0, 1.1, 1.1])
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)


class GetTest(ScholarCase):
    def get(self, url: str = URL) -> bytes:
        with mock.patch.object(scholar, "warn"):
            return scholar.get(url, "s2-paper")

    def test_a_repeated_request_is_answered_from_the_cache(self) -> None:
        self.replies = [b"first"]
        self.assertEqual((self.get(), self.get()), (b"first", b"first"))
        self.assertEqual(len(self.requests), 1)

    def test_two_processes_can_cache_one_url_at_the_same_moment(self) -> None:
        replace = Path.replace

        def after_another(draft: Path, target: Path) -> None:
            with mock.patch.object(Path, "replace", replace), mock.patch.object(os, "getpid", return_value=0):
                scholar.write_cache(URL, b"theirs")
            replace(draft, target)

        with mock.patch.object(Path, "replace", after_another):
            scholar.write_cache(URL, b"ours")
        self.assertEqual(scholar.read_cache(URL), b"ours")

    def test_a_new_response_clears_out_the_expired_ones(self) -> None:
        self.replies = [b"old", b"new"]
        self.get()
        os.utime(scholar.cache_path(URL), (0, 0))
        self.get(URL + "2")
        self.assertEqual(list((self.folder / "http").iterdir()), [scholar.cache_path(URL + "2")])

    def test_a_retry_waits_as_long_as_the_server_asks(self) -> None:
        self.replies = [
            refused(429, **{"Retry-After": "30"}),
            OSError(),
            refused(429, **{"Retry-After": "1"}),
            b"answer",
        ]
        self.assertEqual(self.get(), b"answer")
        self.assertEqual([call.args[0] for call in scholar.time.sleep.call_args_list[::2]], [0, 30, 2, 3])

    def test_a_long_pause_is_left_to_the_breaker_for_a_day_at_most(self) -> None:
        for asked, seconds in (("90", "(89|90)"), ("inf", "(86399|86400)")):
            with self.subTest(asked=asked):
                self.replies = [refused(429, **{"Retry-After": asked})]
                for message in (f"HTTP 429; skipping it for {seconds}s", f"retry in {seconds}s"):
                    with self.assertRaisesRegex(scholar.SourceDown, message):
                        self.get()
                (self.folder / "down-s2-paper-keyed").unlink()

    def test_dropped_connections_are_retried(self) -> None:
        for error in (
            socket.timeout("timed out"),
            urllib.error.URLError("no route"),
            http.client.RemoteDisconnected("closed"),
            BrokenBody(socket.timeout("timed out")),
            BrokenBody(http.client.IncompleteRead(b"half")),
        ):
            with self.subTest(error=error):
                self.replies = [error, b"answer"]
                self.assertEqual(self.get(f"{URL}{error}"), b"answer")

    def test_a_source_that_keeps_failing_is_skipped_for_a_while(self) -> None:
        for error, problem in (
            (refused(503), "HTTP 503; skipping it for 900s"),
            (OSError(), "OSError: ; skipping it for 60s"),
        ):
            with self.subTest(error=error):
                self.requests, self.replies = [], [error] * 8
                for message in (problem, "skipped after recent failures"):
                    with self.assertRaisesRegex(scholar.SourceDown, f"^s2-paper: {message}"):
                        self.get()
                self.assertEqual(len(self.requests), 8)
                (self.folder / "down-s2-paper-keyed").unlink()

    def test_a_source_that_hangs_is_given_up_before_the_next_process_has_its_turn(self) -> None:
        write = Path.write_text

        def lock_out(path: Path, text: str) -> None:
            if path.name.startswith("down"):
                answer = self.assertRaises(BlockingIOError) if "arxiv" in path.name else contextlib.nullcontext()
                with path.with_name(path.name.replace("down", "rate")).open() as other, answer:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            write(path, text)

        for endpoint, calls in (("arxiv", 1), ("openalex", 2)):
            with self.subTest(endpoint=endpoint), mock.patch.object(Path, "write_text", lock_out):
                self.replies, self.requests = [socket.timeout("timed out")] * 8, []
                with mock.patch.object(scholar, "warn"), self.assertRaisesRegex(scholar.SourceDown, "it for 60s"):
                    scholar.get(f"https://{endpoint}.example/", endpoint)
                self.assertEqual(len(self.requests), calls)

    def test_a_new_key_lifts_an_earlier_lockout(self) -> None:
        self.lock_out("openalex")
        self.assertRaises(scholar.SourceDown, scholar.ask_openalex, "/works", {})
        self.replies = [b"{}"]
        with mock.patch.object(self, "KEYS", {"openalex-api-key": "test-key"}):
            self.assertEqual(scholar.ask_openalex("/works", {}), {})

    def test_a_cache_that_cannot_be_written_is_not_the_sources_fault(self) -> None:
        self.replies = [b"answer"]
        with mock.patch.object(scholar, "write_cache", side_effect=PermissionError):
            self.assertRaises(PermissionError, self.get)
        self.assertEqual((len(self.requests), list(self.folder.glob("down-*"))), (1, []))

    def test_an_answer_that_cannot_be_read_is_not_kept(self) -> None:
        self.replies = [b"<p>Back soon</p>", b"{}", b"Back soon", ATOM.format("").encode()]
        for ask, given, found in ((scholar.ask_openalex, ("/works", {}), {}), (scholar.ask_arxiv, ({},), [])):
            with self.subTest(ask=ask):
                with self.assertRaisesRegex(scholar.SourceDown, "cannot be read"):
                    ask(*given)
                self.assertEqual(ask(*given), found)

    def test_a_refused_or_malformed_request_is_not_the_sources_fault(self) -> None:
        self.replies = [refused(404), http.client.InvalidURL("a space"), b"answer"]
        for error in (urllib.error.HTTPError, http.client.InvalidURL):
            with self.assertRaises(error):
                self.get()
        self.assertEqual(self.get(), b"answer")


class SearchTest(ScholarCase):
    def test_the_first_year_is_sent_to_s2_and_openalex(self) -> None:
        for source, field, value in (
            ("s2", "year", "2015-"),
            ("openalex", "filter", "publication_year:>2014"),
        ):
            with self.subTest(source=source):
                self.replies = [b"{}", b"{}"]
                self.assertEqual(self.rows("search", "beans", "--source", source, "--since", 2015), ([], ""))
                self.assertEqual(self.query()[field], value)
                self.rows("search", "beans", "--source", source)
                self.assertNotIn(field, self.query())

    def test_a_field_with_several_dois_gives_the_first(self) -> None:
        for field in ("10.1/A 10.1/b", "10.1/A,10.1/b", " 10.1/A"):
            with self.subTest(field=field):
                self.assertEqual(scholar.record("arxiv", "Beans", doi=field)["doi"], "10.1/a")

    def test_abstracts_that_s2_lacks_come_from_openalex_in_one_call(self) -> None:
        found = [
            {**PAPER, "externalIds": {"DOI": f"10.1/{n}"}, "abstract": text}
            for n, text in enumerate(("", None, "Kept."))
        ]
        match = {"doi": "https://doi.org/10.1/0", "abstract_inverted_index": {"climb.": [1], "They": [0]}}
        self.replies = [reply(data=found), page(match)]
        rows, _ = self.rows("search", "beans", "--source", "s2")
        self.assertEqual([row["abstract"] for row in rows], ["They climb.", "", "Kept."])
        self.assertEqual((len(self.requests), self.query()["filter"]), (2, "doi:10.1/0|10.1/1"))

    def test_results_are_kept_when_openalex_cannot_add_abstracts(self) -> None:
        found = reply(data=[{**PAPER, "externalIds": {"DOI": "10.1/0"}, "abstract": None}])
        for query, failure in (("beans", refused(400)), ("peas", None)):
            with self.subTest(query=query):
                self.replies = [found, failure] if failure else [found]
                if not failure:
                    self.lock_out("openalex")
                rows, err = self.rows("search", query, "--source", "s2")
                self.assertEqual([row["abstract"] for row in rows], [""])
                self.assertIn("some abstracts are missing", err)

    def test_arxiv_gets_five_content_words_and_an_order(self) -> None:
        for source, order in (("arxiv", "relevance"), ("arxiv-new", "submittedDate")):
            with self.subTest(source=source):
                self.replies = [
                    ATOM.format(ENTRY.format("1401.00001", 2014, "") + ENTRY.format("1501.00001", 2015, "")).encode()
                ]
                rows, _ = self.rows("search", "the one two three four five six", "--source", source, "--since", 2015)
                self.assertEqual([row["key"] for row in rows], ["arxiv:1501.00001"])
                dates = "submittedDate:[201501010000 TO 299912312359]"
                terms = f"all:one AND all:two AND all:three AND all:four AND all:five AND {dates}"
                self.assertEqual((self.query()["search_query"], self.query()["sortBy"]), (terms, order))

    def test_arxiv_falls_back_to_openalex(self) -> None:
        self.lock_out("arxiv")
        self.replies = [reply(results=[{"id": "https://openalex.org/W1", "display_name": "Beans"}])]
        rows, err = self.rows("search", "beans", "--source", "arxiv-new")
        self.assertEqual([row["source"] for row in rows], ["openalex-arxiv"])
        self.assertEqual(self.query()["filter"], "locations.source.id:S4306400194")
        self.assertIn("searching arXiv preprints through OpenAlex", err)

    def test_an_outage_is_not_the_same_as_no_results(self) -> None:
        for endpoint in ("arxiv", "openalex", "s2-search-keyed"):
            self.lock_out(endpoint)
        for source, endpoint in (("arxiv", "openalex"), ("openalex", "openalex"), ("s2", "s2-search")):
            with self.subTest(source=source):
                code, out, err = run(scholar, "search", "beans", "--source", source)
                self.assertEqual((code, out), (5, ""))
                self.assertIn(f"UNAVAILABLE search {source}: {endpoint}: skipped after recent failures", err)

    def test_a_refused_request_exits_1_and_names_the_status(self) -> None:
        self.replies = [refused(403)]
        self.assertEqual(run(scholar, "search", "beans"), (1, "", "FAILED search openalex: HTTP 403\n"))

    def test_s2_search_without_a_key_is_skipped(self) -> None:
        with mock.patch.object(self, "KEYS", {}):
            rows, err = self.rows("search", "beans", "--source", "s2")
        self.assertEqual((rows, self.requests), ([], []))
        self.assertEqual(err, "s2: no S2_API_KEY and no s2-api-key in the Keychain; skipping S2 search\n")


class CitationTest(ScholarCase):
    def filters(self) -> list[str]:
        return [self.query(n).get("filter") for n in range(len(self.requests))]

    def followed(self, papers: int, linked: int, cited_often: int = 0) -> str:
        found = f"followed the {papers} of {papers} papers found on OpenAlex to {linked} linked ones"
        return f"{found} (references only for the {cited_often} with over 300 citations)\n"

    def test_new_papers_come_in_order_of_their_links_to_the_included_ones(self) -> None:
        papers = {
            "doi:10.1/a": {"decision": "include", "doi": "10.1/a", "openalex": "W1"},
            "arxiv:2401.00002": {"decision": "unclear", "arxiv": "2401.00002"},
            "doi:10.1/c": {"decision": "exclude", "doi": "10.1/c"},
            "doi:10.1/s": {"decision": "include", "doi": "10.1/s", "openalex": "W9"},
        }
        path = self.write("ledger.json", json.dumps({"papers": papers}))
        self.replies = [
            reply(**work(9, doi="https://doi.org/10.1/s")),
            page(work(1, cites=(5, 6), cited_by_count=300)),
            page(work(2, cites=(5, 7), cited_by_count=301)),
            page(work(3, cites=(1, 4, 7)), work(8, cites=(1, 2))),
            page(work(8), work(5), work(3, doi="https://doi.org/10.1/C"), work(6), work(7)),
        ]
        rows, err = self.rows("links", path, "--since", 2015, "--skip", "doi:10.1/s", "--limit", 3)
        self.assertEqual([row["openalex"] for row in rows], ["W8", "W5", "W6"])
        self.assertEqual(err, self.followed(2, 5, cited_often=1))
        years = "publication_year:>2014"
        self.assertEqual(
            self.filters(),
            [
                None,
                "openalex_id:W1",
                "doi:10.48550/arxiv.2401.00002",
                f"cites:W1,{years}",
                f"openalex_id:W8|W5|W3|W6|W7,{years}",
            ],
        )

    def test_the_skipped_paper_is_known_by_any_id_or_by_its_title(self) -> None:
        self.replies = [reply(**work(9, doi="https://doi.org/10.1/S", display_name="A Survey of Beans"))]
        by_id, by_title = {"doi": "10.1/s", "title": "Beans, a review"}, {"title": "A survey of beans."}
        for versions in ([{"openalex": "W9"}], [by_id], [by_title], [by_title, by_id], [by_id, by_title]):
            with self.subTest(versions=versions):
                papers = {f"s2:{n}": {"decision": "include", **version} for n, version in enumerate(versions)}
                path = self.write("ledger.json", json.dumps({"papers": papers}))
                rows, err = self.rows("links", path, "--skip", "OpenAlex:W9")
                self.assertEqual((rows, err), ([], self.followed(0, 0)))

    def test_the_skipped_paper_is_not_offered_as_a_new_one(self) -> None:
        path = self.write("ledger.json", '{"papers": {"openalex:W1": {"decision": "include", "openalex": "W1"}}}')
        survey = {"doi": "https://doi.org/10.1/s", "display_name": "A Survey of Beans"}
        self.replies = [
            reply(**work(9, **survey)),
            page(work(1, cited_by_count=3)),
            page(work(9, cites=(1,)), work(3, cites=(1,)), work(4, cites=(1,))),
            page(work(9, **survey), work(3), work(4, display_name="A survey of beans.")),
        ]
        rows, err = self.rows("links", path, "--skip", "doi:10.1/s")
        self.assertEqual(([row["openalex"] for row in rows], err), (["W3"], self.followed(1, 3)))

    def test_a_ledger_with_nothing_included_has_no_links(self) -> None:
        path = self.write("ledger.json", '{"papers": {"doi:10.1/a": {"decision": "exclude", "doi": "10.1/a"}}}')
        rows, err = self.rows("links", path)
        self.assertEqual((rows, err), ([], self.followed(0, 0)))

    def test_references_are_read_to_the_last_page(self) -> None:
        self.replies = [reply(**work(4)), page(work(5), count=400), page(work(6), count=400)]
        rows, err = self.rows("refs", "https://arxiv.org/abs/1706.03762v2")
        self.assertEqual(([row["openalex"] for row in rows], err), (["W5", "W6"], ""))
        self.assertIn("/works/doi:10.48550/arxiv.1706.03762?", self.requests[0].full_url)
        self.assertEqual(self.filters()[1:], ["cited_by:W4"] * 2)
        self.assertEqual([self.query(n)["page"] for n in (1, 2)], ["1", "2"])

    def test_openalex_is_asked_for_a_hundred_papers_at_a_time(self) -> None:
        self.replies = [page(), page()]
        self.assertEqual(list(scholar.works("doi", [f"W{n}" for n in range(101)], "id")), [])
        self.assertEqual([len(asked.split("|")) for asked in self.filters()], [100, 1])

    def test_no_request_goes_past_the_ten_thousand_results_that_openalex_pages(self) -> None:
        self.replies = [page(count=10_001)] * 50
        self.assertEqual(list(scholar.works("cited_by", ["W1"], "id")), [])
        papers = {f"openalex:W{n}": {"decision": "include", "openalex": f"W{n}"} for n in range(34)}
        path = self.write("ledger.json", json.dumps({"papers": papers}))
        self.replies = [page(*(work(n, cited_by_count=300) for n in range(34))), page(), page()]
        self.rows("links", path)
        self.assertEqual([len(asked.split("|")) for asked in self.filters()[50:]], [34, 33, 1])

    def test_an_outage_or_a_key_without_an_id_is_not_an_empty_list(self) -> None:
        path = self.write("ledger.json", '{"papers": {"doi:10.1/a": {"decision": "include", "doi": "10.1/a"}}}')
        self.replies = [refused(404), refused(404)]
        for key in ("s2:1", "doi:10.1/x"):
            for command in (["refs", key], ["links", path, "--skip", key]):
                with self.subTest(command=command):
                    said = f"FAILED {key}: OpenAlex has no paper with this DOI, arXiv ID or OpenAlex ID"
                    self.assertEqual(run(scholar, *command)[0], said)
        self.lock_out("openalex")
        for command, target in (("refs", SEED), ("links", path)):
            code, out, err = run(scholar, command, target)
            self.assertEqual((code, out), (5, ""))
            self.assertIn(f"UNAVAILABLE {command} {target}: openalex: skipped after recent failures", err)


class PaperTest(ScholarCase):
    def test_a_doi_is_looked_up_on_openalex_before_s2(self) -> None:
        work = {"id": "https://openalex.org/W1", "display_name": "Beans", "doi": "https://doi.org/10.1/a"}
        for replies, abstract in (
            ([reply(**work, abstract_inverted_index={"Tall.": [0]})], "Tall."),
            ([reply(**work), json.dumps(PAPER).encode()], PRINTED["abstract"]),
        ):
            with self.subTest(abstract=abstract):
                scholar.cache_path(self.requests[0].full_url).unlink() if self.requests else None
                self.replies = replies
                (row,), _ = self.rows("paper", "doi:10.1/a")
                self.assertEqual((row["key"], row["title"], row["abstract"]), ("doi:10.1/a", "Beans", abstract))

    def test_an_abstract_s2_lacks_comes_from_arxiv(self) -> None:
        entry = ENTRY.format("2401.99901v7", 2024, "<summary>They climb.</summary>")
        self.replies = [json.dumps({**PAPER, "abstract": None}).encode(), ATOM.format(entry).encode()]
        self.assertEqual(self.rows("paper", "arxiv:2401.99901")[0], [{**PRINTED, "abstract": "They climb."}])
        self.assertEqual(self.query()["id_list"], "2401.99901")

    def test_an_outage_is_not_the_same_as_not_found(self) -> None:
        for key, down, replies in (
            (SEED, "arxiv", [refused(404), refused(404)]),
            ("doi:10.1000/x", "s2-paper-keyed", [refused(404)]),
            ("s2:abc123", "s2-paper-keyed", []),
        ):
            with self.subTest(key=key):
                self.lock_out(down)
                self.replies = replies
                code, out, err = run(scholar, "paper", key)
                self.assertEqual((code, out), (5, ""))
                source = down.replace("-keyed", "")
                self.assertIn(f"UNAVAILABLE paper {key}: {source}: skipped after recent failures", err)

    def test_an_id_is_quoted_in_the_request(self) -> None:
        for key, path in (
            ("doi:10.1002/1<1::aid>3.0.co;2-#", "/paper/DOI:10.1002/1%3C1::aid%3E3.0.co%3B2-%23"),
            ("openalex:W1 2", "/works/W1%202"),
            ("title:éléments", "/paper/title:%C3%A9l%C3%A9ments"),
        ):
            with self.subTest(key=key):
                self.replies = [refused(404), refused(404)]
                self.assertEqual(run(scholar, "paper", key)[0], f"FAILED paper {key}: not found")
                self.assertIn(f"{path}?", self.requests[-1].full_url)


class VerifyTest(ScholarCase):
    TITLE = "Growing beans on a cold balcony"

    def test_a_match_carries_its_similarity(self) -> None:
        self.replies = [reply(data=[PAPER])]
        self.assertEqual(
            self.rows("verify", self.TITLE)[0], [{"query": self.TITLE, "found": True, "similarity": 1.0, **PRINTED}]
        )

    def test_no_match_is_not_found(self) -> None:
        self.replies = [refused(404)]
        self.assertEqual(self.rows("verify", self.TITLE)[0], [{"query": self.TITLE, "found": False}])

    def test_openalex_offers_its_closest_title_when_s2_is_down(self) -> None:
        self.lock_out("s2-search-keyed")
        titles = {"W1": "Growing peas indoors", "W2": self.TITLE.upper()}
        self.replies = [reply(results=[{"id": work, "display_name": title} for work, title in titles.items()])]
        rows, err = self.rows("verify", self.TITLE)
        self.assertEqual((rows[0]["key"], rows[0]["similarity"]), ("openalex:W2", 1.0))
        self.assertIn("matching the title on OpenAlex", err)

    def test_spelling_differences_in_a_long_title_cost_little(self) -> None:
        title = "A randomised trial of programmes that change watering behaviour in neighbourhoods with balconies " * 3
        american = title.replace("randomised", "randomized").replace("programmes", "programs").replace("our", "or")
        self.assertGreater(scholar.closest(title, [{"title": american}])["similarity"], 0.9)


class RecordTest(unittest.TestCase):
    def test_a_record_is_keyed_by_its_first_id_and_else_by_its_title(self) -> None:
        ids = {"arxiv": "2401.1v2", "doi": "https://doi.org/10.1/A", "s2": "s", "openalex": "W1"}
        for key in ("arxiv:2401.1", "doi:10.1/a", "s2:s", "openalex:W1", "title:keepingbeesincities"):
            with self.subTest(key=key):
                self.assertEqual(scholar.record("s2", "Keeping  bees in cities", **ids)["key"], key)
                ids.pop(key.partition(":")[0], None)

    def test_no_field_holds_shell_code_or_hidden_text(self) -> None:
        typed = {"authors": ["Ada\u202e Li"], "abstract": "a\U000e0041", "doi": "10.1/`ls`"}
        shown = {"title": "Bees [2J", "authors": "Ada Li", "abstract": "a", "doi": None}
        row = scholar.record("s2", "Bees\ud83d\x1b[2J", **typed)
        self.assertEqual({name: row[name] for name in shown}, shown)
