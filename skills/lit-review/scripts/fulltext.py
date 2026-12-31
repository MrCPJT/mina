#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import gzip
import html
import http.client
import io
import ipaddress
import json
import re
import shutil
import signal
import socket
import string
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scholar
from evidence import text_problems
from ledger import load, visible, warn

HELP = """\
exit codes, each with a line on stderr:
  1  FAILED         a source refused the request, or the key is unknown
  2  NOTHING SAVED  no open copy and no abstract, or a REJECTED file
  5  UNAVAILABLE    no full text, and a source was down, so fetch it again later
"""

ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
PMC = "https://pmc-oa-opendata.s3.amazonaws.com"
WEB_ADDRESS = re.compile(r"https?://(?:[\w-]+\.)+[a-z][\w-]*(?::\d+)?(?:/|$)", re.ASCII | re.IGNORECASE)
NO_SCRIPTS = ("semanticscholar.org/", "ncbi.nlm.nih.gov/", "doi.org/10.48550/")
VPN_STAND_INS = ipaddress.ip_network("198.18.0.0/15")
TIMEOUT, COPY_SECONDS, PDF_SECONDS = 60, 110, 15
MAX_BYTES, MAX_NAME, MAX_SHOWN = 60_000_000, 200, 200
LONG_PDF_CHARS = 20_000
COMMENT = re.compile("comment|reply|correction|corrigendum|erratum", re.IGNORECASE)

CITATION_PDF = re.compile(
    r"""<meta[^<>]+name=["']?citation_pdf_url\b[^<>]+content=["']([^"']+)["']"""
    r"""|<meta[^<>]+content=["']([^"']+)["'][^<>]+name=["']?citation_pdf_url\b""",
    re.IGNORECASE,
)
MATH = re.compile(r"<math\b.*?</math>", re.DOTALL)
MATH_MARKS = {"msup": "^", "msubsup": "^", "mfrac": "/"}
TABLE_LINE = re.compile(r"^\s*Table \w|\S {2,}\S.*\S {2,}\S")
SKIP_TAGS = set("script style nav header footer noscript svg button annotation annotation-xml".split())
BLOCK_TAGS = set("p div section article tr li br h1 h2 h3 h4 h5 h6 table figcaption".split())
XML_TEXT_TAGS = set("article-title title head p figDesc tr row break".split())


class PageReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in SKIP_TAGS:
            self.skipping += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS and self.skipping:
            self.skipping -= 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.parts.append(data)


def may_open(url: str) -> bool:
    return bool(WEB_ADDRESS.match(url)) and not any(site in url for site in NO_SCRIPTS)


class Redirects(urllib.request.HTTPRedirectHandler):
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, request, response, code, message, headers, url):
        if not may_open(url):
            raise ValueError("redirected to an address that scripts may not open")
        return super().redirect_request(request, response, 307 if code == 308 else code, message, headers, url)


def check_public(ip: str) -> None:
    address = ipaddress.ip_address(ip)
    if not (address.is_global or address in VPN_STAND_INS):
        raise ValueError("the address is on this computer or its network")


class PublicConnection:
    def connect(self) -> None:
        super().connect()
        check_public(self.sock.getpeername()[0])


