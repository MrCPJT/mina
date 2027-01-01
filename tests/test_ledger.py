import json

import ledger

from tests import FolderCase, run

BLOG_A = {"key": None, "title": "Challenges in keeping bees in cities"}
BLOG_B = {"key": None, "title": "An open-source mapping tool for river surveys"}
CITED = {"key": "arxiv:2401.00002", "title": "Growing beans on a cold balcony: Concept and an outdoor trial"}
CITATION = {"key": "s2:1", "title": "2024. Growing beans on a cold balcony: concept and an outdoor trial"}


def key(n: int) -> str:
    return f"arxiv:2401.{n:05d}"


def paper(n: int, **fields) -> dict:
    return {"key": key(n), "arxiv": f"2401.{n:05d}", "title": f"A long enough title number {n}", **fields}


PAPERS = [
    paper(1, decision="include", origins=["known", "finder:r1"]),
    paper(2, decision="include", status="extracted", origins=["finder:r1"]),
    paper(3, decision="unclear", origins=["links:r1"]),
    paper(4, decision="exclude", origins=["finder:r1"]),
]


class LedgerCase(FolderCase):
    def setUp(self) -> None:
        super().setUp()
        self.store(PAPERS)

    def store(self, papers: list[dict]) -> None:
        self.path = self.write("ledger.json", json.dumps({"papers": {paper["key"]: paper for paper in papers}}))

    def stored(self) -> dict:
        return json.loads(self.path.read_text())["papers"]

    def ledger(self, command: str, *argv: object) -> tuple[int, str, str]:
        return run(ledger, command, self.path, *argv)


class IndexTest(FolderCase):
    def test_a_paper_is_found_by_its_key_any_id_or_its_title(self) -> None:
        index = ledger.Index(
            {key(1): {"title": "A first paper on one thing", "doi": "10.1/ABC"}, "hand": {"title": "x"}}
        )
        for row, found in (
            ({"key": key(1), "title": "Other words entirely here"}, key(1)),
            ({"key": "s2:9", "doi": "10.1/abc"}, key(1)),
            ({"key": None, "title": "A First Paper, on One Thing."}, key(1)),
            ({"key": "hand"}, "hand"),
            (BLOG_A, None),
            ({"key": None, "title": "x"}, None),
        ):
            with self.subTest(row=row):
                self.assertEqual(index.find(row), found)

    def test_a_leading_citation_year_is_not_part_of_a_title(self) -> None:
        self.assertEqual(ledger.Index({CITED["key"]: CITED}).find(CITATION), CITED["key"])
        for title, expected in (
            (" 2023b. Do beans climb in winter?", "dobeansclimbinwinter"),
            ("2024 in review", "2024inreview"),
            ("Surveys of 2024. A summary", "surveysof2024asummary"),
            ("3024. Far future", "3024farfuture"),
            ("2024.", "2024"),
        ):
            with self.subTest(title=title):
                self.assertEqual(ledger.norm_title(title), expected)


