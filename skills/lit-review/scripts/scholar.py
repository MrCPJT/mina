#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import difflib
import fcntl
import functools
import hashlib
import http.client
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
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ledger import new_key, norm_title, show, warn

HELP = """\
keys look like arxiv:1706.03762, doi:10.1000/xyz, s2:<paperId> or openalex:W123

exit codes, each with a line on stderr:
  1  FAILED       a source refused the request, or none of them knows the paper
  3  DEFERRED     refs or cites, while Semantic Scholar is down
  4  EMPTY        refs found no reference list, so treat it as missing
  5  UNAVAILABLE  every source that could answer is down
"""

S2_API = "https://api.semanticscholar.org/graph/v1"
S2_FIELDS = "paperId,title,year,venue,authors,citationCount,externalIds,abstract,url"
OPENALEX_API = "https://api.openalex.org"
OPENALEX_FIELDS = (
    "id,display_name,publication_year,doi,cited_by_count,authorships,primary_location,locations,abstract_inverted_index"
)
OPENALEX_ARXIV = "locations.source.id:S4306400194"
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_ID = re.compile(
    r"(?:10\.48550/arxiv\.|arxiv\.org/(?:abs|pdf|html)/|^arxiv:)(\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})", re.IGNORECASE
)
ARXIV_STOPWORDS = set("a an and are by can do for from how in is of on or the to what which who with".split())
ARXIV_MAX_TERMS = 5
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

USER_AGENT = "mina/0.2.0 (+https://github.com/MrCPJT/mina)"
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CACHE = Path.home() / ".cache/lit-review"
CACHE_SECONDS = 7 * 24 * 3600
BREAKER_SECONDS = 15 * 60
TIMEOUT = 30
CALL_SPACING = {"s2": 1.1, "arxiv": 3.1}
DEFAULT_SPACING = 0.2
PATIENT, HASTY = (2, 5, 10, 20, 40), (2, 5)
RETRY_WAITS = {"arxiv": (3, 10), "s2-graph": PATIENT, "openalex": PATIENT}

ABSTRACT_CHARS = 5000
MAX_AUTHORS = 3
GRAPH_PAGE, GRAPH_PAGES = 1000, 3
TITLE_CANDIDATES = 5


class SourceDown(RuntimeError):
    pass


@functools.lru_cache(maxsize=None)
def secret(service: str) -> str:
    value = os.environ.get(service.upper().replace("-", "_"), "").strip()
    if not value and shutil.which("security"):
        command = ["security", "find-generic-password", "-s", service, "-w"]
        value = subprocess.run(command, capture_output=True, text=True).stdout.strip()
    return value


def contact_email() -> str:
    email = secret("lit-review-email")
    return email if EMAIL.fullmatch(email) else ""


def user_agent() -> str:
    email = contact_email()
    return f"{USER_AGENT} (mailto:{email})" if email else USER_AGENT


def read_time(path: Path) -> float:
    try:
        return float(path.read_text())
    except (OSError, ValueError):
        return 0.0


def wait_turn(source: str) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"rate-{source}"
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        time.sleep(max(0.0, read_time(path) + CALL_SPACING.get(source, DEFAULT_SPACING) - time.time()))
        path.write_text(f"{time.time():.3f}")


def check_breaker(endpoint: str) -> None:
    left = read_time(CACHE / f"down-{endpoint}") - time.time()
    if left > 0:
        raise SourceDown(f"{endpoint}: skipped after recent failures; retry in {left:.0f}s")


def trip_breaker(endpoint: str, seconds: float = BREAKER_SECONDS) -> None:
    (CACHE / f"down-{endpoint}").write_text(f"{time.time() + seconds:.0f}")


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
        return float((err.headers or {}).get("Retry-After") or 0)
    return 0.0


def redact(url: str) -> str:
    return re.sub(r"((?:api_key|email)=)[^&]+", r"\1REDACTED", url)


def get(url: str, endpoint: str, headers: dict | None = None) -> bytes:
    cached = read_cache(url)
    if cached is not None:
        return cached
    check_breaker(endpoint)
    source = endpoint.partition("-")[0]
    waits = PATIENT if source == "s2" and secret("s2-api-key") else RETRY_WAITS.get(endpoint, HASTY)
    headers = {"User-Agent": user_agent(), **(headers or {})}
    asked = 0.0
    for wait in (0, *waits):
        time.sleep(max(wait, asked))
        asked = 0.0
        wait_turn(source)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as response:
                body = response.read()
        except http.client.InvalidURL:
            raise
        except urllib.error.HTTPError as err:
            if err.code != 429 and err.code < 500:
                raise
            asked = retry_after(err)
            if asked > sum(waits):
                trip_breaker(endpoint, asked)
                raise SourceDown(f"{endpoint}: the server asked for a {asked:.0f}s pause: {redact(url)}") from err
            warn(f"[{source}] HTTP {err.code}, retrying")
        except (OSError, http.client.HTTPException) as err:
            warn(f"[{source}] {type(err).__name__}: {err}, retrying")
        else:
            write_cache(url, body)
            return body
    trip_breaker(endpoint)
    minutes = BREAKER_SECONDS // 60
    raise SourceDown(f"{endpoint}: gave up after {len(waits)} retries; skipping it for {minutes} min: {redact(url)}")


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
    key = secret("s2-api-key")
    return json.loads(get(api_url(S2_API, path, params), endpoint, {"x-api-key": key} if key else None))


def ask_openalex(path: str, params: dict) -> dict:
    key = secret("openalex-api-key")
    return json.loads(get(api_url(OPENALEX_API, path, {**params, "api_key": key} if key else params), "openalex"))