class PublicWeb(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def do_open(self, connection, request, **options):
        if request.has_proxy() or request._tunnel_host:
            with contextlib.suppress(OSError):
                for found in socket.getaddrinfo(urllib.parse.urlsplit(request.full_url).hostname, None):
                    check_public(found[4][0])
        else:
            connection = type("Connection", (PublicConnection, connection), {})
        return super().do_open(connection, request, **options)


OPENER = urllib.request.build_opener(Redirects, PublicWeb)


def tag_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def xml_text(element: ET.Element) -> str:
    tag = tag_name(element)
    if tag in SKIP_TAGS:
        return ""
    parts = [xml_text(child) for child in element]
    if tag in MATH_MARKS and parts:
        parts = [f"({part})" if re.search(r"\w\s*[+−-]", part) else part for part in parts]
        parts[-1] = MATH_MARKS[tag] + parts[-1]
    if tag in ("tr", "row"):
        text = " | ".join(" ".join(part.split()) for part in parts)
    elif tag == "alternatives":
        text = min(filter(str.strip, parts), key=len, default="")
    else:
        text = (element.text or "") + "".join(part + (child.tail or "") for part, child in zip(parts, element))
    if tag == "sup":
        return f"^{text}"
    return f"\n{text}\n" if tag in XML_TEXT_TAGS else text


def xml_lines(element: ET.Element) -> Iterator[str]:
    if tag_name(element) in XML_TEXT_TAGS:
        yield from xml_text(element).split("\n")
    else:
        for child in element:
            yield from xml_lines(child)


def xml_to_text(body: bytes) -> str:
    if re.search(rb"<!(?:ENTITY|ATTLIST)", body):
        raise ValueError("the XML defines entities or attributes of its own")
    root = ET.fromstring(re.sub(rb"\s+", b" ", body))
    return "\n\n".join(" ".join(line.split()) for line in xml_lines(root) if line.strip())


def math_to_text(formula: re.Match[str]) -> str:
    try:
        return html.escape(xml_text(ET.fromstring(formula[0].replace("&nbsp;", " "))))
    except ET.ParseError:
        return formula[0]


def html_to_text(page: str) -> str:
    page = MATH.sub(math_to_text, page)
    page = re.sub(r"<sup\b[^>]*>", r"\g<0>^", page, flags=re.IGNORECASE)
    reader = PageReader()
    reader.feed(page)
    text = re.sub(r"[ \t]+", " ", "".join(reader.parts))
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def pdftotext(body: bytes, *options: str) -> str:
    done = subprocess.run(["pdftotext", *options, "-", "-"], input=body, capture_output=True, timeout=PDF_SECONDS)
    if done.returncode:
        raise ValueError("pdftotext could not read this PDF")
    return done.stdout.decode(errors="replace")


def pdf_to_text(body: bytes) -> str:
    if not shutil.which("pdftotext"):
        raise ValueError("reading PDFs needs pdftotext, which comes with poppler")
    lines = pdftotext(body, "-layout").splitlines()
    rows = [re.sub(" {2,}", " | ", line.strip()) for line in lines if TABLE_LINE.search(line)]
    return "\n".join([pdftotext(body), "Tables, row by row", *rows])


def bytes_to_text(body: bytes, name: str, content_type: str = "") -> str:
    if body.startswith(b"%PDF-"):
        return pdf_to_text(body)
    if body.startswith(b"\x1f\x8b"):
        body = gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_BYTES)
    body = body.removeprefix(b"\xef\xbb\xbf")
    start = body[:5000].lstrip()
    if start.startswith((b"<?xml", b"<!DOCTYPE article", b"<article", b"<TEI")) and re.search(b"<article|<TEI", start):
        return xml_to_text(body)
    charset = re.search(r'charset="?([\w-]+)', content_type, re.IGNORECASE)
    page = body.decode(charset[1] if charset else "utf-8", errors="replace")
    if "html" in content_type or name.lower().endswith((".html", ".htm")) or "<html" in page[:2000].lower():
        return html_to_text(page)
    return page


def address(text: str) -> str:
    return urllib.parse.quote(text, safe=string.punctuation)


def pdf_link(body: bytes, page: str) -> str | None:
    match = CITATION_PDF.search(body[:200_000].decode(errors="replace"))
    return address(urllib.parse.urljoin(page, html.unescape(match[1] or match[2]))) if match else None


def download(url: str) -> tuple[bytes, str]:
    place = urllib.parse.urlsplit(url)
    if place.hostname in ARXIV_HOSTS:
        return scholar.get(f"https://export.arxiv.org{place.path}", "arxiv"), ""
    if url.startswith(f"{PMC}/"):
        return scholar.get(url, "pmc"), ""
    with OPENER.open(scholar.request(url), timeout=TIMEOUT) as response:
        return response.read(MAX_BYTES), response.headers.get("Content-Type", "")