class IngestTest(LedgerCase):
    def ingest(self, rows: list[dict], start: list[dict] = ()) -> dict:
        self.store(start)
        self.said = self.ledger("ingest", self.rows(rows), "--origin", "finder:r1:q", "--round", 1)[1:]
        return self.stored()

    def test_the_origin_flag_fills_in_for_a_row_that_has_none(self) -> None:
        papers = self.ingest([paper(1), paper(2, origin="links:r1")])
        self.assertEqual([paper["origins"] for paper in papers.values()], [["finder:r1:q"], ["links:r1"]])

    def test_an_unknown_decision_becomes_pending(self) -> None:
        entry = self.ingest([paper(1, decision="maybe")])[key(1)]
        self.assertEqual((entry["decision"], entry["note"]), ("pending", "invalid decision 'maybe'"))

    def test_a_later_row_fills_gaps_and_replaces_only_the_decision(self) -> None:
        start = paper(
            1, doi="10.1/a", year=2024, venue="", abstract="Real.", status="kept", decision="include", round=0
        )
        changes = {"title": "Another title", "doi": "10.1/b", "year": 2025, "venue": "Bees", "abstract": ""}
        entry = self.ingest([{**start, **changes, "decision": "exclude"}], [start])[key(1)]
        self.assertEqual({name: entry[name] for name in start}, {**start, "venue": "Bees", "decision": "exclude"})

    def test_a_new_decision_clears_the_old_exclusion_code(self) -> None:
        start = [paper(1, decision="exclude", code="E1", status="screened")]
        entry = self.ingest([paper(1, decision="include", code=None)], start)[key(1)]
        self.assertEqual((entry["decision"], entry.get("code")), ("include", None))

    def test_a_web_summary_never_replaces_an_abstract(self) -> None:
        real, summary = paper(1, abstract="Real.", source="arxiv"), paper(1, abstract="Summary.", source="web")
        for rows in ([real, summary], [summary, real]):
            self.assertEqual(self.ingest(rows)[key(1)]["abstract"], "Real.")

    def test_the_openalex_year_replaces_one_that_is_far_off(self) -> None:
        s2 = paper(1, doi="10.1/a", year=2006, source="s2")
        openalex = {**s2, "year": 2002, "source": "openalex"}
        near, other = {**openalex, "year": 2005}, {**openalex, "doi": "10.1/b"}
        for rows, year in (([s2, openalex], 2002), ([openalex, s2], 2002), ([s2, near], 2006), ([s2, other], 2006)):
            with self.subTest(rows=rows):
                self.assertEqual(self.ingest(rows)[key(1)]["year"], year)

    def test_a_decision_goes_to_its_own_key_when_another_paper_holds_that_id(self) -> None:
        journal = {"key": "doi:10.1/abc", "doi": "10.1/abc", "title": "The title in the journal"}
        rows = [{"key": key(1), "decision": "include"}, {"key": journal["key"], "decision": "exclude"}]
        papers = self.ingest(rows, [journal, paper(1, doi="10.1/abc")])
        self.assertEqual([papers[row["key"]]["decision"] for row in rows], ["include", "exclude"])

    def test_papers_without_an_id_are_matched_by_title(self) -> None:
        papers = self.ingest([BLOG_A, BLOG_B, {**BLOG_A, "title": BLOG_A["title"].upper() + "."}])
        self.assertEqual(self.said[0], "added 2, merged 1, total 2\n")
        self.assertEqual([paper["title"] for paper in papers.values()], [BLOG_A["title"], BLOG_B["title"]])

    def test_a_row_keeps_its_key_or_takes_its_first_id(self) -> None:
        title = "A first paper on one thing"
        for row, expected in (
            ({"key": "url:https://x.org/a", "title": title}, ["url:https://x.org/a"]),
            ({"doi": "10.1/abc", "title": title}, ["doi:10.1/abc"]),
            ({"key": None, "title": "Short"}, []),
        ):
            self.assertEqual(list(self.ingest([row])), expected)
        self.assertIn("skipped a row that lacks a title", self.said[1])

    def test_a_key_that_the_shell_would_act_on_is_refused(self) -> None:
        for sign in (" ", "$(ls)", "`ls`", '"', "\\", "\n", "\x1b"):
            with self.subTest(sign=sign):
                self.assertEqual(self.ingest([{"key": f"url:https://x.org/{sign}", "title": "Bees"}]), {})
                self.assertIn("safe in a shell: url:https://x.org/", self.said[1])


class ExpectTest(LedgerCase):
    def test_a_batch_merges_only_with_the_keys_that_were_sent(self) -> None:
        sent = [paper(1, status="found"), paper(2, status="found")]
        first, second = {"key": key(1), "decision": "include"}, {"key": key(2), "decision": "exclude"}
        for rows, said in (
            ([first, second], ""),
            ([first], "nothing merged: 0 unknown and 1 absent keys"),
            ([first, second, paper(3)], "nothing merged: 1 unknown and 0 absent keys"),
            ([first, {**second, "key": "arxiv:02"}], "nothing merged: 1 unknown and 1 absent keys"),
        ):
            with self.subTest(said=said):
                self.store(sent)
                code, _, err = self.ledger("ingest", self.rows(rows), "--expect", self.rows(sent, "sent.jsonl"))
                self.assertEqual(code, int(bool(said)))
                self.assertIn(said, err)
                self.assertEqual(self.stored()[key(1)]["status"], "found" if said else "screened")
                self.assertEqual(self.stored()[key(1)].get("origins", []), [])


class CommandTest(LedgerCase):
    def test_only_ingest_accepts_a_missing_ledger(self) -> None:
        rows = self.rows([paper(1)])
        self.path.unlink()
        for argv in (
            ("recall", rows),
            ("list",),
            ("stats",),
            ("sample", "--n", 5),
            ("agreement", rows),
            ("set", key(1), "note=x"),
        ):
            with self.subTest(command=argv[0]):
                self.assertEqual(self.ledger(*argv), (f"no ledger at {self.path}", "", ""))
        self.assertEqual(self.ledger("ingest", rows)[0], 0)
        self.assertEqual(list(self.stored()), [key(1)])

    def test_list_filters_and_puts_the_best_first(self) -> None:
        both = {"status": "screened", "decision": "include"}
        others = [paper(3, **both, score=9), paper(4, **both, score=8)]
        others[0]["decision"], others[1]["status"] = "exclude", "extracted"
        self.store([paper(1, **both, score=6), paper(2, **both, score=9), *others])
        lines = self.ledger("list", "--status", "screened", "--decision", "include")[1].splitlines()
        self.assertEqual([line.split("\t")[0] for line in lines], [key(2), key(1)])

    def test_stats_count_a_paper_once_for_each_kind_of_origin(self) -> None:
        self.store([paper(1, origins=["known", "finder:r1:a", "finder:r1:b"]), paper(2, origins=["finder:r2"])])
        self.assertIn("origin: finder 2, known 1\n", self.ledger("stats")[1])

    def test_set_refuses_an_unknown_status(self) -> None:
        self.assertEqual(self.ledger("set", key(1), "status=kept", "score=7"), (0, "", ""))
        self.assertIn("status must be one of", self.ledger("set", key(1), "status=done")[0])
        self.assertEqual([self.stored()[key(1)][name] for name in ("status", "score")], ["kept", 7])


