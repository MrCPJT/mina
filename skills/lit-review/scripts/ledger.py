#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import json
import math
import random
import re
import signal
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

ID_FIELDS = ("arxiv", "doi", "s2", "openalex")
FIXED_FIELDS = {*ID_FIELDS, "title", "year", "venue", "authors", "url", "citations"}
BLIND_FIELDS = ("key", "title", "year", "venue", "authors", "url", "abstract", "arxiv", "doi", "s2")
DECISIONS = {"include", "unclear", "exclude", "pending"}
ADVANCE = {"include", "unclear"}
STATUSES = ["found", "screened", "extracted", "kept", "dropped"]
MIN_TITLE_CHARS = 12
CITATION_YEAR = re.compile(r"^\s*(?:19|20)\d{2}[a-z]?\.\s+(?=\S)")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
INVISIBLE = re.compile(r"[\xad\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]")
SHELL_ACTIVE = set(' "$`\\')


def visible(text: str) -> str:
    return CONTROL.sub(" ", INVISIBLE.sub("", text))


def one_line(text: str | None) -> str:
    return " ".join(visible(text or "").split())


def shell_safe(text: str) -> bool:
    return text.isprintable() and not SHELL_ACTIVE & set(text)


def warn(message: str) -> None:
    print(visible(message), file=sys.stderr)


def show(row: dict) -> None:
    print(json.dumps(row, ensure_ascii=False))


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_title(title: str) -> str:
    text = CITATION_YEAR.sub("", unicodedata.normalize("NFC", title or ""))
    return re.sub(r"[\W_]", "", text.casefold())


def title_key(title: str) -> str | None:
    text = norm_title(title)
    return f"title:{text}" if len(text) >= MIN_TITLE_CHARS else None


def row_ids(row: dict) -> list[str]:
    return [f"{field}:{row[field]}" for field in ID_FIELDS if row.get(field)]


def new_key(row: dict) -> str | None:
    return row.get("key") or next(iter(row_ids(row)), None) or title_key(row.get("title", ""))


def probes(row: dict) -> list[str]:
    ids = [row_id.lower() for row_id in row_ids(row)]
    return [probe for probe in (row.get("key"), *ids, title_key(row.get("title", ""))) if probe]


class Index:
    def __init__(self, papers: dict) -> None:
        self.keys: dict[str, str] = {}
        for key, paper in papers.items():
            self.add(key, paper)

    def add(self, key: str, paper: dict) -> None:
        self.keys[key] = key
        for probe in probes(paper):
            self.keys.setdefault(probe, key)

    def find(self, row: dict) -> str | None:
        return next((self.keys[probe] for probe in probes(row) if probe in self.keys), None)


def load(path: str, missing_ok: bool = False) -> dict:
    ledger = Path(path)
    if ledger.exists():
        return json.loads(ledger.read_text())
    if missing_ok:
        return {"papers": {}}
    raise SystemExit(f"no ledger at {ledger.absolute()}")


def save(path: str, ledger: dict) -> None:
    draft = Path(f"{path}.tmp")
    draft.write_text(json.dumps(ledger, indent=1, ensure_ascii=False))
    draft.replace(path)


def read_rows(path: str | Path) -> list[dict]:
    rows = []
    with open(path) as lines:
        for number, line in enumerate(lines, 1):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    warn(f"{path}:{number}: skipped malformed line")
    return rows


def same_openalex_paper(entry: dict, row: dict) -> bool:
    return row.get("source") == "openalex" and bool(row.get("doi")) and row["doi"] == entry.get("doi")


def merge(entry: dict, row: dict, origin: str | None, round_number: int | None) -> None:
    for field, value in row.items():
        if field in ("key", "origin") or value in (None, ""):
            continue
        web_summary = field == "abstract" and row.get("source") == "web"
        if entry.get(field) in (None, "") or not (web_summary or field in FIXED_FIELDS):
            entry[field] = value
        elif field == "year" and same_openalex_paper(entry, row) and abs(value - entry["year"]) > 1:
            entry["year"] = value
    if row.get("decision"):
        if "code" in row and row["code"] is None:
            entry.pop("code", None)
        if row["decision"] not in DECISIONS:
            entry.update(decision="pending", note=f"invalid decision {row['decision']!r}")
        if entry.get("status", "found") == "found":
            entry["status"] = "screened"
    tag = row.get("origin") or origin
    if tag and tag not in entry.setdefault("origins", []):
        entry["origins"].append(tag)
    if round_number is not None:
        entry.setdefault("round", round_number)
    entry["updated"] = now()


