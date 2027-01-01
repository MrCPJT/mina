#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from decimal import Decimal
from pathlib import Path

REQUIRED, OPTIONAL = (str,), (str, type(None))
RECORD_FIELDS = {
    "key": REQUIRED,
    "source": (dict,),
    "url": OPTIONAL,
    "access": REQUIRED,
    "study_type": REQUIRED,
    "question": OPTIONAL,
    "method": OPTIONAL,
    "limitations": (list,),
    "quality": (dict,),
    "relevance": (dict,),
    "claims": (list,),
}
SOURCE_FIELDS = {"authors": OPTIONAL, "year": (int, type(None)), "title": REQUIRED, "venue": OPTIONAL}
CLAIM_FIELDS = {"statement": REQUIRED, "quote": REQUIRED, "locator": OPTIONAL, "origin": REQUIRED, "context": (dict,)}
MIN_QUOTE_WORDS, MAX_QUOTE_WORDS = 4, 40

MIN_CHARS = {"full_text": 3000, "abstract": 200}
TITLE_WINDOW, MIN_TITLE_AT_TOP, MIN_TITLE_FURTHER_ON = 8000, 0.7, 0.4
MAX_BLOCK_PAGE_CHARS = 20_000
BLOCK_MARKERS = (
    "recaptcha, verify you are human, are you a robot, enable javascript, access denied, just a moment, "
    "unusual traffic, cf-browser-verification"
).split(", ")

MIN_BODY_HEADINGS, MIN_HEADING_SPAN, MAX_HEADING_WORDS = 2, 2000, 7
BODY_HEADINGS = (
    "introduction, background, related work, literature review, method, methods, methodology, materials and methods, "
    "experiment, experiments, experimental, results, findings, discussion, conclusion, conclusions, limitations, "
    "case report, case presentation, evaluation, analysis, statistical analysis, study design, data analysis, "
    "approach, model, setup, methodes, resultats, introduccion, metodos, metodologia, resultados, discusion, "
    "conclusiones, pendahuluan, metode, hasil, pembahasan, kesimpulan, penutup, einleitung, ergebnisse, diskussion, "
    "fazit"
).split(", ")
HEADING = re.compile(
    r"(?:(?P<number>(?:\d+(?:\.\d+)*\.?|[ivx]+\.|[a-h][.)])\s*)|[ivx]+\s+)?(?P<words>[a-z][a-z &/-]*?)[0-9*]?\s*:?"
)
COLUMN_GAP = re.compile(r"\s{3,}")

PUNCTUATION = str.maketrans("‐‒–—−‘’“”", "-----''\"\"")
SUPERSCRIPT = re.compile(r"[¹²³⁰-ⁿ]+")
NUMBER = re.compile(r"(?<!\w)(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)(?:e[-+]?\d{1,4})?")
NAMED_NUMBER = re.compile(r"\b[^\W\d_]+\d\w*\b|\b\d[\d.,]*(?:k|bn)\b")
CARDINAL = (
    "zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
    "eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|dozen|hundred|thousand|million|billion"
)
MULTIPLIER = rf"(?:{CARDINAL}|many|several)"
NUMBER_WORDS = re.compile(
    rf"\b(?:(?:{CARDINAL})-(?:one|{CARDINAL})|one in (?:{CARDINAL})|{CARDINAL}|{MULTIPLIER}-?fold|dozens|hundreds|"
    r"thousands|millions|billions|halved|thirds?|quarters?|twice|thrice|"
    r"(?:half|(?:doubl|trebl|tripl|quadrupl)ed?)(?!-(?:blind|mask|dummy|negative|life|lives)))\b"
)


