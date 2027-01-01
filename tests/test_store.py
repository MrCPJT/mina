import argparse
import contextlib
import io
import json
import os
import re
import sqlite3
from pathlib import Path
from unittest import mock

import evidence
import fulltext
import scholar
import store

from tests import FolderCase, run

KEY, WEB_KEY = "arxiv:2401.00001", "url:https://lab.example/post"
TITLE = "Growing beans on a cold balcony"
QUOTE = "Yield rose from 12 to 19 kg per bed"
STATEMENT = "Yield went from 12 to 19 kg."
TEXT = f"{TITLE}\n\n{'Beans need light and water. ' * 80}{QUOTE} in the second summer. {'The rest is patience. ' * 80}"
SOURCE = {"authors": "Ada Okafor, Ben Lee", "year": 2024, "title": TITLE, "venue": None}
BLANK = {"url": None, "question": None, "method": None, "limitations": [], "quality": {}, "relevance": {}}


def claim(statement: str = STATEMENT, quote: str = QUOTE) -> dict:
    return {"statement": statement, "quote": quote, "locator": None, "origin": "this_study", "context": {}}


ID = evidence.claim_id(KEY, claim())
CITED = f"[[{ID}]]"


class StoreCase(FolderCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        lookup = mock.patch.object(scholar, "ask_openalex", side_effect=scholar.SourceDown("openalex: down"))
        self.lookup = lookup.start()
        self.addCleanup(lookup.stop)

    def store(self, *argv: object) -> tuple[int, str, str]:
        return run(store, *argv)

    def query(self, sql: str) -> list[tuple]:
        with contextlib.closing(sqlite3.connect("store.sqlite")) as db:
            return db.execute(sql).fetchall()

    def ingest(self, *claims: dict, key: str = KEY, access: str = "full_text", text: str = TEXT, **changes) -> tuple:
        with contextlib.redirect_stdout(io.StringIO()):
            fulltext.save(argparse.Namespace(key=key, out=self.folder / "text"), text, access, "test")
        fields = {
            "key": key,
            "source": SOURCE,
            "access": access,
            "study_type": "primary",
            "claims": claims or [claim()],
        }
        record = self.write("record.json", json.dumps({**BLANK, **fields, **changes}))
        return self.store("ingest", record, "--text", self.folder / f"text/{re.sub('[:/]', '_', key)}.txt")

    def packet(self, command: str, *flags: object) -> list[dict]:
        self.assertEqual(self.store(command, "review.md", "--out", "packet.jsonl", *flags)[0], 0)
        return [json.loads(line) for line in Path("packet.jsonl").read_text().splitlines()]

    def judge(self, names: list[str], verdict: str) -> Path:
        return self.rows([{"id": name, "verdict": verdict} for name in names], "verdicts.jsonl")


class StoreTest(StoreCase):
    def test_only_ingest_creates_a_store(self) -> None:
        path = Path.cwd() / "store.sqlite"
        for argv in (("report",), ("retraction", KEY), ("claims", KEY)):
            self.assertEqual(self.store(*argv), (f"no store at {path}", "", ""))
        self.assertIn("no such file: record.json", self.store("ingest", "record.json", "--text", "text.txt")[2])
        self.assertFalse(path.exists())
        self.assertEqual(
            self.ingest(), (0, f"STORED {KEY}: 1 passed, 0 rejected, access full_text\n", f"new store at {path}\n")
        )
        self.assertEqual(self.ingest()[2], "")

    def test_claims_and_events_are_append_only(self) -> None:
        self.ingest()
        for change in (
            "UPDATE claims SET quote = ''",
            "DELETE FROM claims",
            "UPDATE events SET value = ''",
            "DELETE FROM events",
        ):
            with self.subTest(change=change), self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                self.query(change)


class IngestTest(StoreCase):
    def test_a_claim_with_an_invented_quote_is_kept_as_rejected(self) -> None:
        code, out, err = self.ingest(claim(), claim("Yield fell.", "Yield fell from 19 to 12 kg"))
        self.assertEqual((code, out), (0, f"STORED {KEY}: 1 passed, 1 rejected, access full_text\n"))
        self.assertIn("quote not in source", err)
        self.assertIn("passed 1\trejected 1\tretraction unchecked", self.store("report")[1])
        row = {"id": ID, "key": KEY, **claim(), "paper": "Ada Okafor, Ben Lee 2024", "verdict": None}
        self.assertEqual([json.loads(line) for line in self.store("claims", KEY)[1].splitlines()], [row])

    def test_a_newer_extraction_replaces_the_claims_of_an_older_one(self) -> None:
        self.ingest()
        self.ingest(claim("Yield rose."))
        self.assertEqual([json.loads(self.store("claims", KEY)[1])["statement"]], ["Yield rose."])

    def test_the_ledgers_details_replace_the_extractors(self) -> None:
        entry = {
            "title": f"{TITLE} in spring",
            "authors": "Zoë Example",
            "year": 2023,
            "venue": None,
            "url": "https://s2.example",
        }
        typed = {"title": TITLE, "authors": "not stated", "year": 1987, "venue": "Bees"}
        for doi, url in ((None, "https://s2.example"), ("10.1000/beans", "https://doi.org/10.1000/beans")):
            self.write("ledger.json", json.dumps({"papers": {KEY: {**entry, "doi": doi}}}))
            self.ingest(source=typed, url="https://typed.example")
            stored = self.query("SELECT title, authors, year, venue, url FROM papers")
            self.assertEqual(stored, [(f"{TITLE} in spring", "Zoë Example", 2023, "Bees", url)])

    def test_the_store_holds_no_path_outside_the_review(self) -> None:
        self.ingest()
        self.assertEqual(self.query("SELECT text_path FROM papers"), [("text/arxiv_2401.00001.txt",)])

    def test_the_access_level_comes_from_the_saved_text(self) -> None:
        self.ingest(access="abstract")
        self.write("record.json", Path("record.json").read_text().replace('"abstract"', '"full_text"'))
        _, out, err = self.store("ingest", "record.json", "--text", "text/arxiv_2401.00001.txt")
        self.assertIn("0 passed, 1 rejected, access abstract", out)
        self.assertIn("note: record says full_text, fulltext.py saved abstract; using abstract", err)
        self.assertIn("quantitative claim from abstract only", err)

    def test_a_record_that_does_not_fit_is_refused(self) -> None:
        for changes, reason in (
            ({"study_type": None}, "REJECTED record.json: bad fields"),
            (
                {"key": "arxiv:2401.00002"},
                "REJECTED record.json: no matching arxiv_2401.00001.meta.json from fulltext.py",
            ),
        ):
            with self.subTest(reason=reason):
                self.ingest(**changes)
                code, _, err = self.store("ingest", "record.json", "--text", "text/arxiv_2401.00001.txt")
                self.assertEqual((code, err.splitlines()[-1]), (1, reason))

    def test_no_claim_passes_on_a_text_that_is_not_the_paper(self) -> None:
        _, out, err = self.ingest(text=f"{TITLE}. {QUOTE}.")
        self.assertIn("0 passed, 1 rejected", out)
        self.assertIn("only 69 characters", err)


class RetractionTest(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.ingest()

    def test_a_failed_lookup_leaves_the_paper_unchecked(self) -> None:
        self.assertEqual(self.store("retraction", KEY), (1, "", f"UNCHECKED {KEY}: openalex: down\n"))
        self.assertIn("retraction unchecked", self.store("report")[1])

    def test_openalex_is_asked_by_the_journal_doi_when_there_is_one(self) -> None:
        self.lookup.side_effect = [{"is_retracted": False}, {"is_retracted": True}]
        self.assertEqual(self.store("retraction", KEY)[1], f"{KEY}: retracted False (openalex)\n")
        self.write("ledger.json", json.dumps({"papers": {KEY: {"doi": "10.1000/beans"}}}))
        self.assertEqual(self.store("retraction", KEY)[1], f"{KEY}: retracted True (openalex)\n")
        works = [call.args[0] for call in self.lookup.call_args_list]
        self.assertEqual(works, ["/works/doi:10.48550/arXiv.2401.00001", "/works/doi:10.1000/beans"])
        self.assertIn("\tRETRACTED\t", self.store("report")[1])

    def test_a_web_page_stays_unchecked_until_someone_records_what_the_page_says(self) -> None:
        self.assertEqual(self.store("retraction", WEB_KEY), (1, "", f"UNCHECKED {WEB_KEY}: cannot look up {WEB_KEY}\n"))
        said = f"{WEB_KEY}: retracted False (the page itself)\n"
        self.assertEqual(self.store("retraction", WEB_KEY, "--set", "false", "--source", "the page itself")[1], said)
        self.lookup.assert_not_called()


class PacketTest(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.ingest()
        self.write("review.md", f"Yield rose to 19 kg {CITED}.\n**[inference]** It could rise again {CITED}.\n")

    def test_a_sentence_comes_with_the_source_and_not_the_extracted_statement(self) -> None:
        cited, inference = self.packet("packet-sentences")
        self.assertEqual(cited["statement"], f"Yield rose to 19 kg {CITED}.")
        self.assertEqual(inference["statement"], f"It could rise again {CITED}.")
        opening, _, found = cited["evidence"].partition(f"\n{ID}: ")
        self.assertEqual(opening, f"{TITLE}: {' '.join(TEXT.split())[:2500]}")
        self.assertIn(QUOTE.lower(), found)
        self.assertNotIn(STATEMENT, cited["evidence"])

    def test_judged_sentences_and_claims_are_left_out(self) -> None:
        first, second = self.packet("packet-sentences")
        self.assertEqual(self.packet("packet-sentences", "--judged", self.judge([first["id"]], "partial")), [second])
        (row,) = self.packet("packet-claims")
        self.assertEqual((row["id"], row["statement"]), (ID, STATEMENT))
        self.assertEqual(
            self.store("verdicts", self.judge([ID, "c-0"], "supported"))[1:],
            ("recorded 1 verdicts\n", "unknown claim c-0\n"),
        )
        self.assertEqual(self.packet("packet-claims"), [])

    def test_a_wrapped_or_abbreviated_sentence_stays_whole(self) -> None:
        for sentence in (
            "In the second\nsummer beds gave 19 kg",
            "Beans heal, says the U.S. Food Agency",
            "Beans did well vs. Control beds",
            "Beans did well near Mt. Etna",
        ):
            with self.subTest(sentence=sentence):
                self.write(
                    "review.md",
                    f"## Findings\n{sentence} {CITED}.\n## More\n- Beans need light.\n1. And rain.\n| Bed |\n",
                )
                statements = [row["statement"] for row in self.packet("packet-sentences")]
                self.assertEqual(statements, [f"{sentence} {CITED}.".replace("\n", " ")])
        self.write("review.md", f"Beans heal in the U.S. {CITED} and in Canada {CITED}.")
        self.assertEqual(len(self.packet("packet-sentences")), 1)

    def test_the_passage_surrounds_the_whole_quote(self) -> None:
        self.ingest(text=f"In the pilot, {QUOTE}ding. {TEXT}")
        (row,) = self.packet("packet-claims")
        self.assertIn("in the second summer", row["evidence"])
        self.assertNotIn("pilot", row["evidence"])


class CitecheckCase(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.ingest()
        self.store("verdicts", self.judge([ID], "supported"))
        self.store("retraction", KEY, "--set", "false", "--source", "publisher page")

    def check(self, review: str, *flags: object, verdict: str = "supported") -> tuple[int, str]:
        self.write("review.md", review)
        final = self.folder / "final.md"
        final.unlink(missing_ok=True)
        verdicts = self.judge([row["id"] for row in self.packet("packet-sentences")], verdict)
        code, _, err = self.store("citecheck", "review.md", "--sentences", verdicts, "--out", "final.md", *flags)
        self.assertEqual(final.exists(), code == 0)
        return code, err

    def assert_passes(self, review: str, *flags: object) -> None:
        self.assertEqual(self.check(review, *flags), (0, ""))

    def assert_fails(self, review: str, *problems: str, **options) -> None:
        with self.subTest(review=review):
            said = "\n".join([*problems, f"FAILED: {len(problems)} problems; nothing written\n"])
            self.assertEqual(self.check(review, **options), (1, said))


class ClaimCheckTest(CitecheckCase):
    REVIEW = f"Yield rose to 19 kg {CITED}."

    def test_a_checked_review_is_written_with_its_citation(self) -> None:
        self.assert_passes(self.REVIEW)
        self.assertTrue(Path("final.md").read_text().startswith("Yield rose to 19 kg (Okafor & Lee 2024).\n"))

    def test_a_claim_needs_a_place_in_the_store_a_verdict_and_a_retraction_check(self) -> None:
        self.assert_fails("Beans grow [[c-0123456789]].", "c-0123456789: unknown claim")
        self.ingest(key="doi:10.1/a")
        name = evidence.claim_id("doi:10.1/a", claim())
        missing = f"{name}: verifier verdict is missing", f"{name}: retraction of doi:10.1/a was not checked"
        self.assert_fails(f"Yield rose to 19 kg [[{name}]].", *missing)

    def test_a_claim_verdict_must_support_it_at_least_in_part(self) -> None:
        for verdict in ("unsupported", "could_not_check"):
            self.store("verdicts", self.judge([ID], verdict))
            self.assert_fails(self.REVIEW, f"{ID}: verifier verdict is {verdict}")
        self.store("verdicts", self.judge([ID], "partial"))
        self.assert_passes(self.REVIEW)
        self.assertEqual(self.store("verdicts", self.judge([ID], "yes"))[0], f"invalid verdict 'yes' for {ID}")

    def test_a_retracted_paper_cannot_be_cited(self) -> None:
        self.store("retraction", KEY, "--set", "true", "--source", "publisher page")
        self.assert_fails(self.REVIEW, f"{ID}: paper {KEY} is retracted")

    def test_a_retraction_recorded_by_hand_names_its_source(self) -> None:
        refusal = "--set needs --source, the place where you looked"
        self.assertEqual(self.store("retraction", KEY, "--set", "false")[0], refusal)

    def test_a_quote_must_still_be_in_the_saved_text(self) -> None:
        saved = self.folder / "text/arxiv_2401.00001.txt"
        saved.write_text(saved.read_text().replace(QUOTE, "Yield did not change"))
        self.assert_fails(self.REVIEW, f"{ID}: quote is not in the saved text")

    def test_a_claim_withdrawn_by_a_new_extraction_cannot_be_cited(self) -> None:
        self.ingest(claim("Yield rose."))
        self.assert_fails(self.REVIEW, f"{ID}: did not pass the checks")


class SentenceCheckTest(CitecheckCase):
    def test_a_cited_sentence_must_be_supported_as_it_now_stands(self) -> None:
        review = f"Yield rose to 19 kg {CITED}."
        for verdict in ("partial", "unsupported"):
            self.assert_fails(review, f"sentence verdict {verdict}: {review}", verdict=verdict)
        self.assert_passes(review)
        self.write("review.md", f"Yield always rises to 19 kg {CITED}.")
        err = self.store("citecheck", "review.md", "--sentences", "verdicts.jsonl", "--out", "final.md")[2]
        self.assertIn("sentence verdict missing: Yield always rises", err)

    def test_a_sentence_ends_after_its_claims_whatever_comes_next(self) -> None:
        for start in ("iNaturalist records fell", "Örebro gave less", "19 kg was the most"):
            second = f"{start} {CITED}."
            for first in (f"Beans like company {CITED}.", f"**Beans like company {CITED}.**"):
                verdict = f"sentence verdict unsupported: {second}"
                self.assert_fails(f"[inference] {first} {second}", verdict, verdict="unsupported")

    def test_a_quotation_must_be_in_a_source_cited_beside_it(self) -> None:
        self.assert_passes(f'They write that "{QUOTE}," and call it “a good year” {CITED}.')
        self.assert_passes(f'They write that "{QUOTE} {CITED}."')
        lacks = "sentence holds a quotation its sources lack (shade is the enemy of beans)"
        split = "sentence holds half a quotation, so keep each quotation in one sentence"
        for opening, closing in ('""', "“”"):
            sentence = f"They write that {opening}shade is the enemy of beans{closing} {CITED}."
            self.assert_fails(sentence, f"{lacks}: {sentence}")
            half = f"{QUOTE}{closing} {CITED}."
            self.assert_fails(f"They write: {opening}Beans heal. {half}", f"{split}: {half}")

    def test_a_cited_sentence_states_only_numbers_that_its_quotes_hold(self) -> None:
        for start, number in (
            ("Yield rose to 21 kg", "21"),
            ("Yield doubled", "doubled"),
            ("BeanNet4 raised yield to 19 kg", "beannet4"),
            ("Yield rose to 19k kg", "19k"),
        ):
            sentence = f"{start} {CITED}."
            self.assert_fails(sentence, f"sentence states a number its claims lack ({number}): {sentence}")
            sentence = f"[inference] {sentence}"
            self.assert_fails(sentence, f"inference states a number its claims lack ({number}): {sentence}")
        self.assert_passes(f"[inference] Yield could stay at 19 kg {CITED}.")

    def test_an_abstract_backs_no_number(self) -> None:
        self.ingest(claim("Yield rose."), claim(), access="abstract")
        sentence = f"Yield rose to 19 kg {CITED}."
        lacks = f"sentence states a number its claims lack (19): {sentence}"
        self.assert_fails(sentence, f"{ID}: did not pass the checks", lacks)

    def test_a_unit_matches_when_the_saved_text_splits_it(self) -> None:
        split = claim("Yield was high.", "Yield in three plots was 19 kg per km 2")
        self.ingest(split, text=f"{TEXT} {split['quote']}.")
        name = evidence.claim_id(KEY, split)
        self.store("verdicts", self.judge([name], "supported"))
        self.assert_passes(f"Yield in three plots was 19 kg per km² [[{name}]].")

    def test_an_uncited_sentence_states_no_number(self) -> None:
        for sentence in (
            "Yield rose by 58%.",
            "Yield doubled.",
            "Yield rose tenfold.",
            "It rose three times.",
            "Yield trebled.",
            "Losses are halving.",
            "Yield rose by _58_ kg.",
            "Losses hovered round 58%.",
            "| Covered | 58 |",
        ):
            self.assert_fails(sentence, f"number without a claim: {sentence}")
        self.assert_fails("## 2.5 times more beans", "number without a claim: 2.5 times more beans")
        self.assert_fails("## 2. Yield rose by 58%", "number without a claim: Yield rose by 58%")
        dated = "Beans grew (2019)."
        self.assert_fails(dated, "hand-typed citation: Beans grew (2019)", f"number without a claim: {dated}")
        self.assert_fails(
            "[inference] Beans like company.", "inference names no claims: [inference] Beans like company."
        )
        self.assert_passes(
            "### 3.1 Waiting times\n\n### 3.2 eDNA in ponds\n\nAlphaFold is a model. This is round 2. "
            "A double-blind trial hides the half-life. "
            f"It rose to 19 kg. {CITED} No trial since 2019. The mark [inference] is ours."
        )
        self.assertEqual(len(self.packet("packet-sentences")), 1)

    def test_names_and_years_of_the_briefs_question_need_no_claim(self) -> None:
        self.write(
            "brief.md", "COVID-19, GPT-4 and type 2 diabetes, 2018–2026\n\n## Inclusion criteria\n\nAt least 58 beds\n"
        )
        self.assert_passes(
            "# Beans after COVID-19\n\nGAP: No trial asks GPT-4 about type 2 diabetes.\n\nThis covers 2018 to 2026."
        )
        self.assert_passes(f"Yield rose to 19 kg after COVID-19 {CITED}.")
        for sentence in ("Yield rose by 19 kg.", "Yield rose by 2%.", "Yield rose by 2 kg.", "Yield rose in 58 beds."):
            self.assert_fails(sentence, f"number without a claim: {sentence}")

    def test_the_reliability_section_holds_measured_numbers_and_no_claims(self) -> None:
        found = "gold 5: found 4 (80%); 95% interval for found: 38% to 96%\n"
        measured = "--reliability", self.write("reliability.txt", found)
        lacks = "reliability number not in the measured results"
        self.assert_fails("## Reliability\n\nRecall was 80%.", f"{lacks} (80): Recall was 80%.")
        for interval in ("95% interval 38–96%", "95% CI 38% to 96%", "95 per cent confidence interval 38–96%"):
            self.assert_passes(f"## Reliability\n\n### Recall\n\nRound 1 recall was 80% ({interval}).", *measured)
        err = self.check("## Reliability\n\nRecall was 95%.", *measured)[1]
        self.assertIn(f"{lacks} (95): Recall was 95%.", err)
        cites = "claim cited in the Reliability section, which holds measured results only: Beans heal"
        self.assert_fails(f"## Reliability\n\nBeans heal {CITED}.", f"{cites} {CITED}.")


class TypingTest(CitecheckCase):
    def test_a_claim_id_has_one_form(self) -> None:
        for marker in ("[[c-abcdef0123, c-fedcba9876]]", "[[c-abcdef012]]", "[[c-ABCDEF0123]]", "c-abcdef0123"):
            problem = f"malformed claim ID, write [[c-xxxxxxxxxx]] once for each claim: {marker}"
            self.assertIn(problem, self.check(f"Beans heal {marker}.")[1])

    def test_a_citation_is_never_typed_by_hand(self) -> None:
        self.write("brief.md", "Beans in 2024, 2020, 0.2024, 2000, 2048\n")
        for typed in (
            "Beans grow (Okafor 2024)",
            "Beans grow (Okafor, C., & Lee, D., 2024)",
            "Beans grow (Okafor 2020; Lee 2024)",
            "Beans grow (Okafor 2024, table two)",
            "Beans grow (see Özdemir 2024 for a review)",
            "Beans grow [Okafor 2024]",
            "Beans grow [@okafor2024]",
            "Okafor and colleagues (2024)",
            "The Okafor study (2024)",
            "- Okafor, C. (2024)",
            "Beans grow \\cite {okafor2024}",
            "Özdemir et al",
            "ÖZDEMIR ET. AL",
        ):
            self.assert_fails(f"{typed}. Nature.", f"hand-typed citation: {typed}")
        self.assert_fails("Beans grow, say **Okafor et al.**\n(2024).", "hand-typed citation: Okafor et al. (2024)")
        self.assert_passes("Beans grow (in Europe) since 2020. The mark [inference] came in 2024.")
        self.assert_passes("Beans grow (p = 0.2024), in most beds (n = 2020, all sown) and on rain (about 2024 mm).")
        self.assert_passes("Beans cost little (£2000) and fill long prompts (2048, all told).")

    def test_a_link_is_never_typed_by_hand(self) -> None:
        self.write("brief.md", "10.1000 2401.00001\n")
        for typed in (
            "https://doi.org/10.1000/beans",
            "10.1000/beans",
            "arXiv:2401.00001",
            "www.beans.example",
            "github.com/okafor/beans",
            "[this](beans.html)",
        ):
            problem = f"hand-typed link, DOI or arXiv reference: {typed}"
            self.assert_fails(f"Beans grow well, {typed} says.", problem)

    def test_a_code_fence_hides_nothing(self) -> None:
        self.assert_fails("```\nYield rose by 58%.\n```", "code fence in the review; its contents cannot be checked")


class FinalReviewTest(CitecheckCase):
    def test_a_gap_is_printed_without_its_search_lines(self) -> None:
        gap = "GAP: No trial covers winter.\nWHY_IT_MATTERS: Winters are long.\nQUERIES: Okafor (2020) | 58% beans\n"
        self.assert_passes(f"{gap}CHALLENGED: holds\n\nNo search closed it.")
        printed = "No trial covers winter.\nWinters are long.\n\nNo search closed it.\n"
        self.assertTrue(Path("final.md").read_text().startswith(printed))

    def test_inferences_and_uncited_sentences_are_listed_for_the_reader(self) -> None:
        inference = f"[inference] Yield could stay at 19 kg {CITED}."
        self.assert_passes(f"Yield rose to 19 kg {CITED}. Three of the four trials failed.\n\n{inference}")
        listed = Path("final.md.uncited.txt").read_text()
        self.assertEqual(listed, f"no verdict\tThree of the four trials failed.\nsupported\t{inference}\n")


class RenderTest(StoreCase):
    PAPERS = {
        "c-0000000001": (
            KEY,
            "One thing",
            2024,
            "Ada Lovelace, Bob Stone",
            "NeurIPS",
            "https://arxiv.org/abs/2401.00001",
        ),
        "c-0000000002": ("doi:10.1/b", "Another thing", 2024, "Grace Lovelace, Bob Stone", None, None),
        "c-0000000003": (WEB_KEY, "Our new | test", 2025, "Example Lab", "Lab blog", "https://lab.example/post?a"),
        "c-0000000004": ("url:https://lab.example/note", "A bare note", None, None, None, None),
    }

    def render(self, review: str) -> str:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.closing(store.connect(create=True)) as db:
            for name, paper in self.PAPERS.items():
                db.execute(
                    "INSERT INTO papers (key, title, year, authors, venue, url) VALUES (?, ?, ?, ?, ?, ?)", paper
                )
                db.execute("INSERT INTO claims (id, key, statement, quote) VALUES (?, ?, '', '')", (name, paper[0]))
            return store.render(db, review)

    def test_papers_of_one_author_and_year_are_told_apart_and_named_once(self) -> None:
        one, two = "[[c-0000000001]]", "[[c-0000000002]]"
        final = (
            "One (Lovelace & Stone 2024). Two (Lovelace & Stone 2024; Lovelace & Stone 2024b).\n\n## References\n\n"
            "- Ada Lovelace, Bob Stone (2024). One thing. NeurIPS. https://arxiv.org/abs/2401.00001\n"
            "- Grace Lovelace, Bob Stone (2024b). Another thing. doi:10.1/b\n"
        )
        self.assertEqual(self.render(f"One {one}. Two {one} {two} {one}."), final)

    def test_web_pages_are_kept_apart_from_papers(self) -> None:
        final = (
            "One (Example Lab 2025, web). Two (Unknown n.d., web).\n\n## References\n\n\n"
            "## Web sources\n\nPages found by web search. They are not peer-reviewed papers.\n\n"
            "| Cited as | Page | Published by |\n|---|---|---|\n"
            "| Example Lab 2025, web | [Our new / test](https://lab.example/post?a) | Lab blog |\n"
            "| Unknown n.d., web | [A bare note](https://lab.example/note) | not stated |\n"
        )
        self.assertEqual(self.render("One [[c-0000000003]]. Two [[c-0000000004]]."), final)

    def test_a_title_adds_no_link_picture_or_script(self) -> None:
        paper = ("doi:10.1/c", "CO<sub>2</sub> <img src=x> ![x](y) <script>", 2024, "Ada [Li](z)", None, None)
        page = ("url:https://lab.example/x", "[PDF] Bees ![x", 2024, "Lab", None, None)
        with mock.patch.object(self, "PAPERS", {"c-0000000005": paper, "c-0000000006": page}):
            final = self.render("One [[c-0000000005]]. Two [[c-0000000006]].")
        self.assertIn("One ([Li&#93;(z) 2024).", final)
        self.assertIn("CO<sub>2</sub> &lt;img src=x> ![x&#93;(y) &lt;script>.", final)
        self.assertIn("[&#91;PDF&#93; Bees !&#91;x](https://lab.example/x)", final)

    def test_a_label_names_two_authors_at_most(self) -> None:
        for authors, label in (
            ("Ada Lovelace", "Lovelace 2024"),
            ("World Health Organization", "World Health Organization 2024"),
            ("Lovelace et al.", "Lovelace et al. 2024"),
            ("A. Lovelace, B. Stone, C. Ng", "Lovelace et al. 2024"),
            (None, "Unknown 2024"),
        ):
            with self.subTest(authors=authors):
                self.assertEqual(store.paper_label({"key": KEY, "authors": authors, "year": 2024}), label)
