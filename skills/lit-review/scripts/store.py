#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scholar
from evidence import (
    MIN_QUOTE_WORDS,
    MULTIPLIER,
    claim_id,
    claim_problem,
    find_quote,
    normalise,
    number_words_in,
    number_words_in_quote,
    numbers_in,
    record_errors,
    text_problems,
)
from ledger import load, now, read_rows, show, warn

HELP = "store.sqlite, ledger.json and brief.md live in the review folder, so run every command from there"
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
  key TEXT PRIMARY KEY, title TEXT, year INTEGER, authors TEXT, venue TEXT, url TEXT, access TEXT, text_path TEXT
);
CREATE TABLE IF NOT EXISTS claims (
  id TEXT PRIMARY KEY, key TEXT NOT NULL REFERENCES papers(key), statement TEXT NOT NULL, quote TEXT NOT NULL,
  locator TEXT, origin TEXT, context TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id TEXT REFERENCES claims(id), key TEXT, kind TEXT NOT NULL,
  value TEXT NOT NULL, note TEXT, at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS claims_no_update BEFORE UPDATE ON claims
  BEGIN SELECT RAISE(ABORT, 'claims are append-only'); END;
CREATE TRIGGER IF NOT EXISTS claims_no_delete BEFORE DELETE ON claims
  BEGIN SELECT RAISE(ABORT, 'claims are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE VIEW IF NOT EXISTS current_papers AS SELECT *,
  (SELECT value FROM events WHERE key = papers.key AND kind = 'retraction' ORDER BY id DESC LIMIT 1) AS retracted
  FROM papers;
CREATE VIEW IF NOT EXISTS current_claims AS SELECT *,
  (SELECT value FROM events WHERE claim_id = claims.id AND kind = 'gate' ORDER BY id DESC LIMIT 1) AS gate,
  (SELECT value FROM events WHERE claim_id = claims.id AND kind = 'verdict' ORDER BY id DESC LIMIT 1) AS verdict
  FROM claims JOIN current_papers USING (key);
"""

VERDICTS = {"supported", "partial", "unsupported", "could_not_check"}
CITABLE = {"supported", "partial"}
PASSAGE_CHARS, OPENING_CHARS = 4000, 2500

MARKER = re.compile(r"\[\[(c-[0-9a-f]{10})\]\]")
MALFORMED_MARKER = re.compile(r"\[\[[^\]\n]*\]*|\bc-[0-9a-f]{6}\w*", re.IGNORECASE)
TYPED_CITATION = re.compile(
    r"(?:\S+ ){0,3}[(\[{][^()\[\]{}]*(?:\b(?-i:[^\W\d_a-z])[\w'’.-]*,? (?:19\d|20[0-3])\d\b|"
    r"(?<![\d.=£$€])(?<!= )(?:19\d|20[0-3])\d[a-z]?(?=\s?[,;:()\[\]{}]))(?:[^()\[\]{}]*[)\]}])?|\S+ et\.? al\b",
    re.IGNORECASE,
)
MARKUP = re.compile(r"<(?=[a-z/!?])(?!/?(?:i|b|em|sub|sup)>)|\](?=[(\[:])", re.IGNORECASE)
TYPED_LINK = re.compile(
    r"\S*(?:\]\(|\b(?:https?://|www\.|[\w-]+\.[a-z]{2,}/|arxiv:\d|10\.\d{4,}/))\S*", re.IGNORECASE
)
GROUP_AUTHOR = re.compile(
    r"\b(?:jr|of|for|and|organi[sz]ation|collaborat\w+|consortium|group|team|network|investigators)\b", re.IGNORECASE
)

INFERENCE = re.compile(r"^[*_]{0,2}\[inference\][*_]{0,2}")
SEARCH_LINE = re.compile(r"(?m)^[ \t]*(?:QUERIES|CHALLENGED):.*\n?")
GAP_LABEL = re.compile(r"(?m)^[ \t]*(?:GAP|WHY_IT_MATTERS): *")
RELIABILITY = re.compile(r"##?\s*reliability", re.IGNORECASE)
HEADING_NUMBER = re.compile(r"^#+\s*(?:\d+\.[\d.]*\s+(?![a-z]+\b))?")
QUOTATION = re.compile(r'["“]([^"“”]+)["”]')
LIST_MARK = re.compile(r"^(?:[-*>]|\d+[.)])\s+")
TABLE_RULE = re.compile(r"\|[\s:|-]+")
WRAPPED_LINE = re.compile(r"(?m)^(?![ \t]*[#|])(.+)\n(?![ \t]*(?:$|[#|]|[-*+] |\d+[.)] |[A-Z_]+:))")
SENTENCE_END = re.compile(
    r"(?<=\]\][.!?])[*_]{0,2}\s+(?!\s|[a-z]+\b)|"
    r"(?<=[.!?])(?<!\.[A-Za-z]\.)(?<!\b(?:vs|al|cf|Dr|St|Mt)\.)\s+(?=[*_]{0,2}[A-Z\[])"
)

DIGIT_WORD = re.compile(r"(?:[^\W\d]+(?:[- ](?=\d{1,3}\b))?)?\d(?:[.,]?\w)*%?")
SCALE_WORD = re.compile(
    rf"\b(?:dozens?|hundreds?|thousands?|millions?|billions?|{MULTIPLIER}(?:-?fold| times)|halved|halving|twice|thrice|"
    r"(?:half|(?:doubl|trebl|tripl|quadrupl)(?:ed?|ing))(?!-(?:blind|mask|dummy|negative|life|lives))|"
    r"percent|per cent|thirds?|quarters?)\b",
    re.IGNORECASE,
)
YEAR_OR_ROUND = re.compile(
    r"\b(?:in|since) (?:19|20)\d{2}\b(?=\s*(?:[.,;:)]|$))|\bround \d\b(?![.,]?\d|%)", re.IGNORECASE
)


def connect(create: bool) -> sqlite3.Connection:
    path = Path("store.sqlite").absolute()
    if not path.is_file():
        if not create:
            raise SystemExit(f"no store at {path}")
        warn(f"new store at {path}")
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def add_event(
    db: sqlite3.Connection, kind: str, value: str, key: str, claim: str | None = None, note: str = ""
) -> None:
    db.execute(
        "INSERT INTO events (claim_id, key, kind, value, note, at) VALUES (?, ?, ?, ?, ?, ?)",
        (claim, key, kind, value, note, now()),
    )


def find_claim(db: sqlite3.Connection, claim: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM current_claims WHERE id = ?", (claim,)).fetchone()


def ledger_entry(key: str) -> dict:
    return load("ledger.json", missing_ok=True)["papers"].get(key, {})


def is_web(key: str) -> bool:
    return key.startswith("url:")


def cmd_ingest(db: sqlite3.Connection, args: argparse.Namespace) -> int:
    record = json.loads(args.record.read_text())
    if errors := record_errors(record):
        warn("\n".join([*errors, f"REJECTED {args.record}: bad fields"]))
        return 1
    key, meta_path = record["key"], args.text.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    if meta.get("key") != key:
        warn(f"REJECTED {args.record}: no matching {meta_path.name} from fulltext.py")
        return 1
    text, access = args.text.read_text(errors="replace"), meta["access"]
    if record["access"] != access:
        warn(f"note: record says {record['access']}, fulltext.py saved {access}; using {access}")
    entry = {field: value for field, value in ledger_entry(key).items() if value}
    paper = {**record["source"], "url": record["url"], **entry, "key": key, "access": access}
    if "doi" in entry:
        paper["url"] = f"https://doi.org/{entry['doi']}"
    db.execute(
        "INSERT OR REPLACE INTO papers VALUES (:key, :title, :year, :authors, :venue, :url, :access, :text_path)",
        {**paper, "text_path": os.path.relpath(args.text.resolve())},
    )
    claims = {claim_id(key, claim): claim for claim in record["claims"]}
    for (old,) in db.execute("SELECT id FROM claims WHERE key = ?", (key,)).fetchall():
        if old not in claims:
            add_event(db, "gate", "rejected", key, old, "superseded by a new extraction")
    not_the_paper = "; ".join(text_problems(text, paper["title"], access))
    rejected = 0
    for name, claim in claims.items():
        db.execute(
            "INSERT OR IGNORE INTO claims VALUES (:id, :key, :statement, :quote, :locator, :origin, :context)",
            {**claim, "id": name, "key": key, "context": json.dumps(claim["context"])},
        )
        problem = not_the_paper or claim_problem(claim, text, access)
        add_event(db, "gate", "rejected" if problem else "passed", key, name, problem)
        if problem:
            rejected += 1
            warn(f"rejected {name}: {problem}")
    print(f"STORED {key}: {len(claims) - rejected} passed, {rejected} rejected, access {access}")
    return 0


def cmd_report(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    states = {"true": "RETRACTED", "false": "not retracted", None: "retraction unchecked"}
    for paper in db.execute("SELECT * FROM current_papers ORDER BY key").fetchall():
        gates = [gate for (gate,) in db.execute("SELECT gate FROM current_claims WHERE key = ?", (paper["key"],))]
        counts = f"passed {gates.count('passed')}\trejected {gates.count('rejected')}"
        state = states[paper["retracted"]]
        print(f"{paper['key']}\taccess {paper['access']}\t{counts}\t{state}\t{paper['title'][:80]}")


def cmd_claims(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    fields = ("id", "key", "statement", "quote", "locator", "origin")
    for key in args.keys:
        query = "SELECT * FROM current_claims WHERE key = ? AND gate = 'passed' ORDER BY id"
        for claim in db.execute(query, (key,)).fetchall():
            context, paper = json.loads(claim["context"]), f"{claim['authors']} {claim['year']}"
            row = {field: claim[field] for field in fields}
            show({**row, "context": context, "paper": paper, "verdict": claim["verdict"]})


def source_text(claim: sqlite3.Row) -> str:
    path = Path(claim["text_path"])
    return path.read_text(errors="replace") if path.is_file() else ""


def opening(claim: sqlite3.Row) -> str:
    return f"{claim['title']}: {' '.join(source_text(claim).split())[:OPENING_CHARS]}"


def passage(claim: sqlite3.Row) -> str:
    match = find_quote(claim["quote"], source_text(claim))
    if not match:
        return claim["quote"]
    return match.string[max(0, match.start() - PASSAGE_CHARS // 2) : match.end() + PASSAGE_CHARS // 2]


def write_packet(path: Path, name: str, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    print(f"WROTE {len(rows)} {name} to {path}")


def cmd_packet_claims(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    cited = [find_claim(db, name) for name in dict.fromkeys(MARKER.findall(args.review.read_text()))]
    unjudged = [claim for claim in cited if claim and not claim["verdict"]]
    rows = [{"id": claim["id"], "statement": claim["statement"], "evidence": passage(claim)} for claim in unjudged]
    write_packet(args.out, "claims", rows)


def split_review(review: str) -> tuple[list[str], list[str]]:
    body = re.sub(r"```.*?```", " ", SEARCH_LINE.sub("", review), flags=re.DOTALL)
    body = re.sub(rf"([.!?])((?:\s*{MARKER.pattern})+)", r"\2\1", body)
    found: list[str] = []
    reliability: list[str] = []
    section = found
    for line in map(str.strip, WRAPPED_LINE.sub(r"\1 ", body).splitlines()):
        if line.startswith("#"):
            if RELIABILITY.fullmatch(line):
                section = reliability
            elif not line.startswith("###"):
                section = found
            found.append(HEADING_NUMBER.sub("", line))
        elif not line.startswith("|"):
            section += filter(None, map(str.strip, SENTENCE_END.split(LIST_MARK.sub("", line))))
        elif not TABLE_RULE.fullmatch(line):
            section.append(line)
    return found, reliability


def sentence_id(sentence: str) -> str:
    return "s-" + hashlib.sha1(normalise(sentence).encode()).hexdigest()[:10]


def read_verdicts(path: Path) -> list[dict]:
    rows = read_rows(path)
    for row in rows:
        if row.get("verdict") not in VERDICTS:
            raise SystemExit(f"invalid verdict {row.get('verdict')!r} for {row.get('id')}")
    return rows


def cmd_packet_sentences(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    judged = {row["id"] for row in read_verdicts(args.judged)} if args.judged and args.judged.is_file() else set()
    rows = []
    for sentence in split_review(args.review.read_text())[0]:
        name, cited = sentence_id(sentence), MARKER.findall(sentence)
        if not cited or name in judged:
            continue
        evidence: dict[str, list[str]] = {}
        for claim in filter(None, (find_claim(db, claim) for claim in cited)):
            evidence.setdefault(claim["key"], [opening(claim)]).append(f"{claim['id']}: {passage(claim)}")
        lines = "\n".join(line for paper in evidence.values() for line in paper)
        rows.append({"id": name, "statement": INFERENCE.sub("", sentence).strip(), "evidence": lines})
    write_packet(args.out, "sentences", rows)


def cmd_verdicts(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    recorded = 0
    for row in read_verdicts(args.file):
        claim = find_claim(db, row["id"])
        if claim:
            add_event(db, "verdict", row["verdict"], claim["key"], claim["id"], row.get("reason", ""))
            recorded += 1
        else:
            warn(f"unknown claim {row['id']}")
    print(f"recorded {recorded} verdicts")


def claim_problems(db: sqlite3.Connection, review: str) -> Iterator[str]:
    for name in dict.fromkeys(MARKER.findall(review)):
        claim = find_claim(db, name)
        if not claim:
            yield f"{name}: unknown claim"
            continue
        if claim["gate"] != "passed":
            yield f"{name}: did not pass the checks"
        if not find_quote(claim["quote"], source_text(claim)):
            yield f"{name}: quote is not in the saved text"
        if claim["verdict"] not in CITABLE:
            yield f"{name}: verifier verdict is {claim['verdict'] or 'missing'}"
        if claim["retracted"] == "true":
            yield f"{name}: paper {claim['key']} is retracted"
        elif claim["retracted"] is None:
            yield f"{name}: retraction of {claim['key']} was not checked"


def typing_problems(review: str) -> Iterator[str]:
    body = MARKER.sub("", SEARCH_LINE.sub("", review))
    for marker in MALFORMED_MARKER.findall(body):
        yield f"malformed claim ID, write [[c-xxxxxxxxxx]] once for each claim: {marker}"
    if "```" in body:
        yield "code fence in the review; its contents cannot be checked"
    for citation in TYPED_CITATION.findall(re.sub(r"[*_\s]+", " ", body)):
        yield f"hand-typed citation: {citation}"
    for link in TYPED_LINK.findall(body):
        yield f"hand-typed link, DOI or arXiv reference: {link}"


def countable(sentence: str) -> str:
    brief = Path("brief.md")
    subject = brief.read_text().partition("## Inclusion criteria")[0] if brief.exists() else ""
    known = set(DIGIT_WORD.findall(normalise(subject)))
    body = normalise(YEAR_OR_ROUND.sub("", MARKER.sub("", sentence)).replace("_", " "))
    return DIGIT_WORD.sub(lambda word: "" if word[0] in known else word[0], body)


def numbers_beyond_claims(db: sqlite3.Connection, sentence: str) -> str:
    numbers, words = set(), set()
    for claim in filter(None, (find_claim(db, name) for name in MARKER.findall(sentence))):
        words |= number_words_in_quote(claim["quote"])
        if claim["access"] == "full_text":
            numbers |= numbers_in(claim["quote"])
    body = countable(sentence)
    return ", ".join(sorted({*map(str, numbers_in(body) - numbers), *(number_words_in(body) - words)}))


def quotations_beyond_sources(db: sqlite3.Connection, sentence: str) -> str:
    texts = [source_text(claim) for claim in filter(None, (find_claim(db, name) for name in MARKER.findall(sentence)))]
    quoted = [words.strip(" .,;:") for words in QUOTATION.findall(MARKER.sub("", sentence))]
    long = (words for words in quoted if len(words.split()) >= MIN_QUOTE_WORDS)
    return ", ".join(words for words in long if not any(find_quote(words, text) for text in texts))


def measured_in(text: str) -> set:
    return numbers_in(countable(re.sub(r"95(?:%| per ?cent)(?= (?:confidence|interval|CI\b))", "", text)))


def sentence_problems(db: sqlite3.Connection, review: str, verdicts: dict, measured: set) -> Iterator[str]:
    found, reliability = split_review(review)
    for sentence in found:
        start, body = sentence[:90], countable(sentence)
        kind = "inference" if INFERENCE.match(sentence) else "sentence"
        if not MARKER.search(sentence):
            if kind == "inference":
                yield f"inference names no claims: {start}"
            elif numbers_in(body) or SCALE_WORD.search(body):
                yield f"number without a claim: {start}"
            continue
        if beyond := numbers_beyond_claims(db, sentence):
            yield f"{kind} states a number its claims lack ({beyond}): {start}"
        if beyond := quotations_beyond_sources(db, sentence):
            yield f"{kind} holds a quotation its sources lack ({beyond}): {start}"
        if len(re.findall('["“”]', sentence)) % 2:
            yield f"{kind} holds half a quotation, so keep each quotation in one sentence: {start}"
        verdict = verdicts.get(sentence_id(sentence), "missing")
        if kind == "sentence" and verdict != "supported":
            yield f"sentence verdict {verdict}: {start}"
    for sentence in reliability:
        if MARKER.search(sentence):
            yield f"claim cited in the Reliability section, which holds measured results only: {sentence[:90]}"
        if beyond := ", ".join(sorted(map(str, measured_in(sentence) - measured))):
            yield f"reliability number not in the measured results ({beyond}): {sentence[:90]}"


def paper_label(paper: Mapping) -> str:
    listed = paper["authors"] or "Unknown"
    names = listed.removesuffix(" et al.").split(", ")
    if not is_web(paper["key"]):
        names = [name if GROUP_AUTHOR.search(name) else name.split()[-1] for name in names if name.strip()]
    who = " & ".join(names) if len(names) < 3 and not listed.endswith(" et al.") else f"{names[0]} et al."
    return f"{who} {paper['year'] or 'n.d.'}"


def literal(text: str) -> str:
    return MARKUP.sub(lambda mark: "&lt;" if mark[0] == "<" else "&#93;", " ".join(text.split()))


def cell(text: str) -> str:
    return literal(text).replace("|", "/")


def render(db: sqlite3.Connection, review: str) -> str:
    papers: dict[str, dict] = {}

    def cite(name: str) -> str:
        paper = dict(find_claim(db, name))
        key, label = paper["key"], paper_label(paper)
        if key not in papers:
            twins = sum(other["label"] == label for other in papers.values())
            letter = chr(ord("a") + twins) if twins else ""
            papers[key] = {**paper, "label": label, "year": f"{paper['year'] or 'n.d.'}{letter}"}
        return literal(paper_label(papers[key])) + (", web" if is_web(key) else "")

    def cite_run(run: re.Match[str]) -> str:
        return f"({'; '.join(dict.fromkeys(map(cite, MARKER.findall(run[0]))))})"

    body = GAP_LABEL.sub("", SEARCH_LINE.sub("", review))
    lines = [re.sub(rf"{MARKER.pattern}(?:\s*{MARKER.pattern})*", cite_run, body).rstrip(), "", "## References", ""]
    cited = sorted(papers.values(), key=paper_label)
    for paper in (paper for paper in cited if not is_web(paper["key"])):
        authors, venue = paper["authors"] or "Unknown authors", f" {paper['venue']}." if paper["venue"] else ""
        details = f"{authors} ({paper['year']}). {paper['title']}.{venue} {paper['url'] or paper['key']}"
        lines.append(f"- {literal(details)}")
    pages = [paper for paper in cited if is_web(paper["key"])]
    if pages:
        lines += ["", "## Web sources", "", "Pages found by web search. They are not peer-reviewed papers.", ""]
        lines += ["| Cited as | Page | Published by |", "|---|---|---|"]
    for page in pages:
        title = cell(page["title"]).replace("[", "&#91;").replace("]", "&#93;")
        link = f"[{title}]({cell(page['url'] or page['key'][4:])})"
        publisher = cell(page["venue"] or page["authors"] or "not stated")
        lines.append(f"| {cell(paper_label(page))}, web | {link} | {publisher} |")
    return "\n".join(lines) + "\n"


def cmd_citecheck(db: sqlite3.Connection, args: argparse.Namespace) -> int:
    review = args.review.read_text()
    verdicts = {row["id"]: row["verdict"] for row in read_verdicts(args.sentences)}
    measured = measured_in(args.reliability.read_text()) if args.reliability else set()
    sentences = sentence_problems(db, review, verdicts, measured)
    problems = [*claim_problems(db, review), *typing_problems(review), *sentences]
    if problems:
        warn("\n".join([*problems, f"FAILED: {len(problems)} problems; nothing written"]))
        return 1
    args.out.write_text(render(db, review))
    found, reliability = split_review(review)
    inferences = sum(bool(INFERENCE.match(sentence)) for sentence in found)
    unread = [line for line in found + reliability if not MARKER.search(line) or INFERENCE.match(line)]
    listed = "".join(f"{verdicts.get(sentence_id(line), 'no verdict')}\t{line}\n" for line in unread)
    Path(f"{args.out}.uncited.txt").write_text(listed)
    print(f"PASSED: wrote {args.out}; {len(unread)} sentences for you to read, {inferences} of them inferences")
    return 0


def openalex_retracted(key: str) -> bool:
    doi = ledger_entry(key).get("doi")
    kind, _, value = (f"doi:{doi}" if doi else key).partition(":")
    works = {"doi": f"doi:{value}", "arxiv": f"doi:10.48550/arXiv.{value}", "openalex": value}
    if kind not in works:
        raise ValueError(f"cannot look up {key}")
    return scholar.ask_openalex(f"/works/{works[kind]}", {"select": "is_retracted"})["is_retracted"]


def cmd_retraction(db: sqlite3.Connection, args: argparse.Namespace) -> int:
    if args.set and not args.source:
        raise SystemExit("--set needs --source, the place where you looked")
    if args.set:
        retracted, source = args.set == "true", args.source
    else:
        try:
            retracted, source = openalex_retracted(args.key), "openalex"
        except Exception as err:
            warn(f"UNCHECKED {args.key}: {err}")
            return 1
    add_event(db, "retraction", str(retracted).lower(), args.key, note=source)
    print(f"{args.key}: retracted {retracted} ({source})")
    return 0


def existing_file(name: str) -> Path:
    path = Path(name)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"no such file: {path}")
    return path


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="Keep the claims of a review, and check every citation.", epilog=HELP)
    commands = top.add_subparsers(dest="command", required=True)

    def command(name: str, run: Callable, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        return sub

    ingest = command("ingest", cmd_ingest, "check a record against its saved text, and store its claims")
    ingest.add_argument("record", type=existing_file)
    ingest.add_argument("--text", type=existing_file, required=True)
    command("report", cmd_report, "print the check results of each paper")
    claims = command("claims", cmd_claims, "print the claims of these papers that passed the checks")
    claims.add_argument("keys", nargs="+")
    packet_claims = command("packet-claims", cmd_packet_claims, "write the cited claims that have no verdict yet")
    packet_sentences = command("packet-sentences", cmd_packet_sentences, "write each cited sentence with its sources")
    packet_sentences.add_argument("--judged", type=Path, help="leave out the sentences with a verdict in this file")
    verdicts = command("verdicts", cmd_verdicts, "record the verifier's verdicts on claims")
    verdicts.add_argument("file", type=Path)
    citecheck = command("citecheck", cmd_citecheck, "check every citation, then write the review with its references")
    citecheck.add_argument("--sentences", type=Path, required=True, help="the verdicts on the review's sentences")
    citecheck.add_argument("--reliability", type=Path, help="the measured results that the review may state")
    for sub in (packet_claims, packet_sentences, citecheck):
        sub.add_argument("review", type=Path)
        sub.add_argument("--out", type=Path, required=True)
    retraction = command(
        "retraction", cmd_retraction, "ask OpenAlex whether a paper is retracted, or record it by hand"
    )
    retraction.add_argument("key")
    retraction.add_argument("--set", choices=("true", "false"))
    retraction.add_argument("--source")
    return top


def main() -> int:
    args = parser().parse_args()
    with closing(connect(create=args.command == "ingest")) as db, db:
        return args.run(db, args) or 0


if __name__ == "__main__":
    sys.exit(main())