def openalex_copies(work: str) -> tuple[list[str], str, list[str]]:
    found = scholar.ask_openalex(f"/works/{work}", {"select": f"{scholar.OPENALEX_FIELDS},ids,content_urls"})
    places = [place for place in found.get("locations") or [] if place.get("is_oa")]
    copies = [place[kind] for kind in ("pdf_url", "landing_page_url") for place in places if place.get(kind)]
    pmcid = re.search(r"pmc(?:/articles/)?(\d+)", f"{found.get('ids')} {copies}", re.IGNORECASE)
    stored = found.get("content_urls") or {}
    cached = [stored[kind] for kind in ("grobid_xml", "pdf") if stored.get(kind)]
    return copies, f"PMC{pmcid[1]}" if pmcid else "", cached


def pmc_copies(pmcid: str) -> list[str]:
    listing = scholar.get(f"{PMC}/?list-type=2&delimiter=/&prefix={pmcid}.", "pmc").decode()
    return [f"{PMC}/{name}/{name}.xml" for name in reversed(re.findall(r"<Prefix>(PMC[\d.]+)/</Prefix>", listing))]


def s2_copies(key: str) -> list[str]:
    found = scholar.ask_s2("s2-paper", scholar.s2_path(key), {"fields": "openAccessPdf"}).get("openAccessPdf") or {}
    return [found["url"]] if found.get("url") else []


def reason(err: BaseException) -> str:
    if isinstance(err, urllib.error.HTTPError):
        return f"HTTP {err.code}"
    name = type(err).__name__
    return name if isinstance(err, http.client.HTTPException) else f"{name}: {str(err)[:MAX_SHOWN]}"


class Fetch:
    def __init__(self, paper: dict) -> None:
        self.paper = paper
        self.web = paper["key"].startswith("url:")
        self.seen: set[str] = set()
        self.down: list[str] = []

    def attempt(self, name: str, step: Callable, *args) -> Any:
        try:
            return step(*args)
        except (Exception, SystemExit) as err:
            if isinstance(err, scholar.SourceDown):
                self.down.append(str(err).partition(":")[0])
            elif isinstance(err, OSError) and "timed out" in str(err):
                self.down.append("a slow site")
            warn(f"{name[:MAX_SHOWN]} failed: {reason(err)}")
            return None

    def own_id(self, kind: str) -> str | None:
        prefix, _, value = self.paper["key"].partition(":")
        return self.paper.get(kind) or (value if prefix == kind else None)

    def urls(self) -> Iterator[str]:
        if self.web:
            yield self.paper.get("url") or self.paper["key"][4:]
            return
        arxiv, doi, work, s2 = map(self.own_id, ("arxiv", "doi", "openalex", "s2"))
        if arxiv:
            yield f"https://arxiv.org/html/{arxiv}"
            yield f"https://arxiv.org/pdf/{arxiv}"
        work = f"doi:{doi}" if doi else work
        found = self.attempt("openalex", openalex_copies, work) if work else None
        copies, pmcid, cached = found or ([], "", [])
        if pmcid:
            yield from self.attempt("pmc", pmc_copies, pmcid) or []
        yield from copies
        ids = {"doi": doi, "arxiv": arxiv, "s2": s2}
        key = next((f"{kind}:{value}" for kind, value in ids.items() if value), None)
        if key:
            yield from self.attempt("s2", s2_copies, key) or []
        if scholar.secret("openalex-api-key"):
            yield from cached

    def read(self, url: str, follow: bool = True) -> tuple[str, str] | None:
        if url in self.seen or not may_open(url):
            return None
        self.seen.add(url)
        body, content_type = download(url)
        is_pdf = body.startswith(b"%PDF-")
        pdf = pdf_link(body, url) if follow and not is_pdf else None
        found = self.attempt(pdf, self.read, pdf, False) if pdf else None
        if found:
            return found
        text, title = bytes_to_text(body, url, content_type), self.paper.get("title") or ""
        whole_pdf = is_pdf and (len(text) >= LONG_PDF_CHARS or COMMENT.search(title))
        problems = text_problems(text, title, need_body=not self.web and not whole_pdf)
        if problems:
            warn(f"rejected {url[:MAX_SHOWN]}: {'; '.join(problems)}")
            return None
        return text, url


