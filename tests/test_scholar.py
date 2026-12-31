import http.client
import io
import json
import os
import socket
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import scholar

from tests import FolderCase, run

SEED = "arxiv:1706.03762"
URL = "https://example.org/a?b=1"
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
    return urllib.error.HTTPError(URL, code, "refused", headers, None)


def reply(**fields) -> bytes:
    return json.dumps(fields).encode()


def citing(n: int, year: int = 2024) -> dict:
    return {"citingPaper": {"paperId": f"p{n}", "title": f"Citing paper {n}", "year": year, "citationCount": n}}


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
            (scholar, "wait_turn", mock.Mock()),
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
            ({"S2_API_KEY": " from-env "}, "/usr/bin/security", "from-env"),
            ({}, "/usr/bin/security", "from-keychain"),
            ({}, None, ""),
        ):
            with self.subTest(expected=expected):
                scholar.secret.cache_clear()
                tools = mock.patch.object(scholar.shutil, "which", return_value=tool)
                with stored, tools, mock.patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(scholar.secret("s2-api-key"), expected)

    def test_only_a_plain_address_is_sent_as_the_contact(self) -> None:
        for email, contact in (("a@example.org", " (mailto:a@example.org)"), ("a@example.org\r\nX-Other: 1", "")):
            with self.subTest(email=email), mock.patch.object(scholar, "secret", return_value=email):
                self.assertEqual(scholar.user_agent(), scholar.USER_AGENT + contact)


class SpacingTest(FolderCase):
    def test_calls_to_one_source_are_spaced(self) -> None:
        with (
            mock.patch.object(scholar, "CACHE", self.folder),
            mock.patch.object(scholar.time, "time", return_value=9.0),
        ):
            with mock.patch.object(scholar.time, "sleep") as sleep:
                for source in ("arxiv", "arxiv", "s2"):
                    scholar.wait_turn(source)
        self.assertEqual([round(call.args[0], 1) for call in sleep.call_args_list], [0, 3.1, 0])


class GetTest(ScholarCase):
    def get(self, url: str = URL) -> bytes:
        with mock.patch.object(scholar, "warn"):
            return scholar.get(url, "s2-paper", {"x-api-key": "k"})

    def test_a_repeated_request_is_answered_from_the_cache(self) -> None:
        self.replies = [b"first"]
        self.assertEqual((self.get(), self.get()), (b"first", b"first"))
        self.assertEqual(self.requests[0].headers, {"User-agent": scholar.USER_AGENT, "X-api-key": "k"})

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
        self.assertEqual([call.args[0] for call in scholar.time.sleep.call_args_list], [0, 30, 5, 10])

    def test_a_long_pause_is_left_to_the_breaker(self) -> None:
        self.replies = [refused(429, **{"Retry-After": "90"})]
        for message in ("asked for a 90s pause", "retry in (89|90)s"):
            with self.assertRaisesRegex(scholar.SourceDown, message):
                self.get()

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
        self.replies = [OSError()] * 6
        for message in ("s2-paper: gave up after 5 retries", "s2-paper: skipped after recent failures"):
            with self.assertRaisesRegex(scholar.SourceDown, message):
                self.get()
        self.assertEqual(len(self.requests), 6)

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
            ("openalex", "filter", "from_publication_date:2015-01-01"),
        ):
            with self.subTest(source=source):
                self.replies = [b"{}", b"{}"]
                self.assertEqual(self.rows("search", "beans", "--source", source, "--since", 2015), ([], ""))
                self.assertEqual(self.query()[field], value)
                self.rows("search", "beans", "--source", source)
                self.assertNotIn(field, self.query())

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
        scholar.trip_breaker("arxiv")
        self.replies = [reply(results=[{"id": "https://openalex.org/W1", "display_name": "Beans"}])]
        rows, err = self.rows("search", "beans", "--source", "arxiv-new")
        self.assertEqual([row["source"] for row in rows], ["openalex-arxiv"])
        self.assertEqual(self.query()["filter"], "locations.source.id:S4306400194")
        self.assertIn("searching arXiv preprints through OpenAlex", err)

    def test_an_outage_is_not_the_same_as_no_results(self) -> None:
        for endpoint in ("arxiv", "openalex", "s2-search"):
            scholar.trip_breaker(endpoint)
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