class RecallTest(LedgerCase):
    def test_missed_papers_are_named_only_on_request(self) -> None:
        by_title = {"key": "s2:x", "title": paper(4)["title"].upper()}
        gold = self.rows([paper(1), paper(2), paper(3), by_title, paper(20)])
        shares = "gold 5: found 4 (80%), included or unclear 3 (60%), extracted 1 (20%)"
        counts = f"{shares}; 95% interval for found: 38% to 96%\n"
        self.assertEqual(self.ledger("recall", gold), (0, counts, ""))
        self.assertEqual(self.ledger("recall", gold, "--titles")[1], f"{counts}missed\t{paper(20)['title']}\n")

    def test_a_paper_that_only_the_brief_named_was_not_found(self) -> None:
        self.store([paper(1, origins=["known"]), paper(2, origins=["known", "finder:r1"])])
        self.assertIn("gold 2: found 1 (50%)", self.ledger("recall", self.rows([paper(1), paper(2)]))[1])

    def test_a_small_gold_file_gives_a_wide_interval(self) -> None:
        self.assertIn("found 1 (100%)", self.ledger("recall", self.rows([paper(1)]))[1])
        self.assertIn("found: 21% to 100%", self.ledger("recall", self.rows([paper(1)]))[1])
        self.assertIn("found: 0% to 79%", self.ledger("recall", self.rows([paper(20)]))[1])

    def test_an_empty_gold_file(self) -> None:
        self.assertEqual(self.ledger("recall", self.rows([]))[1], "gold file is empty\n")


class AgreementTest(LedgerCase):
    def setUp(self) -> None:
        super().setUp()
        excluded = [paper(n, decision="exclude", status="screened") for n in range(1, 5)]
        self.store([*excluded, paper(5, decision="include")])

    def second(self, *decisions: str, extra: tuple = ()) -> str:
        rows = [{"key": key(n), "decision": decision} for n, decision in enumerate(decisions, 1)]
        return self.rows([*rows, *extra])

    def test_a_second_decision_is_stored_beside_the_first_and_can_be_applied_again(self) -> None:
        rows = self.second("include", "exclude", "unclear", "exclude", "include")
        said = (
            "first -> second: exclude->exclude 2, exclude->include 1, exclude->unclear 1, include->include 1\n"
            "disagreement rate on exclusions: 2/4 = 50%\n"
            f"rescued\t{key(1)}\tinclude\t{paper(1)['title']}\n"
            f"rescued\t{key(3)}\tunclear\t{paper(3)['title']}\n"
        )
        self.assertEqual(self.ledger("agreement", rows), (0, said, ""))
        for _ in range(2):
            self.assertEqual(self.ledger("agreement", rows, "--apply"), (0, f"{said}applied 5 second decisions\n", ""))
            entry = self.stored()[key(1)]
            self.assertEqual(
                [entry[name] for name in ("decision", "first_decision", "rechecked")], ["include", "exclude", True]
            )

    def test_a_pending_second_decision_is_left_out_of_the_rate(self) -> None:
        self.assertIn("exclusions: 1/1 = 100%\n", self.ledger("agreement", self.second("include", "pending"))[1])

    def test_one_unmatched_row_stops_the_rest_from_being_applied(self) -> None:
        extra = {"key": "arxiv:renamed", "decision": "include"}, {"key": key(5), "decision": "Include"}
        before = self.stored()
        code, out, err = self.ledger("agreement", self.second("include", extra=extra), "--apply")
        self.assertEqual(code, 1)
        self.assertNotIn("applied", out)
        self.assertEqual(self.stored(), before)
        unmatched = f"unmatched\tarxiv:renamed\tnot in the ledger\nunmatched\t{key(5)}\tno valid decision\n"
        self.assertEqual(err, f"{unmatched}2 rows were not compared; nothing applied\n")


class SampleTest(LedgerCase):
    def sample(self, *flags: object) -> list[dict]:
        return [json.loads(line) for line in self.ledger("sample", "--n", 50, *flags)[1].splitlines()]

    def test_a_sample_is_blind_and_skips_rechecked_papers(self) -> None:
        self.store([paper(1, decision="exclude", score=2), paper(2, decision="unclear"), paper(3)])
        self.ledger("ingest", self.rows([{"key": key(2), "decision": "exclude", "rechecked": True}]))
        self.assertEqual(self.sample(), [paper(1)])

    def test_a_sample_can_keep_to_one_round(self) -> None:
        self.store([paper(n, decision="exclude", round=1 + n % 2) for n in range(20)])
        self.assertEqual(sorted(row["key"] for row in self.sample("--round", 2)), [key(n) for n in range(1, 20, 2)])
        self.assertEqual(len(self.sample()), 20)
