import json
import unittest

import evidence

from tests import FolderCase, run

TEXT = "The trial ran for two sum-\nmers. Yield rose from 12.5 to 19 kg per bed in 1,200 beds. BeanNet3 was not used."
QUOTE = "Yield rose from 12.5 to 19 kg per bed"
DOSE = "a dose of about 10⁶ cells in a share of 1/20 of the water"

HEADINGS = (
    "1   Introduction",
    "2Related Work",
    "III. DISCUSSION AND EXAMINATION OF THE RESULTS",
    "I Introduction",
    "IV Results",
    "VI DISCUSSION",
    "Materials & Methods",
    "Results/Discussion",
    "Results and Interpretation",
    "Statistical analysis",
    "Introduction1",
    "Résultats",
    "Discusión                                     judías más altas",
)
PROSE = (
    "Results show that the model",
    "Analysis of variance in X",
    "I model the data as a mixture",
    "a discussion",
    "results and interpretation of the data",
)
PAPER = "1 Introduction\n" + "a " * 1200 + "\n2 Methods\n" + "b " * 1200 + "\n3 Results\n"
LANDING_PAGE = "Background\nx\nMethods\ny\nResults\nz\n" + "w " * 1600 + "\nAnalysis of variance in X\n"

CLAIM = {"statement": "Yield rose.", "quote": QUOTE, "locator": None, "origin": "this_study", "context": {}}
RECORD = {
    "key": "arxiv:2401.00001",
    "source": {"authors": None, "year": None, "title": "T", "venue": None},
    "url": None,
    "access": "full_text",
    "study_type": "other",
    "question": None,
    "method": None,
    "limitations": [],
    "quality": {},
    "relevance": {"score": 5, "reason": "r"},
    "claims": [CLAIM],
}


def problem(statement: str, quote: str = QUOTE, access: str = "full_text", text: str = TEXT) -> str:
    return evidence.claim_problem({"statement": statement, "quote": quote}, text, access)


class QuoteTest(unittest.TestCase):
    def test_layout_and_typography_do_not_matter(self) -> None:
        self.assertEqual(problem("Yield went from 12.50 to 19 kg."), "")
        self.assertEqual(problem("The trial covered summers.", "ran for  two summers. Yield rose"), "")

    def test_a_quote_must_be_in_the_text_and_cut_between_words(self) -> None:
        for quote, text in (
            ("Yield fell from 19 to 12.5 kg per bed", TEXT),
            ("Yield rose from 12.5 to 1", TEXT),
            ("rose from 12.5 to 19 k", TEXT),
            ("from 12.5 to 19 kg per bed in 1", TEXT),
            ("5 to 19 kg per bed", TEXT),
            ("a dose of about 10", DOSE),
            ("6 cells in a share", DOSE),
            ("cells in a share of 1", DOSE),
            ("20 of the water", DOSE),
        ):
            with self.subTest(quote=quote):
                self.assertEqual(problem("It changed.", quote, text=text), "quote not in source")

    def test_a_quote_has_4_to_40_words(self) -> None:
        for quote in ("Yield rose from", "bean " * 41):
            self.assertEqual(problem("It changed.", quote, text=quote), "quote must be 4 to 40 words")

    def test_an_empty_text_supports_nothing(self) -> None:
        self.assertEqual(problem("Yield rose.", text=" \n"), "no source text")