def normalise(text: str) -> str:
    text = SUPERSCRIPT.sub(r"^\g<0>", text)
    text = unicodedata.normalize("NFKC", text).translate(PUNCTUATION)
    text = re.sub(r"(?<!\d)\^", "", text)
    text = re.sub(r"([A-Za-z])-[^\S\n]*\n\s*([a-z])", r"\1\2", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def numbers_in(text: str) -> set[Decimal]:
    return {Decimal(number.replace(",", "")) for number in NUMBER.findall(normalise(text))}


def number_words_in(text: str) -> set[str]:
    text = normalise(text)
    return {*NUMBER_WORDS.findall(text), *NAMED_NUMBER.findall(text)}


def number_words_in_quote(quote: str) -> set[str]:
    joined = re.sub(r"(?<=[^\W\d_])[ -]+(?=\d)", "", normalise(quote))
    return number_words_in(quote) | number_words_in(joined)


def find_quote(quote: str, text: str) -> re.Match[str] | None:
    wanted = re.escape(normalise(quote))
    if not wanted:
        return None
    return re.search(rf"(?<![a-z0-9^])(?<!\d[.,/]){wanted}(?![a-z0-9^])(?![.,/]\d)", normalise(text))


def claim_problem(claim: dict, text: str, access: str) -> str:
    quote, statement = claim["quote"], claim["statement"]
    if not text.strip():
        return "no source text"
    if not MIN_QUOTE_WORDS <= len(quote.split()) <= MAX_QUOTE_WORDS:
        return f"quote must be {MIN_QUOTE_WORDS} to {MAX_QUOTE_WORDS} words"
    if not find_quote(quote, text):
        return "quote not in source"
    if missing := numbers_in(statement) - numbers_in(quote):
        return "number not in quote: " + ", ".join(sorted(map(str, missing)))
    if missing := number_words_in(statement) - number_words_in_quote(quote):
        return "number word not in quote: " + ", ".join(sorted(missing))
    if access == "abstract" and numbers_in(statement):
        return "quantitative claim from abstract only"
    return ""


def claim_id(key: str, claim: dict) -> str:
    text = "\n".join([key, normalise(claim["statement"]), normalise(claim["quote"])])
    return "c-" + hashlib.sha1(text.encode()).hexdigest()[:10]


def field_errors(value: object, fields: dict[str, tuple], where: str) -> list[str]:
    if not isinstance(value, dict):
        return [f"{where} is not an object"]
    return [
        f"{where}: {name} is missing, empty or of the wrong type"
        for name, kinds in fields.items()
        if name not in value or not isinstance(value[name], kinds) or (kinds == REQUIRED and not value[name])
    ]


def record_errors(record: dict) -> list[str]:
    if errors := field_errors(record, RECORD_FIELDS, "record"):
        return errors
    errors = field_errors(record["source"], SOURCE_FIELDS, "source")
    for number, claim in enumerate(record["claims"]):
        errors += field_errors(claim, CLAIM_FIELDS, f"claim {number}")
    if record["access"] not in MIN_CHARS:
        errors.append(f"record: access is {record['access']!r}")
    return errors


def record_problems(record: Path, text: Path) -> list[str]:
    if not text.is_file():
        return [f"there is no text/{text.name}, and a record needs the same name as its paper's text"]
    try:
        content = json.loads(record.read_text())
    except ValueError as err:
        return [f"the record is not JSON: {err}"]
    if errors := record_errors(content):
        return errors
    source = text.read_text(errors="replace")
    problems = [claim_problem(claim, source, content["access"]) for claim in content["claims"]]
    return [f"claim {number}: {problem}" for number, problem in enumerate(problems) if problem]


def body_heading(line: str) -> str | None:
    letters = unicodedata.normalize("NFKD", normalise(line))
    match = HEADING.fullmatch("".join(c for c in letters if not unicodedata.combining(c)).strip())
    words = re.sub(r"\s*[&/]\s*", " and ", match["words"]).split() if match else []
    if not words or len(words) > MAX_HEADING_WORDS:
        return None
    long_words = [word for word in line.split() if len(word) >= 4]
    title_case = long_words and all(word[0].isupper() for word in long_words)
    styled = match["number"] or line.isupper() or title_case
    names = (" ".join(words[:size]) for size in (3, 2, 1) if styled or size == len(words))
    return next((name for name in names if name in BODY_HEADINGS), None)


def body_headings(text: str) -> dict[str, int]:
    found: dict[str, int] = {}
    offset = 0
    for line in text.splitlines(keepends=True):
        for column in COLUMN_GAP.split(line.strip()):
            if heading := body_heading(column):
                found.setdefault(heading, offset)
        offset += len(line)
    return found


def text_problems(text: str, title: str, access: str = "full_text", need_body: bool = False) -> list[str]:
    problems = []
    body = normalise(text)
    if len(text) < MIN_CHARS[access]:
        problems.append(f"only {len(text)} characters")
    markers = [marker for marker in BLOCK_MARKERS if marker in body]
    if markers and len(text) < MAX_BLOCK_PAGE_CHARS:
        problems.append("looks like a block page: " + ", ".join(markers))
    if access == "full_text":
        name = normalise(title)
        words = re.findall(r"[a-z0-9]{4,}", name) or re.findall(r"[^\W_]{4,}", name)
        parts = body[:TITLE_WINDOW], body[len(body) // 4 :] if "\f" in text else body
        top, further_on = (sum(word in part for word in words) / max(len(words), 1) for part in parts)
        if not words:
            problems.append("no usable title to check against")
        elif top < MIN_TITLE_AT_TOP or further_on < MIN_TITLE_FURTHER_ON:
            problems.append(f"title words mostly absent ({top:.0%} at the top, {further_on:.0%} further on)")
    if need_body:
        headings = body_headings(text)
        span = max(headings.values(), default=0) - min(headings.values(), default=0)
        if len(headings) < MIN_BODY_HEADINGS or span < MIN_HEADING_SPAN:
            problems.append(f"no body sections found ({', '.join(sorted(headings)) or 'none'}; span {span})")
    return problems


def main() -> int:
    argparse.ArgumentParser(
        description="Check a record against the text of its paper. The plugin's hook runs this as each record is "
        "written, and passes the path on stdin."
    ).parse_args()
    record = Path(json.load(sys.stdin)["tool_input"]["file_path"])
    review = record.parent.parent
    in_review = record.parent.name == "records" and (review / "brief.md").is_file()
    problems = record_problems(record, review / "text" / f"{record.stem}.txt") if in_review else []
    for problem in problems:
        print(problem, file=sys.stderr)
    return 2 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