def save(args: argparse.Namespace, text: str, access: str, source: str) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    text, name = visible(text), re.sub(r"[:/]", "_", args.key).encode()[:MAX_NAME].decode(errors="ignore")
    path = args.out / f"{name}.txt"
    path.write_text(text)
    meta = {"key": args.key, "access": access, "source": source}
    (args.out / f"{name}.meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    print(f"SAVED {path}: access {access}, {len(text)} characters, from {source[:MAX_SHOWN]}")


def find_paper(args: argparse.Namespace) -> dict:
    if args.ledger:
        paper = load(args.ledger)["papers"].get(args.key)
        if not paper:
            raise SystemExit(f"FAILED {args.key}: not in the ledger")
        return paper
    if not args.key.startswith("url:"):
        return {**scholar.paper(args.key), "key": args.key}
    if not args.title:
        raise SystemExit(f"FAILED {args.key}: a url: key needs --title when there is no ledger")
    return {"key": args.key, "title": args.title}


def too_slow(*_) -> None:
    raise scholar.SourceDown(f"a slow site: stopped after {COPY_SECONDS} seconds")


def cmd_fetch(args: argparse.Namespace) -> int:
    fetch = Fetch(find_paper(args))
    signal.signal(signal.SIGALRM, too_slow)
    for url in map(address, fetch.urls()):
        signal.setitimer(signal.ITIMER_REAL, COPY_SECONDS, 1)
        found = fetch.attempt(url, fetch.read, url)
        signal.setitimer(signal.ITIMER_REAL, 0)
        if found:
            text, source = found
            save(args, text, "full_text", source)
            return 0
    record = None if fetch.web else fetch.attempt("abstract", scholar.paper, args.key)
    usable = record and not text_problems(record["abstract"], record["title"], "abstract")
    if usable:
        save(args, f"{record['title']}\n\n{record['abstract']}", "abstract", "looked-up abstract")
    else:
        warn(f"NOTHING SAVED for {args.key}")
    if fetch.down:
        down = ", ".join(dict.fromkeys(fetch.down))
        warn(f"UNAVAILABLE {args.key}: no full text, and no answer from {down}; fetch it again later")
        return 5
    return 0 if usable else 2


def cmd_add(args: argparse.Namespace) -> int:
    paper = find_paper(args)
    try:
        text = bytes_to_text(args.file.read_bytes(), args.file.name)
        problems = text_problems(text, paper.get("title") or "")
    except Exception as err:
        problems = [f"{type(err).__name__}: {err}"]
    if problems:
        warn(f"REJECTED {args.file}: {'; '.join(problems)}")
        return 2
    save(args, text, "full_text", f"user file {args.file.name}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        description="Save the text of a paper, once it is clear that the text is the paper.",
        epilog=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = top.add_subparsers(dest="command", required=True)

    def command(name: str, run: Callable, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        sub.add_argument("key")
        sub.add_argument("--out", type=Path, required=True, metavar="FOLDER")
        return sub

    fetch = command("fetch", cmd_fetch, "download an open copy, or save the abstract when there is none")
    fetch.add_argument("--ledger", help="look the key up here, not at the sources")
    fetch.add_argument("--title", help="the title of a url: key that is in no ledger")
    add = command("add", cmd_add, "use a PDF, HTML or text file that you already have")
    add.add_argument("file", type=Path)
    add.add_argument("--ledger", required=True)
    return top


def main() -> int:
    args = parser().parse_args()
    try:
        return args.run(args)
    except scholar.SourceDown as err:
        warn(f"UNAVAILABLE {args.key}: {err}")
        return 5
    except urllib.error.HTTPError as err:
        warn(f"FAILED {args.key}: HTTP {err.code}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