def same_keys(expected: str, files: list[str]) -> bool:
    want = {str(row.get("key")) for row in read_rows(expected)}
    got = {str(row.get("key")) for path in files for row in read_rows(path)}
    for key in sorted(got - want):
        warn(f"key not in {expected}: {key}")
    for key in sorted(want - got):
        warn(f"key of {expected} in no batch: {key}")
    if got != want:
        warn(f"nothing merged: {len(got - want)} unknown and {len(want - got)} absent keys")
    return got == want


def cmd_ingest(args: argparse.Namespace) -> int:
    if args.expect and not same_keys(args.expect, args.files):
        return 1
    ledger = load(args.ledger, missing_ok=True)
    papers = ledger["papers"]
    index = Index(papers)
    added = merged = 0
    for path in args.files:
        for row in read_rows(path):
            key = index.find(row)
            if key:
                merged += 1
            else:
                key = new_key(row)
                if not key or not row.get("title") or not shell_safe(key):
                    warn(f"{path}: skipped a row that lacks a title, or a key that is safe in a shell: {key}")
                    continue
                papers[key] = {"key": key, "status": "found", "added": now()}
                added += 1
            merge(papers[key], row, args.origin, args.round)
            index.add(key, papers[key])
    save(args.ledger, ledger)
    print(f"added {added}, merged {merged}, total {len(papers)}")
    return 0


def cmd_set(args: argparse.Namespace) -> None:
    ledger = load(args.ledger)
    entry = ledger["papers"].get(args.key)
    if not entry:
        raise SystemExit(f"no such key: {args.key}")
    for pair in args.pairs:
        field, _, value = pair.partition("=")
        with contextlib.suppress(json.JSONDecodeError):
            value = json.loads(value)
        if field == "status" and value not in STATUSES:
            raise SystemExit(f"status must be one of {STATUSES}")
        entry[field] = value
    entry["updated"] = now()
    save(args.ledger, ledger)


def cmd_list(args: argparse.Namespace) -> None:
    papers = [
        paper
        for paper in load(args.ledger)["papers"].values()
        if args.status in (None, paper.get("status")) and args.decision in (None, paper.get("decision"))
    ]
    for paper in sorted(papers, key=lambda paper: (-(paper.get("score") or 0), -(paper.get("citations") or 0))):
        if args.json:
            show(paper)
        else:
            details = [paper.get(field, "-") for field in ("decision", "score", "year", "citations")]
            print(paper["key"], paper.get("status"), *details, paper.get("title", ""), sep="\t")


def cmd_stats(args: argparse.Namespace) -> None:
    papers = load(args.ledger)["papers"].values()
    print(f"total {len(papers)}")
    counts = {name: Counter(str(paper.get(name, "-")) for paper in papers) for name in ("status", "decision", "round")}
    kinds = [{origin.split(":")[0] for origin in paper.get("origins", [])} for paper in papers]
    counts["origin"] = Counter(kind for found in kinds for kind in found)
    for name, count in counts.items():
        print(f"{name}: " + ", ".join(f"{value} {n}" for value, n in sorted(count.items())))


def cmd_sample(args: argparse.Namespace) -> None:
    pool = [
        paper
        for _, paper in sorted(load(args.ledger)["papers"].items())
        if paper.get("decision") == "exclude"
        and not paper.get("rechecked")
        and args.round in (None, paper.get("round"))
    ]
    for paper in random.Random(args.seed).sample(pool, min(args.n, len(pool))):
        show({field: paper[field] for field in BLIND_FIELDS if paper.get(field)})


