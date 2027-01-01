#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import difflib
import fcntl
import functools
import hashlib
import http.client
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ledger import ADVANCE, Index, load, new_key, norm_title, one_line, probes, shell_safe, show, warn

HELP = """\
keys look like arxiv:1706.03762, doi:10.1000/xyz, s2:<paperId> or openalex:W123

exit codes, each with a line on stderr:
  1  FAILED       a source refused the request, or none of them knows the paper
  5  UNAVAILABLE  every source that could answer is down
"""

S2_API = "https://api.semanticscholar.org/graph/v1"
S2_FIELDS = "paperId,title,year,venue,authors,citationCount,externalIds,abstract,url"
OPENALEX_API = "https://api.openalex.org"
OPENALEX_FIELDS = (
    "id,display_name,publication_year,doi,cited_by_count,authorships,primary_location,locations,abstract_inverted_index"
)
OPENALEX_ARXIV = "locations.source.id:S4306400194"
OPENALEX_LINKS = "id,cited_by_count,referenced_works"
OPENALEX_RESULTS, OPENALEX_BATCH, OPENALEX_PAGE, OPENALEX_PAGES = 50, 100, 200, 50
MAX_CITATIONS = 300
CITING_BATCH = OPENALEX_PAGE * OPENALEX_PAGES // MAX_CITATIONS
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_ID = re.compile(
    r"(?:10\.48550/arxiv\.|arxiv\.org/(?:abs|pdf|html)/|^arxiv:)(\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})", re.IGNORECASE
)
ARXIV_STOPWORDS = set("a an and are by can do for from how in is of on or the to what which who with".split())
ARXIV_MAX_TERMS = 5
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

USER_AGENT = "mina/0.2.0 (+https://github.com/MrCPJT/mina)"
KEYED = {
    "https://api.semanticscholar.org/": ("s2-api-key", "x-api-key", ""),
    "https://api.openalex.org/": ("openalex-api-key", "Authorization", "Bearer "),
    "https://content.openalex.org/": ("openalex-api-key", "Authorization", "Bearer "),
}
CACHE = Path.home() / ".cache/lit-review"
CACHE_SECONDS = 7 * 24 * 3600
REFUSED_PAUSE, SILENT_PAUSE, MAX_PAUSE = 15 * 60, 60, 24 * 3600
TIMEOUT = 30
CALL_SPACING, ARXIV_SPACING = 1.1, 3.1
PATIENT, HASTY = (1, 2, 3, 5, 8, 13, 21), (2, 5)
RETRY_WAITS = {"arxiv": (3, 10), "openalex": PATIENT}

ABSTRACT_CHARS = 5000
MAX_AUTHORS = 3
TITLE_CANDIDATES = 5


class SourceDown(RuntimeError):
    pass


@functools.cache
def secret(service: str) -> str:
    value = os.environ.get(service.upper().replace("-", "_"), "").strip()
    if not value and shutil.which("security"):
        command = ["security", "find-generic-password", "-s", service, "-w"]
        value = subprocess.run(command, capture_output=True, text=True).stdout
    return re.sub("[^!-~]", "", value)


def request(url: str) -> urllib.request.Request:
    made = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for address, (service, header, scheme) in KEYED.items():
        if url.startswith(address) and secret(service):
            made.add_unredirected_header(header, scheme + secret(service))
    return made


def read_time(path: Path) -> float:
    try:
        return float(path.read_text())
    except (OSError, ValueError):
        return 0.0


@contextlib.contextmanager
def turn(endpoint: str, breaker: str) -> Iterator[None]:
    source = endpoint.partition("-")[0]
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = CACHE / f"rate-{source}"
    spacing = ARXIV_SPACING if source == "arxiv" else CALL_SPACING
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        left = read_time(CACHE / breaker) - time.time()
        if left > 0:
            raise SourceDown(f"{endpoint}: skipped after recent failures; retry in {left:.0f}s")
        time.sleep(min(max(read_time(path) + spacing - time.time(), 0.0), spacing))
        path.write_text(f"{time.time():.3f}")
        if source != "arxiv":
            fcntl.flock(lock, fcntl.LOCK_UN)
        yield


def cache_path(url: str) -> Path:
    return CACHE / "http" / hashlib.sha256(url.encode()).hexdigest()