class NumberTest(unittest.TestCase):
    def test_every_number_must_be_in_the_quote(self) -> None:
        for statement, expected in (
            ("Yield went from 12.5 to 21 kg.", "number not in quote: 21"),
            ("Yield doubled.", "number word not in quote: doubled"),
            ("Yield rose twentyfold.", "number word not in quote: twentyfold"),
            ("BeanNet3 raised yield.", "number word not in quote: beannet3"),
            ("Yield reached 19k kg.", "number word not in quote: 19k"),
            ("One trial of AlphaFold gave 19 kg.", ""),
        ):
            with self.subTest(statement=statement):
                self.assertEqual(problem(statement), expected)
        self.assertEqual(problem("There were 1200 beds.", "19 kg per bed in 1,200 beds"), "")

    def test_powers_match_however_they_are_printed(self) -> None:
        for power, printed in (("10⁶", "10^6"), ("10^6", "10⁶")):
            quote, text = f"a dose of {power} cells", f"a dose of {printed} cells"
            self.assertEqual(problem("The dose was 10⁶ cells.", quote, text=text), "")
            self.assertEqual(problem("The dose was 106 cells.", quote, text=text), "number not in quote: 106")
        for unit, printed in (("km²", "km^2"), ("km^2", "km²"), ("km2", "km²"), ("km²", "km 2"), ("km²", "km⁻²")):
            with self.subTest(unit=unit, printed=printed):
                quote = f"19 hives per {printed} of city"
                self.assertEqual(problem(f"It held 19 hives per {unit}.", quote, text=quote), "")

    def test_an_abstract_supports_no_number(self) -> None:
        self.assertEqual(problem("Yield rose.", access="abstract"), "")
        self.assertEqual(problem("It reached 19 kg.", access="abstract"), "quantitative claim from abstract only")


class TextTest(unittest.TestCase):
    def test_headings_are_told_from_prose(self) -> None:
        for line in HEADINGS + PROSE:
            with self.subTest(line=line):
                self.assertEqual(bool(evidence.body_headings(line)), line in HEADINGS)

    def test_a_landing_page_has_no_body(self) -> None:
        roman = PAPER.replace("1 I", "I I").replace("2 M", "II M").replace("3 R", "III R")
        for text in (PAPER, roman):
            self.assertEqual(evidence.text_problems(text, "Introduction", need_body=True), [])
        found = "no body sections found (background, methods, results; span 23)"
        self.assertEqual(evidence.text_problems(LANDING_PAGE, "Background", need_body=True), [found])

    def test_a_title_in_any_script_is_checked(self) -> None:
        for title in ("Пчёлы в городе и их мёд", "都市における養蜂の研究"):
            with self.subTest(title=title):
                self.assertEqual(evidence.text_problems(title + PAPER, title), [])
                self.assertEqual(evidence.text_problems(PAPER, title), ["title words mostly absent (0%)"])
        accents_lost = "Bienen in st¨adtischen G¨arten" + PAPER
        self.assertEqual(evidence.text_problems(accents_lost, "Bienen in städtischen Gärten"), [])


class RecordTest(FolderCase):
    def test_each_bad_field_is_named(self) -> None:
        for changes, error in (
            ({"limitations": None}, "record: limitations is missing, empty or of the wrong type"),
            ({"source": {**RECORD["source"], "year": "2024"}}, "source: year is missing, empty or of the wrong type"),
            ({"claims": [{**CLAIM, "quote": ""}]}, "claim 0: quote is missing, empty or of the wrong type"),
            ({"claims": ["text"]}, "claim 0 is not an object"),
            ({"access": "preview"}, "record: access is 'preview'"),
        ):
            with self.subTest(error=error):
                self.assertEqual(evidence.record_errors({**RECORD, **changes}), [error])
        self.assertEqual(evidence.record_errors([]), ["record is not an object"])

    def test_the_command_reports_each_failed_claim(self) -> None:
        text = self.write("text.txt", TEXT)
        for claims, expected in (
            ([CLAIM], (0, "1 of 1 claims pass\n", "")),
            (
                [CLAIM, {**CLAIM, "quote": "It fell"}],
                (1, "claim 1: quote must be 4 to 40 words\n1 of 2 claims pass\n", ""),
            ),
        ):
            record = self.write("record.json", json.dumps({**RECORD, "claims": claims}))
            self.assertEqual(run(evidence, record, "--text", text), expected)