def cmd_agreement(args: argparse.Namespace) -> int:
    ledger = load(args.ledger)
    pairs: Counter = Counter()
    matched, unmatched, rescued = [], [], []
    for row in read_rows(args.file):
        entry, second = ledger["papers"].get(row.get("key")), row.get("decision")
        if entry is None or second not in DECISIONS:
            unmatched.append((row.get("key"), "not in the ledger" if entry is None else "no valid decision"))
            continue
        matched.append((entry, row))
        first = entry.get("first_decision") or entry.get("decision", "-")
        pairs[first, second] += 1
        if first == "exclude" and second in ADVANCE:
            rescued.append((row["key"], second, entry.get("title", "")[:80]))
    print("first -> second: " + ", ".join(f"{first}->{second} {n}" for (first, second), n in sorted(pairs.items())))
    excluded = sum(n for (first, second), n in pairs.items() if first == "exclude" and second != "pending")
    if excluded:
        print(f"disagreement rate on exclusions: {len(rescued)}/{excluded} = {len(rescued) / excluded:.0%}")
    for key, decision, title in rescued:
        print(f"rescued\t{key}\t{decision}\t{title}")
    if unmatched:
        for key, reason in unmatched:
            warn(f"unmatched\t{key}\t{reason}")
        warn(f"{len(unmatched)} rows were not compared; nothing applied")
        return 1
    if args.apply:
        for entry, row in matched:
            entry.setdefault("first_decision", entry.get("decision"))
            merge(entry, row, "recheck", None)
            entry["rechecked"] = True
        save(args.ledger, ledger)
        print(f"applied {len(matched)} second decisions")
    return 0


def interval(found: int, total: int) -> str:
    z = 1.96
    middle, scale = found + z * z / 2, total + z * z
    spread = z * math.sqrt(found * (total - found) / total + z * z / 4)
    return f"{(middle - spread) / scale:.0%} to {(middle + spread) / scale:.0%}"


def cmd_recall(args: argparse.Namespace) -> None:
    papers = load(args.ledger)["papers"]
    index = Index(papers)
    gold = read_rows(args.gold)
    if not gold:
        print("gold file is empty")
        return
    found, missed = [], []
    for row in gold:
        paper = papers.get(index.find(row))
        if paper is None or paper.get("origins") == ["known"]:
            missed.append(row.get("title", row.get("key", "?"))[:90])
        else:
            found.append(paper)
    counts = {
        "found": len(found),
        "included or unclear": sum(paper.get("decision") in ADVANCE for paper in found),
        "extracted": sum(paper.get("status") in STATUSES[2:] for paper in found),
    }
    shares = ", ".join(f"{name} {n} ({n / len(gold):.0%})" for name, n in counts.items())
    print(f"gold {len(gold)}: {shares}; 95% interval for found: {interval(len(found), len(gold))}")
    if args.titles:
        for title in missed:
            print(f"missed\t{title}")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description="Keep the ledger of every paper that reached screening.")
    commands = top.add_subparsers(dest="command", required=True)

    def command(name: str, run: Callable, text: str, *arguments: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        for argument in ("ledger", *arguments):
            sub.add_argument(argument)
        return sub

    ingest = command("ingest", cmd_ingest, "merge JSON-lines files into the ledger")
    ingest.add_argument("files", nargs="+")
    ingest.add_argument("--origin", help="the origin of rows that name none")
    ingest.add_argument("--round", type=int)
    ingest.add_argument("--expect", metavar="FILE", help="merge nothing unless the keys are exactly those of FILE")
    command("set", cmd_set, "update one paper", "key").add_argument("pairs", nargs="+", metavar="field=value")
    listing = command("list", cmd_list, "print papers, best first")
    listing.add_argument("--status", choices=STATUSES)
    listing.add_argument("--decision", choices=sorted(DECISIONS))
    listing.add_argument("--json", action="store_true")
    command("stats", cmd_stats, "count papers by status, decision, round and origin")
    sample = command("sample", cmd_sample, "print a blind sample of excluded papers")
    sample.add_argument("--n", type=int, required=True)
    sample.add_argument("--seed", type=int, default=0)
    sample.add_argument("--round", type=int, help="draw only from papers first found in this round")
    agreement = command("agreement", cmd_agreement, "compare a second screener's decisions with the ledger's", "file")
    agreement.add_argument("--apply", action="store_true", help="store the second decisions")
    recall = command("recall", cmd_recall, "count the held-out papers that the review found", "gold")
    recall.add_argument("--titles", action="store_true", help="name the missed papers, once the last round is over")
    return top


def main() -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = parser().parse_args()
    return args.run(args) or 0


if __name__ == "__main__":
    sys.exit(main())