def ask_arxiv(params: dict) -> list[dict]:
    feed = ET.fromstring(get(f"{ARXIV_API}?{urllib.parse.urlencode(params)}", "arxiv"))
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
    doi = doi.lower().removeprefix("https://doi.org/") if doi else None
    arxiv = re.sub(r"v\d+$", "", arxiv or arxiv_from(doi) or "") or None
    authors = [author for author in authors or [] if author]
    link = f"https://arxiv.org/abs/{arxiv}" if arxiv else f"https://doi.org/{doi}" if doi else None
    row = {
        "title": " ".join((title or "").split()),
        "year": year,
        "venue": venue or None,
        "authors": ", ".join(authors[:MAX_AUTHORS]) + (" et al." if len(authors) > MAX_AUTHORS else ""),
        "citations": citations,
        "arxiv": arxiv,
        "doi": doi,
        "s2": s2,
        "openalex": openalex,
        "url": url or link,
        "source": source,
        "abstract": " ".join((abstract or "").split())[:ABSTRACT_CHARS],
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
        openalex=(work.get("id") or "").rsplit("/", 1)[-1],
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


def search_s2(query: str, limit: int, since: int | None) -> list[dict]:
    if not secret("s2-api-key"):
        warn("s2: no S2_API_KEY and no s2-api-key in the Keychain; skipping S2 search")
        return []
    params = {"query": query, "limit": limit, "fields": S2_FIELDS, **({"year": f"{since}-"} if since else {})}
    return [from_s2(paper) for paper in ask_s2("s2-search", "/paper/search", params).get("data") or []]


def search_openalex(query: str, limit: int, since: int | None, *filters: str) -> list[dict]:
    if since:
        filters = (f"from_publication_date:{since}-01-01", *filters)
    params = {"search": re.sub(r"[?*]", " ", query), "per_page": limit, "select": OPENALEX_FIELDS}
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
        rows = search_openalex(query, limit, since, OPENALEX_ARXIV)
        return [{**row, "source": "openalex-arxiv"} for row in rows]
    return [row for row in rows if not since or (row["year"] or 0) >= since]


SOURCES = {
    "s2": search_s2,
    "openalex": search_openalex,
    "arxiv": search_arxiv,
    "arxiv-new": functools.partial(search_arxiv, order="submittedDate"),
}


def paper_from_s2(key: str) -> dict:
    return from_s2(ask_s2("s2-paper", s2_path(key), {"fields": S2_FIELDS}))


def paper_from_openalex(work: str) -> dict:
    return from_openalex(ask_openalex(f"/works/{work}", {"select": OPENALEX_FIELDS}))


def paper(key: str) -> dict:
    key = canonical(key)
    kind, _, value = key.partition(":")
    kind = kind.lower()
    found = other = down = None
    if kind == "url":
        raise SystemExit(f"FAILED paper {key}: not found")
    if kind != "openalex":
        try:
            found = or_none(paper_from_s2, key)
        except SourceDown as err:
            down = err
            warn(f"{err}; falling back")
    if found and found["abstract"]:
        return found
    ids = {kind: value, **{name: known for name, known in (found or {}).items() if known}}
    arxiv, doi, work = ids.get("arxiv"), ids.get("doi"), ids.get("openalex")
    if arxiv:
        try:
            other = next(iter(ask_arxiv({"id_list": arxiv, "max_results": 1})), None)
        except SourceDown as err:
            down = err
            warn(f"{err}; trying OpenAlex")
            doi = doi or f"10.48550/arxiv.{arxiv}"
    if (doi or work) and not (other and other["abstract"]):
        other = or_none(paper_from_openalex, f"doi:{doi}" if doi else work) or other
    if found and other:
        return {**found, "abstract": other["abstract"]}
    if not found and not other:
        raise down or SystemExit(f"FAILED paper {key}: not found")
    return found or other


def graph(key: str, direction: str, limit: int) -> list[dict]:
    key = canonical(key)
    edges, side = {"refs": ("references", "citedPaper"), "cites": ("citations", "citingPaper")}[direction]
    path, page, rows = f"{s2_path(key)}/{edges}", {"next": 0}, []
    for _ in range(GRAPH_PAGES):
        params = {"fields": S2_FIELDS, "limit": GRAPH_PAGE, "offset": page["next"]}
        page = ask_s2("s2-graph", path, params)
        rows += [from_s2(row[side]) for row in page.get("data") or [] if (row.get(side) or {}).get("title")]
        if "next" not in page:
            break
    if direction == "refs" and not rows:
        cache_path(api_url(S2_API, path, params)).unlink(missing_ok=True)
    if direction == "cites":
        rows.sort(key=lambda row: (row["year"] or 0, row["citations"] or 0), reverse=True)
    more = "at least " if "next" in page else ""
    if more or len(rows) > limit:
        warn(f"CAPPED {direction} {key}: kept {min(limit, len(rows))} of {more}{len(rows)}")
    return rows[:limit]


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
        return closest(title, search_openalex(re.sub(r"[\W_]", " ", title), TITLE_CANDIDATES, None))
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
    refs = command("refs", lambda a: graph(a.target, "refs", a.limit), "print the papers it cites", "KEY")
    refs.add_argument("--limit", type=int, default=200)
    newest = "print the papers citing it, newest first"
    cites = command("cites", lambda a: graph(a.target, "cites", a.limit), newest, "KEY")
    cites.add_argument("--limit", type=int, default=150)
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
        waits = args.command in ("refs", "cites")
        warn(f"{'DEFERRED' if waits else 'UNAVAILABLE'} {what}: {err}")
        return 3 if waits else 5
    if args.command == "refs" and not rows:
        warn(f"EMPTY {what}: no reference list found, so treat it as missing")
        return 4
    for row in rows:
        show(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