class GraphTest(ScholarCase):
    def test_a_reference_is_printed_as_one_record(self) -> None:
        unmatched = {"paperId": None, "title": "Le , Ada . Shade and yield in runner beans"}
        self.replies = [reply(data=[{"citedPaper": PAPER}, {"citedPaper": unmatched}, {"citedPaper": None}])]
        rows, err = self.rows("refs", "https://arxiv.org/abs/1706.03762v2")
        self.assertEqual((list(rows[0].items()), err), (list(PRINTED.items()), ""))
        self.assertEqual([row["key"] for row in rows[1:]], ["title:leadashadeandyieldinrunnerbeans"])
        self.assertIn("/paper/ARXIV:1706.03762/references?", self.requests[0].full_url)

    def test_citing_papers_come_newest_first_then_most_cited(self) -> None:
        self.replies = [reply(data=[citing(1), citing(2, 2025), citing(3)])]
        rows, err = self.rows("cites", SEED)
        self.assertEqual(([row["s2"] for row in rows], err), (["p2", "p3", "p1"], ""))

    def test_a_cut_list_says_how_much_was_kept(self) -> None:
        pages = [reply(data=[citing(n)], next=n) for n in range(1, 4)]
        for replies, limit, said in (
            ([reply(data=[citing(n) for n in range(5)])], 3, "kept 3 of 5"),
            (pages, 9, "kept 3 of at least 3"),
        ):
            with self.subTest(said=said):
                self.replies = replies
                self.assertEqual(
                    self.rows("cites", f"s2:{limit}", "--limit", limit)[1], f"CAPPED cites s2:{limit}: {said}\n"
                )
        self.assertEqual([self.query(n)["offset"] for n in (1, 2, 3)], ["0", "1", "2"])

    def test_an_empty_reference_list_is_missing_and_asked_for_again(self) -> None:
        self.replies = [reply(data=[]), reply(data=None), reply(data=[{"citedPaper": PAPER}])]
        for _ in range(2):
            code, out, err = run(scholar, "refs", SEED)
            self.assertEqual((code, out), (4, ""))
            self.assertIn(f"EMPTY refs {SEED}", err)
        self.assertEqual(len(self.rows("refs", SEED)[0]), 1)

    def test_no_citing_papers_is_a_normal_answer(self) -> None:
        self.replies = [reply(data=[])]
        self.assertEqual(self.rows("cites", SEED), ([], ""))

    def test_both_directions_wait_for_s2(self) -> None:
        scholar.trip_breaker("s2-graph")
        for command in ("refs", "cites"):
            code, out, err = run(scholar, command, SEED)
            self.assertEqual((code, out), (3, ""))
            self.assertIn(f"DEFERRED {command} {SEED}", err)


class PaperTest(ScholarCase):
    def test_an_abstract_s2_lacks_comes_from_arxiv(self) -> None:
        entry = ENTRY.format("2401.99901v7", 2024, "<summary>They climb.</summary>")
        self.replies = [json.dumps({**PAPER, "abstract": None}).encode(), ATOM.format(entry).encode()]
        self.assertEqual(self.rows("paper", "arxiv:2401.99901")[0], [{**PRINTED, "abstract": "They climb."}])
        self.assertEqual(self.query()["id_list"], "2401.99901")

    def test_an_outage_is_not_the_same_as_not_found(self) -> None:
        for key, down, replies in (
            (SEED, "arxiv", [refused(404), refused(404)]),
            ("doi:10.1000/x", "s2-paper", [refused(404)]),
            ("s2:abc123", "s2-paper", []),
        ):
            with self.subTest(key=key):
                scholar.trip_breaker(down)
                self.replies = replies
                code, out, err = run(scholar, "paper", key)
                self.assertEqual((code, out), (5, ""))
                self.assertIn(f"UNAVAILABLE paper {key}: {down}: skipped after recent failures", err)

    def test_an_id_is_quoted_in_the_request(self) -> None:
        for key, path in (
            ("doi:10.1002/1<1::aid>3.0.co;2-#", "/works/doi:10.1002/1%3C1::aid%3E3.0.co%3B2-%23"),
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
        scholar.trip_breaker("s2-search")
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