def expired(path: Path) -> bool:
    return time.time() - path.stat().st_mtime >= CACHE_SECONDS


def read_cache(url: str) -> bytes | None:
    path = cache_path(url)
    with contextlib.suppress(FileNotFoundError):
        return None if expired(path) else path.read_bytes()
    return None


def write_cache(url: str, body: bytes) -> None:
    path = cache_path(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(f".{os.getpid()}")
    draft.write_bytes(body)
    draft.replace(path)
    for old in path.parent.iterdir():
        with contextlib.suppress(FileNotFoundError):
            if expired(old):
                old.unlink()


def retry_after(err: urllib.error.HTTPError) -> float:
    with contextlib.suppress(ValueError):
        return min(float((err.headers or {}).get("Retry-After") or 0), MAX_PAUSE)
    return 0.0


def get(url: str, endpoint: str) -> bytes:
    cached = read_cache(url)
    if cached is not None:
        return cached
    breaker, waits, timeouts = f"down-{endpoint}", RETRY_WAITS.get(endpoint, HASTY), 1 if endpoint == "arxiv" else 2
    if request(url).unredirected_hdrs:
        breaker, waits = f"{breaker}-keyed", PATIENT
    asked = 0.0
    for wait in (0, *waits):
        time.sleep(max(wait, asked))
        with turn(endpoint, breaker):
            try:
                with urllib.request.urlopen(request(url), timeout=TIMEOUT) as response:
                    body = response.read()
            except http.client.InvalidURL:
                raise
            except urllib.error.HTTPError as err:
                if err.code != 429 and err.code < 500:
                    raise
                problem, asked, pause = f"HTTP {err.code}", retry_after(err), REFUSED_PAUSE
            except (OSError, http.client.HTTPException) as err:
                problem, asked, pause = f"{type(err).__name__}: {err}", 0.0, SILENT_PAUSE
                if "timed out" in problem:
                    timeouts -= 1
            else:
                write_cache(url, body)
                return body
            if asked > sum(waits):
                pause, timeouts = asked, 0
            if wait == waits[-1] or not timeouts:
                (CACHE / breaker).write_text(f"{time.time() + pause:.0f}")
                raise SourceDown(f"{endpoint}: {problem}; skipping it for {pause:.0f}s")
        warn(f"[{endpoint}] {problem}, retrying")


def parsed(parse: Callable, url: str, endpoint: str) -> Any:
    try:
        return parse(get(url, endpoint))
    except (ValueError, ET.ParseError) as err:
        cache_path(url).unlink(missing_ok=True)
        raise SourceDown(f"{endpoint}: sent an answer that cannot be read") from err


def or_none(ask: Callable[..., dict], *args) -> dict | None:
    try:
        return ask(*args)
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
    return None


def api_url(api: str, path: str, params: dict) -> str:
    return f"{api}{urllib.parse.quote(path, safe='/:')}?{urllib.parse.urlencode(params)}"


def ask_s2(endpoint: str, path: str, params: dict) -> dict:
    return parsed(json.loads, api_url(S2_API, path, params), endpoint)


def ask_openalex(path: str, params: dict) -> dict:
    return parsed(json.loads, api_url(OPENALEX_API, path, params), "openalex")


def works(field: str, values: list[str], select: str, *filters: str, batch: int = OPENALEX_BATCH) -> Iterator[dict]:
    for start in range(0, len(values), batch):
        either = "|".join(values[start : start + batch])
        params = {"filter": ",".join((f"{field}:{either}", *filters)), "per_page": OPENALEX_PAGE, "select": select}
        for page in range(1, OPENALEX_PAGES + 1):
            answer = ask_openalex("/works", {**params, "page": page})
            yield from answer["results"]
            if page * OPENALEX_PAGE >= answer["meta"]["count"]:
                break


def ask_arxiv(params: dict) -> list[dict]:
    feed = parsed(ET.fromstring, f"{ARXIV_API}?{urllib.parse.urlencode(params)}", "arxiv")
    return [from_arxiv(entry) for entry in feed.findall("a:entry", ATOM) if "/abs/" in entry.findtext("a:id", "", ATOM)]


def arxiv_from(text: str | None) -> str | None:
    match = ARXIV_ID.search(text or "")
    return match[1] if match else None


def canonical(key: str) -> str:
    arxiv = arxiv_from(key)
    return f"arxiv:{arxiv}" if arxiv else key


def s2_path(key: str) -> str:
    kind, _, value = key.partition(":")
    return "/paper/" + {"arxiv": f"ARXIV:{value}", "doi": f"DOI:{value}", "s2": value}.get(kind.lower(), key)


def record(
    source: str,
    title: str | None,
    *,
    year: int | None = None,
    venue: str | None = None,
    authors: list[str] | None = None,
    citations: int | None = None,
    arxiv: str | None = None,
    doi: str | None = None,
    s2: str | None = None,
    openalex: str | None = None,
    url: str | None = None,
    abstract: str | None = None,
) -> dict:
    doi = re.split("[ ,]", one_line(doi))[0]
    doi = doi.lower().removeprefix("https://doi.org/") if doi and shell_safe(doi) else None
    arxiv = re.sub(r"v\d+$", "", arxiv or arxiv_from(doi) or "") or None
    authors = [one_line(author) for author in authors or [] if author]
    link = f"https://arxiv.org/abs/{arxiv}" if arxiv else f"https://doi.org/{doi}" if doi else None
    row = {
        "title": one_line(title),
        "year": year,
        "venue": one_line(venue) or None,
        "authors": ", ".join(authors[:MAX_AUTHORS]) + (" et al." if len(authors) > MAX_AUTHORS else ""),
        "citations": citations,
        "arxiv": arxiv,
        "doi": doi,
        "s2": s2,
        "openalex": openalex,
        "url": url or link,
        "source": source,
        "abstract": one_line(abstract)[:ABSTRACT_CHARS],
    }
    return {"key": new_key(row), **row}


def from_s2(paper: dict) -> dict:
    ids = paper.get("externalIds") or {}
    return record(
        "s2",
        paper.get("title"),
        year=paper.get("year"),
        venue=paper.get("venue"),
        authors=[author.get("name") for author in paper.get("authors") or []],
        citations=paper.get("citationCount"),
        arxiv=ids.get("ArXiv"),
        doi=ids.get("DOI"),
        s2=paper.get("paperId"),
        url=paper.get("url"),
        abstract=paper.get("abstract"),
    )


def short(name: str | None) -> str:
    return (name or "").rsplit("/", 1)[-1]


def from_openalex(work: dict) -> dict:
    links = [arxiv_from(place.get("landing_page_url")) for place in work.get("locations") or []]
    words = {at: word for word, places in (work.get("abstract_inverted_index") or {}).items() for at in places}
    return record(
        "openalex",
        work.get("display_name"),
        year=work.get("publication_year"),
        venue=((work.get("primary_location") or {}).get("source") or {}).get("display_name"),
        authors=[entry["author"]["display_name"] for entry in work.get("authorships") or []],
        citations=work.get("cited_by_count"),
        arxiv=next(filter(None, links), None),
        doi=work.get("doi"),
        openalex=short(work.get("id")),
        abstract=" ".join(words[at] for at in sorted(words)),
    )


def from_arxiv(entry: ET.Element) -> dict:
    return record(
        "arxiv",
        entry.findtext("a:title", "", ATOM),
        year=int(entry.findtext("a:published", "0", ATOM)[:4]) or None,
        venue=entry.findtext("arxiv:journal_ref", None, ATOM),
        authors=[author.findtext("a:name", "", ATOM) for author in entry.findall("a:author", ATOM)],
        arxiv=entry.findtext("a:id", "", ATOM).rsplit("/abs/", 1)[-1],
        doi=entry.findtext("arxiv:doi", None, ATOM),
        abstract=entry.findtext("a:summary", "", ATOM),
    )


def with_abstracts(rows: list[dict]) -> list[dict]:
    dois = sorted({row["doi"] for row in rows if row["doi"] and not row["abstract"]})
    found = {}
    try:
        for work in map(from_openalex, works("doi", dois, "doi,abstract_inverted_index")):
            found[work["doi"]] = work["abstract"]
    except (SourceDown, urllib.error.HTTPError) as err:
        warn(f"{err}; some abstracts are missing")
    return [{**row, "abstract": row["abstract"] or found.get(row["doi"], "")} for row in rows]


def search_s2(query: str, limit: int, since: int | None) -> list[dict]:
    if not secret("s2-api-key"):
        warn("s2: no S2_API_KEY and no s2-api-key in the Keychain; skipping S2 search")
        return []
    params = {"query": query, "limit": limit, "fields": S2_FIELDS, **({"year": f"{since}-"} if since else {})}
    return with_abstracts([from_s2(paper) for paper in ask_s2("s2-search", "/paper/search", params).get("data") or []])


def search_openalex(
    query: str, limit: int, since: int | None, mode: str = "search.semantic", *filters: str
) -> list[dict]:
    if since:
        filters = (f"publication_year:>{since - 1}", *filters)
    params = {mode: re.sub(r"[?*]", " ", query), "per_page": min(limit, OPENALEX_RESULTS), "select": OPENALEX_FIELDS}
    if filters:
        params["filter"] = ",".join(filters)
    return [from_openalex(work) for work in ask_openalex("/works", params).get("results") or []]


def search_arxiv(query: str, limit: int, since: int | None, order: str = "relevance") -> list[dict]:
    words = [word for word in re.findall(r"[\w-]+", query) if word.lower() not in ARXIV_STOPWORDS]
    terms = [f"all:{word}" for word in words[:ARXIV_MAX_TERMS]]
    if since:
        terms.append(f"submittedDate:[{since}01010000 TO 299912312359]")
    params = {"search_query": " AND ".join(terms), "max_results": limit, "sortBy": order, "sortOrder": "descending"}
    try:
        rows = ask_arxiv(params)
    except SourceDown as err:
        warn(f"arxiv: unavailable, searching arXiv preprints through OpenAlex ({err})")
        rows = search_openalex(query, limit, since, "search", OPENALEX_ARXIV)
        return [{**row, "source": "openalex-arxiv"} for row in rows]
    return [row for row in rows if not since or (row["year"] or 0) >= since]


SOURCES = {
    "s2": search_s2,
    "openalex": search_openalex,
    "arxiv": search_arxiv,
    "arxiv-new": functools.partial(search_arxiv, order="submittedDate"),
}


def paper_from_s2(key: str, ids: dict) -> dict:
    return from_s2(ask_s2("s2-paper", s2_path(key), {"fields": S2_FIELDS}))


def paper_from_arxiv(key: str, ids: dict) -> dict | None:
    return next(iter(ask_arxiv({"id_list": ids["arxiv"], "max_results": 1})), None) if ids.get("arxiv") else None


def doi_of(ids: dict) -> str | None:
    return ids.get("doi") or (f"10.48550/arxiv.{ids['arxiv']}" if ids.get("arxiv") else None)


def paper_from_openalex(key: str, ids: dict) -> dict | None:
    work = f"doi:{doi_of(ids)}" if doi_of(ids) else ids.get("openalex")
    return from_openalex(ask_openalex(f"/works/{work}", {"select": OPENALEX_FIELDS})) if work else None


LOOKUPS = {
    "url": (),
    "openalex": (paper_from_openalex,),
    "doi": (paper_from_openalex, paper_from_arxiv, paper_from_s2),
}


def paper(key: str) -> dict:
    key = canonical(key)
    kind, _, value = key.partition(":")
    ids, found, down = {kind.lower(): value}, {}, None
    for ask in LOOKUPS.get(kind.lower(), (paper_from_s2, paper_from_arxiv, paper_from_openalex)):
        try:
            answer = or_none(ask, key, ids) or {}
        except SourceDown as err:
            down = err
            warn(f"{err}; trying the next source")
            continue
        found = {**answer, **{name: value for name, value in found.items() if value}}
        ids = {**found, **ids}
        if found.get("abstract"):
            return found
    if not found:
        raise down or SystemExit(f"FAILED paper {key}: not found")
    return found


def on_openalex(key: str) -> dict:
    kind, _, value = canonical(key).partition(":")
    found = or_none(paper_from_openalex, key, {kind.lower(): value})
    if not found:
        raise SystemExit(f"FAILED {key}: OpenAlex has no paper with this DOI, arXiv ID or OpenAlex ID")
    return found


def refs(key: str) -> list[dict]:
    return [from_openalex(work) for work in works("cited_by", [on_openalex(key)["openalex"]], OPENALEX_FIELDS)]


def links(path: str, limit: int, since: int | None, skip: str | None) -> list[dict]:
    papers = load(path)["papers"]
    index = Index(papers)
    skipped = set(probes(on_openalex(skip))) if skip else set()
    kept = [row for row in papers.values() if row.get("decision") in ADVANCE and skipped.isdisjoint(probes(row))]
    ids = [row["openalex"] for row in kept if row.get("openalex")]
    dois = [doi_of(row) for row in kept if not row.get("openalex") and doi_of(row)]
    seeds = {
        work["id"]: work
        for field, values in (("openalex_id", ids), ("doi", dois))
        for work in works(field, values, OPENALEX_LINKS)
    }
    few_citations = [short(name) for name, work in seeds.items() if work["cited_by_count"] <= MAX_CITATIONS]
    years = [f"publication_year:>{since - 1}"] if since else []
    count: Counter = Counter()
    for work in works("cites", few_citations, OPENALEX_LINKS, *years, batch=CITING_BATCH):
        count[work["id"]] = len(seeds.keys() & work["referenced_works"])
    for work in seeds.values():
        count.update(work["referenced_works"])
    warn(
        f"followed the {len(seeds)} of {len(kept)} papers found on OpenAlex to {len(count)} linked ones "
        f"(references only for the {len(seeds) - len(few_citations)} with over {MAX_CITATIONS} citations)"
    )
    names = [short(name) for name, _ in count.most_common()]
    linked = map(from_openalex, works("openalex_id", names, OPENALEX_FIELDS, *years))
    new = (row for row in linked if not index.find(row) and skipped.isdisjoint(probes(row)))
    return list(itertools.islice(new, limit))


def closest(title: str, rows: list[dict]) -> dict:
    def similarity(row: dict) -> float:
        return difflib.SequenceMatcher(None, norm_title(title), norm_title(row["title"]), autojunk=False).ratio()

    if not rows:
        return {"query": title, "found": False}
    best = max(rows, key=similarity)
    return {"query": title, "found": True, "similarity": round(similarity(best), 3), **best}


def verify(title: str) -> dict:
    params = {"query": title, "fields": S2_FIELDS}
    try:
        answer = or_none(ask_s2, "s2-search", "/paper/search/match", params) or {}
    except SourceDown as err:
        warn(f"{err}; matching the title on OpenAlex")
        return closest(title, search_openalex(re.sub(r"[\W_]", " ", title), TITLE_CANDIDATES, None, "search"))
    return closest(title, [from_s2(paper) for paper in (answer.get("data") or [])[:1]])


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        description="Search Semantic Scholar, OpenAlex and arXiv, and print one JSON record per line.",
        epilog=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = top.add_subparsers(dest="command", required=True)

    def command(name: str, run: Callable, text: str, target: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        sub.add_argument("target", metavar=target)
        return sub

    search = command("search", lambda a: SOURCES[a.source](a.target, a.limit, a.since), "search one source", "QUERY")
    search.add_argument("--source", choices=SOURCES, default="openalex")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--since", type=int, metavar="YEAR")
    command("paper", lambda a: [paper(a.target)], "print one paper", "KEY")
    command("refs", lambda a: refs(a.target), "print the papers it cites", "KEY")
    most_linked = "print the new papers with the most citations to and from a ledger's included ones"
    follow = command("links", lambda a: links(a.target, a.limit, a.since, a.skip), most_linked, "LEDGER")
    follow.add_argument("--limit", type=int, default=300)
    follow.add_argument("--since", type=int, metavar="YEAR")
    follow.add_argument("--skip", metavar="KEY", help="leave out this paper and its citations")
    command("verify", lambda a: [verify(a.target)], "print the closest match to a title", "TITLE")
    return top


def main() -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    args = parser().parse_args()
    what = f"{args.command} {args.source if args.command == 'search' else args.target}"
    try:
        rows = args.run(args)
    except urllib.error.HTTPError as err:
        warn(f"FAILED {what}: HTTP {err.code}")
        return 1
    except SourceDown as err:
        warn(f"UNAVAILABLE {what}: {err}")
        return 5
    for row in rows:
        show(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
