#!/usr/bin/env python3
# fmt: off

# Lawful full text for SciX records: find readable copies of an article, download and validate them, and prepare their text for reading.
#   1. fetch: resolve the identifier's metadata through SciX, or arXiv when SciX lacks the record; collect candidates from arXiv, the SciX resolver, and optionally Unpaywall; try them by version authority and priority, and keep the first copy that validates as the article.
#   2. import: prepare a user-supplied PDF or HTML copy through the same checks, under the version the user states.
#   3. outline: infer the section outline of prepared text, using a fetch manifest's HTML headings when one is given.
#   4. render: render at most twenty PDF pages as PNG images for visual reading.
# Validation rejects access, login, and challenge pages, subscription previews, abstract landing pages, and copies whose title differs from the record; a PDF without a usable text layer is kept for visual reading.
# Output: fetch and import keep the artifacts, their prepared text, and one manifest per request in a directory per identifier, which every spelling of the identifier shares, under the cache root (--cache-dir, NASA_ADS_CACHE_DIR, or the platform cache directory) and capture the record in the personal library; render writes PNG pages beside the PDF unless --output-dir is given; each command prints one JSON object.
# Run: python fulltext.py fetch|import|outline|render ...; literature_db.py, library_catalog.py, and library_web.py also import its identifier, hashing, file and JSON, and outline helpers.

import argparse, codecs, hashlib, ipaddress, json, os, re, shutil, subprocess, sys, unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

import ads_api

# Release and external requests
VERSION            = "3.4.0"
DEFAULT_MAX_BYTES  = 100 * 1024 * 1024  # largest download per candidate, in bytes
METADATA_MAX_BYTES = 5 * 1024 * 1024    # largest arXiv or Unpaywall metadata response, in bytes
DEFAULT_TIMEOUT    = 45.0               # seconds per request
UNPAYWALL_URL      = "https://api.unpaywall.org/v2"

# Identifiers; ARXIV_VERSION_RE finds an explicit version such as v2 at the end of an arXiv ID that arxiv_id_from_value returns
ARXIV_NEW_RE     = re.compile(r"^(\d{4}\.\d{4,5}(?:v\d+)?)$", re.IGNORECASE)
ARXIV_OLD_RE     = re.compile(r"^([a-z][a-z0-9.-]*/\d{7}(?:v\d+)?)$", re.IGNORECASE)
ARXIV_VERSION_RE = re.compile(r"v\d+$")
ARXIV_DOI_PREFIX = "10.48550/"  # DOIs arXiv registers for its own preprints; one opens the abstract page of its preprint
DOI_RE           = re.compile(r"^10\.\d{4,9}/\S+$", re.IGNORECASE)

# HTML parsing
CHARSET_SNIFF_BYTES = 2048  # leading bytes of a page searched for the charset its meta element declares
HTML_CHARSET_RE     = re.compile(rb"<meta\b[^>]*?\bcharset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)  # meta charset, alone or in a Content-Type content attribute
BLOCK_TAGS          = {"address", "article", "aside", "blockquote", "br", "caption", "dd", "div", "dl", "dt", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "p", "pre", "section", "table", "td", "th", "tr"}
SKIP_TAGS           = {"annotation", "button", "canvas", "form", "nav", "noscript", "script", "style"}
HEADING_TAGS        = {"h1", "h2", "h3", "h4", "h5", "h6"}
FOCUS_TAGS          = {"article", "main"}
TEX_SCRIPT_TYPES    = {"math/tex", "math/latex"}
# MathML children after the base become scripts, fraction parts, or root indices: parent tag -> {child position: (prefix, suffix)}
MATH_CHILD_AFFIXES = {
    "msup"       : {1: ("^{", "}")},
    "msub"       : {1: ("_{", "}")},
    "msubsup"    : {1: ("_{", "}"), 2: ("^{", "}")},
    "munder"     : {1: ("_{", "}")},
    "mover"      : {1: ("^{", "}")},
    "munderover" : {1: ("_{", "}"), 2: ("^{", "}")},
    "mfrac"      : {0: ("(", ")"), 1: ("/(", ")")},
    "mroot"      : {0: ("root(", ""), 1: (", ", ")")},
}

# Extraction modes recorded with prepared text; cached full text prepared under another mode is prepared again from its artifact, so change a mode whenever the extraction or validation rules of its format change
HTML_TEXT_MODE = "math-markup"    # scripts kept as ^{...} and _{...}, math as TeX
PDF_TEXT_MODE  = "reading-order"  # pdftotext in reading order, so the columns of a page stay apart

# HTML validation: the page must hold the article, not an access page, a subscription preview, or a landing page
FOCUS_MIN_WORDS        = 250    # article or main content with fewer words gives way to the whole page
MIN_ARTICLE_WORDS      = 300    # a page with fewer readable words is not an article
ACCESS_MARKER_CHARS    = 10000  # access-page markers count within this many leading characters
ACCESS_PAGE_MAX_WORDS  = 2000   # a page with an access marker and fewer words is an access page
PREVIEW_MIN_BODY_WORDS = 1500   # a page with a preview marker needs this many words before the references
STRUCTURE_MIN_HEADINGS = 3      # a page without article or main content passes with this many headings
UNSTRUCTURED_MIN_WORDS = 2500   # or with this many words
# Phrases of access, login, and challenge pages, and of subscription previews
ACCESS_PAGE_MARKERS          = ("access denied", "enable javascript and cookies to continue", "verify you are human", "captcha", "purchase access", "institutional sign in")
SUBSCRIPTION_PREVIEW_MARKERS = ("this is a preview of subscription content", "access through your institution", "buy this article", "subscribe to this journal", "purchase on springerlink", "get full access to this article", "rent this article", "log in to view full text", "sign in to view full text")

# Landing pages carry an abstract, author and affiliation lists, and references; real articles, including short research notes, carry far more body prose
MIN_BODY_PROSE_WORDS = 300  # words of body prose a full article has after its abstract
ABSTRACT_SKIP_WORDS  = 500  # words of prose after an Abstract heading taken as the abstract
LABEL_MAX_WORDS      = 12   # a non-prose paragraph this short is a heading or label, which ends the abstract
PROSE_MIN_WORDS      = 12   # running text has at least this many words,
PROSE_MAX_COMMAS     = 0.2  # at most this many commas per word,
PROSE_MIN_LOWERCASE  = 0.4  # and at least this share of lowercase words
PROSE_MIN_CJK        = 24   # Chinese, Japanese, or Korean text with this many characters is running text
# Line that heads a reference list
REFERENCE_LIST_HEADING_RE = re.compile(
    r"^\s*(?:references|bibliography|reference list|literature cited|works cited)"
    r"(?:\s*\(\d+\))?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
MARKUP_SPAN_RE    = re.compile(r"\$\$.+?\$\$|\$[^$\n]+\$|[\^_]\{[^{}\n]*\}", re.DOTALL)  # math and script markup, which prose detection reads past
LOWERCASE_WORD_RE = re.compile(r"[a-z][a-z'-]*[.,;:)]?")
CJK_CHARACTER_RE  = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")  # kana, CJK ideographs with extension A, and Hangul syllables

# Title identity: the copy's leading text must hold a share of the record title's words
TITLE_WORD_MIN_LENGTH = 4      # shorter title words are ignored
TITLE_SEARCH_CHARS    = 20000  # leading characters of the copy searched for title words
TITLE_MIN_OVERLAP     = 0.35   # least share of title words found

# PDF text layer: a usable layer holds PDF_WORDS_PER_PAGE words per page, a requirement kept between PDF_MIN_WORDS and PDF_MAX_REQUIRED_WORDS in all, and PDF_MIN_PAGE_CHARACTERS characters per page
PDF_WORDS_PER_PAGE      = 25
PDF_MIN_WORDS           = 100
PDF_MAX_REQUIRED_WORDS  = 1000
PDF_MIN_PAGE_CHARACTERS = 100
PDFINFO_TIMEOUT         = 60   # seconds for pdfinfo to count the pages
PDFTOTEXT_TIMEOUT       = 180  # seconds for pdftotext to extract the text

# Section outline
OUTLINE_LIMIT           = 200  # most headings an outline returns by default
MAX_HEADING_CHARACTERS  = 180  # a longer text line is not a heading
MARKUP_OUTLINE_SECTIONS = 5    # HTML headings that place this many sections, or as many as the inferred outline, are used
MAX_NUMBER_STEP         = 6    # largest step to the next section number, and largest first number of a new subsection level
FRONT_MATTER_HEADING    = "Front matter"
ROMAN_VALUES            = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
REFERENCE_HEADINGS      = {"references", "bibliography"}
# Numbered heading lines; section numbers have at most two digits per level, so years and measurements opening a wrapped text line are not headings
OUTLINE_NUMBERED_RE = re.compile(
    r"^(?:§\s*\d{1,2}(?:\.\d{1,2}){0,3}\s+|"
    r"(?:\d{1,2}(?:\.\d{1,2}){0,3}|[A-Z]\.\d{1,2}(?:\.\d{1,2}){0,2}|"
    r"(?-i:[IVXLC]+)(?:\.\d{1,2}){1,3})[.)]?\s+|"
    r"[IVXLC]+[.)]\s+|"
    r"(?-i:[IVXLC]+)\s+(?=(?-i:[A-Z]))|"
    r"(?:Appendix|Supplement)\s+[A-Z0-9]+[:.)]?\s+)(\S.*)$",
    re.IGNORECASE,
)
# Unnumbered heading lines naming a standard section
OUTLINE_NAMED_RE = re.compile(
    r"^(?:abstract|introduction|background|observations?|data|methods?|"
    r"analysis|results?|discussion|conclusions?|summary|limitations?|"
    r"acknowledg(?:e)?ments?|references|bibliography)$",
    re.IGNORECASE,
)
# Lines that hold only a measurement or a date
MEASUREMENT_ONLY_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*"
    r"(?:uJy|μJy|mJy|Jy|Hz|kHz|MHz|GHz|THz|μs|us|ms|s|min|h|d|yr|"
    r"eV|keV|MeV|GeV|TeV|K|pc|kpc|Mpc|Gpc|mm|cm|m|km|"
    r"deg|arcsec|mas|rad|mag|%)$",
    re.IGNORECASE,
)
DATE_ONLY_RE = re.compile(
    r"^\d{1,2}\s+(?:January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+\d{4}$",
    re.IGNORECASE,
)
APPENDIX_HEADING_RE = re.compile(r"^(?:Appendix|Supplement)\s+[A-Z0-9]+[:.)]?\s+", re.IGNORECASE)
HEADING_WORD_RE     = re.compile(r"[^\W\d_]{2,}")  # a word of two or more letters, which a heading title holds
# Arabic or Roman section number opening a heading, and the mark after it
SECTION_NUMBER_RE = re.compile(r"^(?:§\s*)?(\d{1,2}(?:\.\d{1,2}){0,3}|[IVXLC]+(?:\.\d{1,2}){0,3})([.)]?)\s", re.IGNORECASE)
# Heading that opens with a section, letter, Roman, or appendix number
NUMBERED_HEADING_RE = re.compile(
    r"^(?:§\s*)?(?:\d{1,2}(?:\.\d{1,2}){0,3}[.):]?|[A-Z](?:\.\d{1,2}){1,3}[.):]?|"
    r"[A-Z][.)]|(?-i:[IVXLC]+)[.):]?|(?:appendix|supplement)\s+[A-Z0-9]+[.):]?)"
    r"\s+\S",
    re.IGNORECASE,
)

# Candidate ranking: candidates are tried by version authority, then by priority, lower first
VERSION_AUTHORITY = {"published": 0, "accepted": 1, "preprint": 2, "scan": 3}
ARXIV_PRIORITIES  = {"html": 50, "pdf": 55}  # priorities of the HTML and PDF candidates of an arXiv ID, listed in this order
# SciX resolver link subtype -> (source, version, format, priority)
RESOLVER_LINK_TYPES = {
    "PUB_HTML"    : ("publisher", "published", "html", 10),
    "PUB_PDF"     : ("publisher", "published", "pdf", 15),
    "AUTHOR_HTML" : ("author", "accepted", "html", 30),
    "AUTHOR_PDF"  : ("author", "accepted", "pdf", 35),
    "EPRINT_HTML" : ("repository", "preprint", "html", 50),
    "EPRINT_PDF"  : ("repository", "preprint", "pdf", 55),
    "ADS_PDF"     : ("ads", "scan", "pdf", 70),
}
RESTRICTED_PUBLISHER_DELAY = 20  # added to the priority of a publisher link not known to be open
UNPAYWALL_VERSIONS         = {"publishedVersion": "published", "acceptedVersion": "accepted", "submittedVersion": "preprint"}
UNPAYWALL_PRIORITIES       = {"published": 10, "accepted": 30, "preprint": 50, "unknown": 80}  # priority of an Unpaywall landing page by version
UNPAYWALL_PDF_DELAY        = 5  # added to the priority of the PDF link of a location
UNPAYWALL_ORDER_DELAY      = 9  # largest priority added for a later location, 1 per location after the best
LOCAL_CONTENT_TYPES        = {".pdf": "application/pdf", ".html": "text/html", ".htm": "text/html", ".xhtml": "application/xhtml+xml"}


# Error of a command: fetch and import report it in the result of its identifier; render and outline print it as "error: <message>" and return exit_code
class FullTextError(Exception):

    def __init__(self, message, exit_code=1):

        super().__init__(message)
        self.exit_code = exit_code


# A full-text location to try
@dataclass(frozen=True)
class Candidate:

    source    : str                     # publisher, author, arxiv, repository, ads, or user
    version   : str                     # published, accepted, preprint, scan, or unknown
    format    : str                     # html or pdf, as the source advertises it
    url       : str
    priority  : int                     # lower is tried first among candidates of one version
    link_type : str | None = None       # SciX resolver link type, UNPAYWALL, or user-supplied
    license   : str | None = None       # license that Unpaywall reports
    access    : str        = "unknown"  # open, unknown, or user


# A downloaded response
@dataclass(frozen=True)
class Downloaded:

    body         : bytes
    final_url    : str  # URL after redirects
    content_type : str  # lowercase media type without parameters


# Value as a list of strings: a string becomes a one-item list, None items of a list are dropped, and any other value gives []
def list_value(value):

    if isinstance(value, str): return [value]
    if isinstance(value, list): return [str(item) for item in value if item is not None]

    return []


# First string of a value as list_value reads it, or None
def first_value(value):

    values = list_value(value)

    return values[0] if values else None


# Current UTC time in ISO 8601 with a Z suffix
def utc_now():

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# SHA-256 hex digest of bytes
def sha256_bytes(body):

    return hashlib.sha256(body).hexdigest()


# SHA-256 hex digest of a file, read in 1 MiB chunks
def sha256_file(path):

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024): digest.update(chunk)

    return digest.hexdigest()


# SHA-256 of text after NFKC normalization and whitespace collapsing, so that copies differing only in layout share it
def canonical_text_sha256(text):

    normalized = unicodedata.normalize("NFKC", text)
    normalized = re.sub(r"\s+", " ", normalized).strip()

    return sha256_bytes(normalized.encode("utf-8"))


# Write bytes to path through a temporary file and a rename, so the file holds either the old or the new content
def atomic_write_bytes(path, body):

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(body)
        os.replace(temporary, path)
    finally:
        if temporary.exists(): temporary.unlink()


# Write text to path atomically as UTF-8
def atomic_write_text(path, text):

    atomic_write_bytes(path, text.encode("utf-8"))


# Indented JSON text, the form of manifest and backup files and of the digest template
def pretty_json(value):

    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


# Write a value to path atomically as indented JSON
def write_json_file(path, value):

    atomic_write_text(path, pretty_json(value))


# Text with CRLF and CR line ends made LF, spaces and tabs collapsed within each line, lines stripped, and blank lines reduced to single ones between paragraphs
def normalize_text(value):

    value = value.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in value.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw_line).strip()
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    while lines and not lines[-1]: lines.pop()

    return "\n".join(lines)


# Number of words, each opening with a letter or digit and running through letters, digits, underscores, apostrophes, and hyphens
def count_words(value):

    return len(re.findall(r"\b[^\W_][\w'-]*\b", value))


# arXiv ID, with any explicit version written as a lowercase v and a number, in an identifier or an arXiv abs, html, pdf, or src URL; None when there is none
def arxiv_id_from_value(value):

    candidate = value.strip()
    candidate = re.sub(r"^arxiv:\s*", "", candidate, flags=re.IGNORECASE)
    parsed    = urlsplit(candidate)
    if parsed.scheme and (parsed.hostname or "").lower() in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}:
        match = re.match(r"^/(?:abs|html|pdf|src)/(.+?)(?:\.pdf)?$", parsed.path)
        if not match: return None
        candidate = unquote(match.group(1))
    candidate = candidate.strip().rstrip("/")
    if ARXIV_NEW_RE.fullmatch(candidate) or ARXIV_OLD_RE.fullmatch(candidate): return re.sub(r"V(?=\d+$)", "v", candidate)

    return None


# arXiv IDs among identifiers and URLs, without repeats, in first-seen order
def arxiv_ids_in(values):

    return list(dict.fromkeys(arxiv_id for arxiv_id in map(arxiv_id_from_value, values) if arxiv_id))


# (first, last) of a one-based page number or inclusive range such as 3 or 1-10; None for other text or a descending range
def parse_page_range(value):

    match = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", value)
    if not match: return None
    first, last = int(match[1]), int(match[2] or match[1])

    return (first, last) if 1 <= first <= last else None


# DOI in an identifier, a doi: prefix, or a doi.org URL, without trailing periods; None when there is none
def doi_from_value(value):

    candidate = value.strip()
    candidate = re.sub(r"^doi:\s*", "", candidate, flags=re.IGNORECASE)
    parsed    = urlsplit(candidate)
    if parsed.scheme and parsed.netloc.lower() in {"doi.org", "dx.doi.org"}: candidate = unquote(parsed.path.lstrip("/"))
    candidate = candidate.strip().rstrip(".")

    return candidate if DOI_RE.fullmatch(candidate) else None


# Kind and normalized form of an identifier: ("arxiv", ID), ("doi", DOI), or ("bibcode", bibcode); other input raises FullTextError
def classify_identifier(identifier):

    arxiv_id = arxiv_id_from_value(identifier)
    if arxiv_id: return "arxiv", arxiv_id
    doi = doi_from_value(identifier)
    if doi: return "doi", doi
    stripped = re.sub(r"^bibcode:\s*", "", identifier.strip(), flags=re.IGNORECASE)
    if not stripped or any(character.isspace() for character in stripped): raise FullTextError(f"Unsupported identifier: {identifier!r}")

    return "bibcode", stripped


# Directory name of an identifier, the same for all its spellings: its kind and normalized form from classify_identifier, as at most 80 readable characters and 10 hex digits of their SHA-256, which keep names distinct
def cache_key(identifier):

    kind, normalized = classify_identifier(identifier)
    name             = f"{kind}:{normalized.casefold() if kind == 'doi' else normalized}"  # a DOI is case-insensitive
    readable         = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    digest           = sha256_bytes(name.encode("utf-8"))[:10]

    return f"{readable[:80]}-{digest}"


# Reject an external URL that is not HTTPS, carries credentials, or names a local or non-public host
def validate_external_url(url):

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https": raise FullTextError(f"External full-text URL must use HTTPS: {url}")
    if not parsed.hostname or parsed.username or parsed.password: raise FullTextError(f"Invalid external full-text URL: {url}")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith((".local", ".localhost")): raise FullTextError(f"Local external target is not allowed: {url}")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if not address.is_global: raise FullTextError(f"Non-public external target is not allowed: {url}")


# Candidate URL moved from HTTP to HTTPS, without its fragment, and validated
def normalize_candidate_url(url):

    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme == "http": scheme = "https"
    normalized = urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
    validate_external_url(normalized)

    return normalized


# Redirect handler for external downloads: follows at most five redirects, each to a public HTTPS address
class SafeRedirectHandler(HTTPRedirectHandler):

    def __init__(self):

        super().__init__()
        self.redirects = 0

    # Count the redirect and validate its target before following it
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):

        self.redirects += 1
        if self.redirects > 5: raise FullTextError("External source exceeded five redirects.")
        validate_external_url(new_url)

        return super().redirect_request(request, file_pointer, code, message, headers, new_url)


# Download an external URL, reading at most max_bytes of body; the URL and, through SafeRedirectHandler, each redirect target must be public HTTPS addresses
#   opener : callable that opens the request in place of the default opener
#   return : Downloaded; HTTP and network failures raise FullTextError
def fetch_external(url, *, timeout, max_bytes, opener=None):

    validate_external_url(url)
    request      = Request(url, headers={"Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.2", "Accept-Encoding": "identity", "User-Agent": ads_api.USER_AGENT}, method="GET")
    open_request = opener or build_opener(SafeRedirectHandler()).open
    try:
        with open_request(request, timeout=timeout) as response:
            body_parts = []
            total      = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk: break
                total += len(chunk)
                if total > max_bytes: raise FullTextError(f"External source exceeds the {max_bytes // (1024 * 1024)} MiB limit.")
                body_parts.append(chunk)
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            return Downloaded(body=b"".join(body_parts), final_url=response.geturl(), content_type=content_type)
    except HTTPError as exc:
        if 300 <= exc.code < 400: raise FullTextError(f"External source returned HTTP {exc.code}; redirect was rejected.") from exc
        raise FullTextError(f"External source returned HTTP {exc.code} {exc.reason}.") from exc
    except (OSError, HTTPException) as exc:  # URLError, timeouts, and connections reset while the body is read are OSErrors
        reason = getattr(exc, "reason", exc)
        raise FullTextError(f"Unable to reach external full-text source: {reason}") from exc


# Text of an HTML page in the encoding it declares: a UTF-8 or UTF-16 byte-order mark, else the meta charset in its first CHARSET_SNIFF_BYTES bytes; UTF-8 when it declares none or one that Python does not decode
# As browsers do, a page that declares ISO-8859-1 or ASCII is read as Windows-1252, whose extra characters such pages use for quotes and dashes
def decode_html(body):

    if body.startswith(b"\xef\xbb\xbf"): return body.decode("utf-8-sig", errors="replace")
    if body.startswith((b"\xff\xfe", b"\xfe\xff")): return body.decode("utf-16", errors="replace")
    declared = HTML_CHARSET_RE.search(body[:CHARSET_SNIFF_BYTES])
    try:
        charset = codecs.lookup(declared[1].decode("ascii")).name if declared else "utf-8"
        return body.decode("cp1252" if charset in {"iso8859-1", "ascii"} else charset, errors="replace")
    except LookupError:  # an unknown charset name, or a codec such as base64 that does not decode bytes to text
        return body.decode("utf-8", errors="replace")


# Text pieces of an HTML page: those of the whole page, those inside article or main elements, the headings, and the title
# Superscripts and subscripts become ^{...} and _{...} so that 10^{16} stays distinct from 1016. MathML contributes its TeX source, from the alttext attribute or a TeX annotation, as $...$, or as $$...$$ on its own line for a displayed equation; MathML without TeX keeps its scripts and fractions. <script type="math/tex"> contributes its TeX the same way.
class ReadableHTMLParser(HTMLParser):

    def __init__(self):

        super().__init__(convert_charrefs=True)
        self.all_parts          = []     # text pieces of the whole page
        self.focus_parts        = []     # text pieces inside article or main elements
        self.heading_parts      = []     # text pieces of the heading being read
        self.headings           = []     # normalized heading texts in document order
        self.skip_depth         = 0      # depth inside SKIP_TAGS elements, whose text is dropped
        self.focus_depth        = 0
        self.heading_depth      = 0
        self.title_depth        = 0
        self.title_parts        = []     # text pieces of the title element
        self.scripts            = []     # open sup and sub elements as (tag, text pieces), innermost last
        self.tex_script         = None   # TeX pieces of an open math/tex script, None outside one
        self.tex_script_display = False  # the open TeX script is a displayed equation
        self.math               = None   # state of an open math element (see start_math), None outside one

    # Add a text piece to the innermost open script, or to the page, focus, and heading texts it belongs to
    def append(self, value):

        if self.skip_depth: return
        if self.scripts:
            self.scripts[-1][1].append(value)
            return
        self.all_parts.append(value)
        if self.focus_depth: self.focus_parts.append(value)
        if self.heading_depth: self.heading_parts.append(value)

    # Add TeX with its whitespace collapsed, inline as $...$ or displayed as a $$...$$ line
    def append_tex(self, tex, display):

        tex = " ".join(tex.split())
        if tex: self.append(f"\n$${tex}$$\n" if display else f"${tex}$")

    # Close the innermost sup or sub element, adding its text as ^{...} or _{...}
    def close_script(self):

        kind, parts = self.scripts.pop()
        content     = " ".join("".join(parts).split())
        if content: self.append(("^{" if kind == "sup" else "_{") + content + "}")

    # Open a math element; its state collects TeX and fallback text until the element closes
    def start_math(self, attributes):

        self.math = {
            "alttext"    : attributes.get("alttext", ""),                     # TeX from the alttext attribute
            "display"    : attributes.get("display", "").lower() == "block",  # a displayed equation
            "parts"      : [],                                                # MathML text with script and fraction marks, used when no TeX is given
            "tex"        : [],                                                # text of a TeX annotation
            "stack"      : [],                                                # open MathML elements as [tag, children seen, suffix]
            "annotation" : False,                                             # inside a TeX annotation
            "ignore"     : 0,                                                 # depth inside another annotation, whose content is dropped
        }

    # Close the open math element, adding its TeX, or its text when it carries none; does nothing outside math
    def finish_math(self):

        math, self.math = self.math, None
        if math is None: return
        tex = math["alttext"] or "".join(math["tex"])
        if tex.strip():
            self.append_tex(tex, math["display"])
            return
        text = " ".join("".join(math["parts"]).split())
        if text: self.append(f"\n{text}\n" if math["display"] else text)

    # Start tag inside math: TeX annotations are collected, other annotations dropped, and a MathML element opens with the prefix its position under the parent calls for
    def math_starttag(self, tag, attributes):

        if self.math["ignore"]:
            self.math["ignore"] += 1
            return
        if tag == "annotation" and "tex" in attributes.get("encoding", "").lower():
            self.math["annotation"] = True
            return
        if tag in {"annotation", "annotation-xml"}:
            self.math["ignore"] = 1
            return
        prefix = suffix = ""
        if self.math["stack"]:
            parent         = self.math["stack"][-1]
            prefix, suffix = MATH_CHILD_AFFIXES.get(parent[0], {}).get(parent[1], ("", ""))
            parent[1]     += 1
        if tag == "msqrt": prefix, suffix = prefix + "sqrt(", ")" + suffix
        self.math["parts"].append(prefix)
        self.math["stack"].append([tag, 0, suffix])

    # End tag inside math: closes an annotation, the math element, or the open MathML elements down to the matching one, adding their suffixes
    def math_endtag(self, tag):

        if self.math["ignore"]:
            self.math["ignore"] -= 1
            return
        if self.math["annotation"]:
            if tag == "annotation": self.math["annotation"] = False
            return
        if tag == "math":
            self.finish_math()
            return
        if not any(entry[0] == tag for entry in self.math["stack"]): return
        while self.math["stack"]:
            entry = self.math["stack"].pop()
            self.math["parts"].append(entry[2])
            if entry[0] == tag: break

    # Start tag: routes math and TeX scripts, skips SKIP_TAGS content, and opens scripts, focus, heading, title, and block elements
    # HTMLParser gives tag and attribute names in lowercase and reports no tags inside a script element.
    def handle_starttag(self, tag, attrs):

        attributes = {name: value or "" for name, value in attrs}
        if self.math is not None:
            if tag not in BLOCK_TAGS:
                self.math_starttag(tag, attributes)
                return
            self.finish_math()
        if tag == "script" and not self.skip_depth:
            kind = attributes.get("type", "").lower().replace(" ", "")
            if kind.split(";")[0] in TEX_SCRIPT_TYPES:
                self.tex_script         = []
                self.tex_script_display = "mode=display" in kind
                return
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth: return
        if tag == "math":
            self.start_math(attributes)
            return
        if tag in {"sup", "sub"}:
            self.scripts.append((tag, []))
            return
        if tag in FOCUS_TAGS: self.focus_depth += 1
        if tag in HEADING_TAGS:
            self.heading_depth += 1
            self.heading_parts  = []
        if tag == "title": self.title_depth += 1
        if tag in BLOCK_TAGS: self.append("\n")

    # End tag: closes what handle_starttag opened and records a finished heading; inside a TeX script the only end tag is its own
    def handle_endtag(self, tag):

        if self.math is not None:
            if tag not in BLOCK_TAGS:
                self.math_endtag(tag)
                return
            self.finish_math()
        if self.tex_script is not None:
            tex, self.tex_script = "".join(self.tex_script), None
            self.append_tex(tex, self.tex_script_display)
            return
        if tag in SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth: return
        if tag in {"sup", "sub"}:
            if self.scripts and self.scripts[-1][0] == tag: self.close_script()
            return
        if tag in BLOCK_TAGS:
            # A superscript or subscript never spans a block boundary
            while self.scripts: self.close_script()
            self.append("\n")
        if tag in HEADING_TAGS and self.heading_depth:
            heading = normalize_text("".join(self.heading_parts))
            if heading: self.headings.append(heading)
            self.heading_depth -= 1
            self.heading_parts  = []
        if tag == "title" and self.title_depth: self.title_depth -= 1
        if tag in FOCUS_TAGS and self.focus_depth: self.focus_depth -= 1

    # Text: goes to the open math element or TeX script, else to the page and the title
    def handle_data(self, data):

        if self.math is not None:
            if not self.math["ignore"]: (self.math["tex"] if self.math["annotation"] else self.math["parts"]).append(data)
            return
        if self.tex_script is not None:
            self.tex_script.append(data)
            return
        if self.skip_depth: return
        self.append(data)
        if self.title_depth: self.title_parts.append(data)

    # End of the page: parse the text still buffered, then close math and scripts left open by malformed markup
    def close(self):

        super().close()
        self.finish_math()
        while self.scripts: self.close_script()


# Text before the reference list, which starts at the last reference-list heading; publisher pages often link References from a table of contents first
def text_before_references(value):

    matches = list(REFERENCE_LIST_HEADING_RE.finditer(value))

    return value[: matches[-1].start()] if matches else value


# Paragraphs of text joined across hard line wraps, each with whether it opens an abstract; an Abstract line starts a new paragraph
def text_paragraphs(text):

    lines          = []
    opens_abstract = False
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if line.casefold().rstrip(":. ") == "abstract":
            if lines: yield " ".join(lines), opens_abstract
            lines, opens_abstract = [], True
        elif line:
            lines.append(line)
        elif lines:
            yield " ".join(lines), opens_abstract
            lines, opens_abstract = [], False
    if lines: yield " ".join(lines), opens_abstract


# Words of body prose before the reference list, and whether an abstract was seen
# Prose is running text: after math and script markup are left out, a paragraph with PROSE_MIN_CJK Chinese, Japanese, or Korean characters, or with enough words, few commas, and mostly lowercase words. Author and affiliation lists and reference entries consist of names, initials, places, and numbers, so few of their words are lowercase. Two CJK characters count as one word. The first ABSTRACT_SKIP_WORDS words of prose after an Abstract heading are the abstract and do not count; a short paragraph that is not prose, a heading or label, ends the abstract.
def body_prose(text):

    total           = 0
    abstract_seen   = False
    abstract_budget = 0  # words of the abstract still to skip
    for paragraph, opens_abstract in text_paragraphs(text_before_references(text)):
        # An Abstract heading starts the words to skip
        if opens_abstract:
            abstract_seen   = True
            abstract_budget = ABSTRACT_SKIP_WORDS

        # Skip a paragraph that is not prose
        plain     = MARKUP_SPAN_RE.sub(" ", paragraph)
        cjk       = len(CJK_CHARACTER_RE.findall(plain))
        tokens    = plain.split()
        lowercase = sum(1 for token in tokens if LOWERCASE_WORD_RE.fullmatch(token))
        if cjk < PROSE_MIN_CJK and (len(tokens) < PROSE_MIN_WORDS or plain.count(",") > PROSE_MAX_COMMAS * len(tokens) or lowercase < PROSE_MIN_LOWERCASE * len(tokens)):
            if abstract_budget and len(paragraph.split()) <= LABEL_MAX_WORDS: abstract_budget = 0
            continue

        # Count its words, less those still taken as the abstract
        words            = count_words(CJK_CHARACTER_RE.sub(" ", plain)) + cjk // 2
        skipped          = min(words, abstract_budget)
        abstract_budget -= skipped
        total           += words - skipped

    return total, abstract_seen


# Share of the title's words of at least TITLE_WORD_MIN_LENGTH characters that the first TITLE_SEARCH_CHARS characters of text hold, ignoring case; None when the title is missing or has no such word
def title_overlap(title, text):

    expected = {word for word in re.findall(r"[a-z0-9]+", (title or "").casefold()) if len(word) >= TITLE_WORD_MIN_LENGTH}
    if not expected: return None
    found = set(re.findall(r"[a-z0-9]+", text[:TITLE_SEARCH_CHARS].casefold()))

    return len(expected & found) / len(expected)


# Readable text of an HTML candidate and its statistics, after checking that the page holds the article
#   body           : HTML bytes, decoded as decode_html reads them
#   expected_title : title of the target record, or None to skip the identity check
#   return         : text and its statistics; a page that is not the article raises FullTextError
def extract_html(body, expected_title):

    # Readable text: the article or main content when it holds FOCUS_MIN_WORDS words, else the whole page
    parser = ReadableHTMLParser()
    parser.feed(decode_html(body))
    parser.close()
    page_text  = normalize_text("".join(parser.all_parts))
    focus_text = normalize_text("".join(parser.focus_parts))
    used_focus = count_words(focus_text) >= FOCUS_MIN_WORDS
    text       = focus_text if used_focus else page_text
    word_count = count_words(text)
    page_lower = page_text.lower()

    # Reject access pages, subscription previews, short or unstructured pages, and abstract landing pages
    if any(marker in page_lower[:ACCESS_MARKER_CHARS] for marker in ACCESS_PAGE_MARKERS) and word_count < ACCESS_PAGE_MAX_WORDS: raise FullTextError("HTML candidate is an access, login, or challenge page.")
    if any(marker in page_lower for marker in SUBSCRIPTION_PREVIEW_MARKERS):
        body_words = count_words(text_before_references(text))
        if body_words < PREVIEW_MIN_BODY_WORDS: raise FullTextError(f"HTML candidate is a subscription preview ({body_words} words before the references).")
    if word_count < MIN_ARTICLE_WORDS: raise FullTextError(f"HTML candidate contains too little article text ({word_count} words).")
    if not used_focus and len(parser.headings) < STRUCTURE_MIN_HEADINGS and word_count < UNSTRUCTURED_MIN_WORDS: raise FullTextError("HTML candidate does not expose a full article structure.")
    # An abstract landing page has an abstract and almost no body prose; short documents without an abstract, such as telegrams, notices, and software records, are complete as served
    body_prose_words, abstract_seen = body_prose(text)
    if abstract_seen and body_prose_words < MIN_BODY_PROSE_WORDS: raise FullTextError(f"HTML candidate is a landing page without the article body ({body_prose_words} words of body prose after the abstract).")

    # Check the identity: the leading text holds enough of the record title's words
    overlap = title_overlap(expected_title, page_text)
    if overlap is not None and overlap < TITLE_MIN_OVERLAP: raise FullTextError("HTML title does not match the target record.")

    # Outline from the page headings; in the reference list only appendix headings count
    outline       = []
    in_references = False
    for heading in parser.headings:
        if in_references:
            if not APPENDIX_HEADING_RE.match(heading): continue
            in_references = False
        outline.append(heading)
        if heading.casefold() in REFERENCE_HEADINGS: in_references = True
        if len(outline) >= OUTLINE_LIMIT: break

    return text, {
        "characters"          : len(text),
        "words"               : word_count,
        "text_mode"           : HTML_TEXT_MODE,
        "body_prose_words"    : body_prose_words,
        "headings"            : len(outline),
        "outline"             : outline,
        "focused_article"     : used_focus,
        "document_title"      : normalize_text("".join(parser.title_parts)) or None,
        "title_token_overlap" : overlap,
    }


# Section number of a numbered heading and its notation, or None for an unnumbered heading
# "3.1 Data" gives ((3, 1), (False, "")) and "IV. RESULTS" gives ((4,), (True, ".")): the notation tells Roman from Arabic numerals and records the mark after the number.
def section_number(heading):

    match = SECTION_NUMBER_RE.match(heading)
    if not match: return None
    top, *rest = match.group(1).split(".")
    if top.isdigit():
        value = int(top)
    else:
        value = previous = 0
        for character in reversed(top.lower()):
            digit    = ROMAN_VALUES[character]
            value   += -digit if digit < previous else digit
            previous = max(previous, digit)

    return (value, *(int(part) for part in rest)), (not top.isdigit(), match.group(2))


# Whether section number current, a tuple such as (3, 1), can come next after previous
# A sibling or an ancestor's sibling advances by 1 to MAX_NUMBER_STEP, and a section opened below another starts at most at MAX_NUMBER_STEP.
def follows(previous, current):

    shared = 0
    while shared < min(len(previous), len(current)) and previous[shared] == current[shared]: shared += 1
    if shared == len(current): return False
    if shared < len(previous):
        if not 1 <= current[shared] - previous[shared] <= MAX_NUMBER_STEP: return False
        shared += 1

    return all(part <= MAX_NUMBER_STEP for part in current[shared:])


# Headings without the numbered ones whose numbers do not ascend in reading order
# The section numbers of an article form one ascending chain, so the longest such chain marks the real headings, and a stray numbered line between them, such as "28 January to 29 August" or "1 Jy ms" after section 3.1, falls outside it. Among chains of equal length the one in a single notation wins. Numbering may start again after an unnumbered heading such as Methods. Unnumbered and appendix headings are kept as they are.
def ordered_numbering(headings):

    numbers  = [section_number(heading) for heading in headings]
    numbered = [index for index, number in enumerate(numbers) if number is not None]
    best     = {}  # heading index -> (length, steps within one notation) of the best chain ending there
    before   = {}  # heading index -> the previous heading index in that chain
    for position, index in enumerate(numbered):
        number, notation           = numbers[index]
        best[index], before[index] = (1, 0), None
        for earlier in numbered[:position]:
            earlier_number, earlier_notation = numbers[earlier]
            restart = number[0] <= 1 and any(numbers[between] is None for between in range(earlier + 1, index))
            if not (restart or follows(earlier_number, number)): continue
            length, uniform = best[earlier]
            score           = (length + 1, uniform + (notation == earlier_notation))
            if score >= best[index]: best[index], before[index] = score, earlier
    kept = set()
    last = max(numbered, key=lambda index: (best[index], index), default=None)
    while last is not None:
        kept.add(last)
        last = before[last]

    return [heading for index, heading in enumerate(headings) if numbers[index] is None or index in kept]


# Section headings inferred from prepared text, in reading order, at most limit of them
# Publisher pages often repeat the heading list as a table of contents before the article, so a repeated heading keeps its last occurrence, an unnumbered entry gives way to the numbered heading of the same title, and the reference list starts at the last References heading, after which only appendix headings count. Numbered lines outside the ascending order of section numbers are dropped.
def infer_text_outline(value, *, limit=OUTLINE_LIMIT):

    # Heading lines as (line, comparison key, casefolded title of a numbered heading or None)
    candidates = []
    for raw_line in value.splitlines():
        line = " ".join(raw_line.split())
        if not line or len(line) > MAX_HEADING_CHARACTERS: continue
        if MEASUREMENT_ONLY_RE.fullmatch(line) or DATE_ONLY_RE.fullmatch(line): continue
        if re.match(r"^(?:Figure|Table)\s+\d", line, re.IGNORECASE): continue
        match = OUTLINE_NUMBERED_RE.match(line)
        if match:
            heading_text = match.group(1)
            # A title opens with a letter or digit and holds a word; equation and table fragments such as "2 = 3.529) is" or "10 3 p = 10 4" do neither
            if not heading_text[0].isalnum() or not HEADING_WORD_RE.search(heading_text): continue
            if ". " in heading_text or heading_text[0].islower(): continue
            candidates.append((line, line.casefold(), heading_text.casefold()))
        elif OUTLINE_NAMED_RE.match(line) and line[0].isupper():
            # Lowercase single words are usually figure labels in PDF text
            candidates.append((line, line.casefold(), None))

    # Keep the last occurrence of each heading, and in the reference list only appendix headings
    reference_starts = [index for index, (_line, key, _title) in enumerate(candidates) if key in REFERENCE_HEADINGS]
    references_at    = reference_starts[-1] if reference_starts else len(candidates)
    numbered_titles  = {title for _line, _key, title in candidates if title}
    last_index       = {key: index for index, (_line, key, _title) in enumerate(candidates)}
    headings         = []
    in_references    = False
    for index, (line, key, title) in enumerate(candidates):
        if index == references_at:
            in_references = True
        elif in_references:
            if not APPENDIX_HEADING_RE.match(line): continue
            in_references = False
        if last_index[key] != index or (title is None and key in numbered_titles): continue
        headings.append(line)

    return ordered_numbering(headings)[:limit]


# Comparison key of a heading that ignores case, spacing, and punctuation
def heading_key(value):

    return " ".join(re.sub(r"[^\w\s]", " ", str(value).casefold()).split())


# Sections from headings placed on lines: each runs from its line to the next heading, and text before the first heading becomes a front-matter section
#   placed : (heading, zero-based line index) pairs in line order
#   return : one dict per section with the heading, its one-based line, the number of lines, and the start and end character offsets in text
def sections_from_placements(text, placed):

    lines  = text.split("\n")
    starts = [0]  # character offset at which each line starts
    for line in lines[:-1]: starts.append(starts[-1] + len(line) + 1)
    if not placed or (placed[0][1] > 0 and text[: starts[placed[0][1]]].strip()): placed = [(FRONT_MATTER_HEADING, 0), *placed]
    sections = []
    for position, (heading, index) in enumerate(placed):
        next_index = placed[position + 1][1] if position + 1 < len(placed) else len(lines)
        end        = starts[next_index] if next_index < len(lines) else len(text)
        sections.append({"heading": heading, "line": index + 1, "lines": next_index - index, "start": starts[index], "end": end})

    return sections


# Sections of text at the given headings, each placed on the first matching line after the previous one; headings that match no line are left out
# A heading wrapped over two lines is placed on the first of them.
def locate_headings(text, headings):

    lines  = [" ".join(line.split()).casefold() for line in text.split("\n")]
    placed = []
    cursor = 0
    for heading in headings:
        heading = " ".join(heading.split())
        key     = heading.casefold()
        for index in range(cursor, len(lines)):
            line = lines[index]
            if line == key or (line and index + 1 < len(lines) and key == f"{line} {lines[index + 1]}"):
                placed.append((heading, index))
                cursor = index + 1
                break

    return sections_from_placements(text, placed)


# Sections with the digest headings added that no located section covers
# A heading matches a whole line or, for a numbered heading such as "V. Searches", the start of a line that continues with the section's first sentence, as PDF text extraction often joins them. A heading that a section already covers, alone or as the start of a longer heading, only moves the search past that section.
def add_reading_headings(text, sections, headings):

    keys     = [heading_key(line) for line in text.split("\n")]
    placed   = [(section["heading"], section["line"] - 1) for section in sections if section["heading"] != FRONT_MATTER_HEADING]
    covered  = {heading_key(heading): index for heading, index in placed}
    occupied = set(covered.values())
    cursor   = 0
    for heading in headings:
        key = heading_key(heading)
        if not key: continue
        existing = next((index for existing_key, index in covered.items() if existing_key == key or existing_key.startswith(key + " ")), None)
        if existing is not None:
            cursor = max(cursor, existing + 1)
            continue
        free  = [index for index in range(cursor, len(keys)) if index not in occupied]
        found = next((index for index in free if keys[index] == key), None)
        if found is None and NUMBERED_HEADING_RE.match(heading.strip()): found = next((index for index in free if keys[index].startswith(key + " ")), None)
        if found is not None:
            placed.append((heading, found))
            covered[key] = found
            occupied.add(found)
            cursor = found + 1
    placed.sort(key=lambda item: item[1])

    return sections_from_placements(text, placed)


# Section spans of prepared text, from the manifest's HTML headings or the outline inferred from the text
#   text             : prepared article text
#   manifest         : fetch manifest of the text, or None
#   limit            : most headings to infer
#   reading_headings : headings a reader recorded in a digest, which fill sections the outline missed
#   return           : sections as sections_from_placements gives them
# The headings of an HTML source come from its markup and are used whenever they place MARKUP_OUTLINE_SECTIONS sections or as many as the inference from the text. A PDF manifest holds the outline its own preparation inferred, so the text is inferred again here. The manifest outline comes from disk, so it is checked here to be a list of strings, and the functions below take headings as strings.
def article_outline(text, manifest=None, *, limit=OUTLINE_LIMIT, reading_headings=()):

    best     = locate_headings(text, infer_text_outline(text, limit=limit))
    selected = (manifest or {}).get("selected") or {}
    outline  = (selected.get("statistics") or {}).get("outline")
    if str(selected.get("actual_format") or "").lower() != "pdf" and isinstance(outline, list) and all(isinstance(item, str) for item in outline):
        markup = locate_headings(text, outline)
        if len(markup) >= min(MARKUP_OUTLINE_SECTIONS, len(best)): best = markup
    if reading_headings: best = add_reading_headings(text, best, reading_headings)

    return best


# Outline rows of text: each section's heading, first line, length in lines, and words
def section_rows(text, sections):

    return [{"heading": section["heading"], "line": section["line"], "lines": section["lines"], "words": count_words(text[section["start"] : section["end"]])} for section in sections]


# Path of an external tool: the file the environment variable names, else name on PATH; None when it is not installed
def find_executable(environ, variable, name):

    configured = environ.get(variable, "").strip()
    if configured:
        path = Path(configured).expanduser()
        if path.is_file(): return str(path.resolve())
        raise FullTextError(f"{variable} does not point to a file: {configured}")

    return shutil.which(name)


# The pypdf module, or None when it is not installed; it is imported on first PDF use, since the import takes a noticeable part of a second
def load_pypdf():

    try:
        import pypdf
    except ImportError:
        return None

    return pypdf


# Page count of a PDF and what counted it: pdfinfo, else pypdf, else a count of page objects; (None, None) when nothing counts
def pdf_page_count(pdf_path, environ):

    pdfinfo = find_executable(environ, "NASA_ADS_PDFINFO", "pdfinfo")
    if pdfinfo:
        try:
            completed = subprocess.run([pdfinfo, str(pdf_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PDFINFO_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            completed = None
        if completed and completed.returncode == 0:
            match = re.search(r"^Pages:\s+(\d+)\s*$", completed.stdout, re.MULTILINE)
            if match: return int(match.group(1)), "pdfinfo"
    pypdf = load_pypdf()
    if pypdf:
        try:
            return len(pypdf.PdfReader(str(pdf_path)).pages), "pypdf"
        except (OSError, ValueError, pypdf.errors.PyPdfError):
            pass
    approximate = len(re.findall(rb"/Type\s*/Page\b", pdf_path.read_bytes()))

    return (approximate or None), ("pdf-marker-count" if approximate else None)


# Normalized text of a PDF in reading order, from pdftotext, else pypdf; pdftotext also leaves the text at text_path
#   return : (text or None, extractor name or None, error message or None)
# Physical-layout extraction places both columns of a two-column page on one line, and whitespace normalization would then interleave them.
def extract_pdf_text(pdf_path, text_path, environ):

    pdftotext = find_executable(environ, "NASA_ADS_PDFTOTEXT", "pdftotext")
    if pdftotext:
        try:
            completed = subprocess.run([pdftotext, "-enc", "UTF-8", str(pdf_path), str(text_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PDFTOTEXT_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return None, "pdftotext", f"pdftotext failed: {exc}"[:300]
        if completed.returncode == 0 and text_path.exists():
            text = text_path.read_text(encoding="utf-8", errors="replace")
            return normalize_text(text), "pdftotext", None
        detail = " ".join((completed.stderr or completed.stdout).split())[:300]
        return None, "pdftotext", detail or "pdftotext failed"
    pypdf = load_pypdf()
    if not pypdf: return None, None, "No PDF text extractor is installed."
    try:
        pages = pypdf.PdfReader(str(pdf_path)).pages
        text  = "\n\n".join((page.extract_text() or "") for page in pages)
        return normalize_text(text), "pypdf", None
    except (OSError, ValueError, pypdf.errors.PyPdfError) as exc:
        return None, "pypdf", str(exc)[:300]


# Status of extracted PDF text, its statistics, and warnings: fulltext when the text layer is usable, needs_visual_reading when it is sparse or no extractor is installed
#   text       : extracted text, or None
#   page_count : page count, or None when unknown
#   extractor  : name of the extractor, or None
def assess_pdf_text(text, page_count, extractor):

    text                = text or ""
    page_denominator    = page_count or 1
    characters          = len(text)
    words               = count_words(text)
    characters_per_page = characters / page_denominator
    minimum_words       = max(PDF_MIN_WORDS, min(PDF_MAX_REQUIRED_WORDS, page_denominator * PDF_WORDS_PER_PAGE))
    warnings            = []
    if extractor is None:
        warnings.append("pdf_text_extractor_unavailable")
        status = "needs_visual_reading"
    elif words < minimum_words or characters_per_page < PDF_MIN_PAGE_CHARACTERS:
        warnings.append("pdf_text_layer_sparse_or_missing")
        status = "needs_visual_reading"
    else:
        status = "fulltext"
    statistics = {
        "characters"          : characters,
        "words"               : words,
        "pages"               : page_count,
        "characters_per_page" : round(characters_per_page, 1),
        "extractor"           : extractor,
        "text_mode"           : PDF_TEXT_MODE if extractor else None,
        "outline"             : infer_text_outline(text),
    }

    return status, statistics, warnings


# Bytes of a file from where its format signature starts, after leading whitespace and a UTF-8 byte-order mark
def signature_bytes(body):

    return body.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip()


# Format of an artifact, pdf or html, from its leading bytes, else from its content type; a PDF type without the PDF signature and other types raise FullTextError
def artifact_format(body, content_type):

    stripped = signature_bytes(body)
    if stripped.startswith(b"%PDF-"): return "pdf"
    if stripped[:200].lower().startswith((b"<!doctype html", b"<html", b"<?xml")): return "html"
    if content_type == "application/pdf": raise FullTextError("PDF response lacks the PDF file signature.")
    if content_type in {"text/html", "application/xhtml+xml"}: return "html"
    raise FullTextError(f"Unsupported full-text content type: {content_type or 'unknown'}")


# Path of the prepared text beside an artifact, named by extraction mode so that text prepared under another mode is kept
def text_file_path(artifact_path, text_mode):

    return artifact_path.with_name(f"{artifact_path.stem}.{text_mode}.txt")


# Validate an article artifact, store it, and prepare its text
#   body            : artifact bytes
#   candidate       : Candidate the artifact came from
#   record_dir      : cache directory of the record; the artifact goes to its artifacts subdirectory
#   expected_title  : title of the target record, or None to skip the identity check
#   final_url       : URL the artifact came from, or None
#   content_type    : media type the server or the file suffix gives
#   required_format : html or pdf when the request asked for one format
#   retrieved_at    : retrieval time kept when a cached artifact is prepared again
#   return          : the manifest's selection: candidate, files, hashes, status, statistics, and warnings
# The content hash identifies the article version: the canonical text hash of full text, the artifact hash of a copy for visual reading.
def prepare_artifact(body, candidate, record_dir, expected_title, *, final_url, content_type, environ, required_format=None, retrieved_at=None):

    selected_format = artifact_format(body, content_type)
    if required_format is not None and selected_format != required_format:
        raise FullTextError(f"Candidate advertised {candidate.format} but returned {selected_format}; {required_format} was required.")
    stem          = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{candidate.source}-{candidate.version}-{selected_format}").strip("-")
    artifact_hash = sha256_bytes(body)
    artifact_path = record_dir / "artifacts" / f"{stem}-{artifact_hash[:16]}.{selected_format}"

    # HTML: the validated page text is the full text, and the page is stored once it validates
    if selected_format == "html":
        text, statistics = extract_html(body, expected_title)
        status, warnings = "fulltext", []
        atomic_write_bytes(artifact_path, body)
        text_path = text_file_path(artifact_path, HTML_TEXT_MODE)

    # PDF: extract and assess the text layer; a sparse layer leaves the article and its identity to visual reading
    # The text is extracted from the stored PDF, so when it names another article the PDF and text this call wrote are removed again; files that existed before the call stay
    else:
        text_path                         = text_file_path(artifact_path, PDF_TEXT_MODE)
        new_files                         = [path for path in (artifact_path, text_path) if not path.exists()]
        atomic_write_bytes(artifact_path, body)
        page_count, page_counter          = pdf_page_count(artifact_path, environ)
        text, extractor, extraction_error = extract_pdf_text(artifact_path, text_path, environ)
        status, statistics, warnings      = assess_pdf_text(text, page_count, extractor)
        overlap                           = title_overlap(expected_title, text) if status == "fulltext" else None
        if overlap is not None and overlap < TITLE_MIN_OVERLAP:
            for path in new_files: path.unlink(missing_ok=True)
            raise FullTextError("PDF text does not match the target title; verify the article identity.")
        if status == "needs_visual_reading": warnings.append("pdf_identity_requires_visual_check")
        statistics["page_counter"] = page_counter
        if extraction_error: warnings.append(f"pdf_extraction_error: {extraction_error}")

    # Prepared text beside the artifact; a PDF without text keeps none
    if text:
        atomic_write_text(text_path, text + "\n")
    else:
        text_path.unlink(missing_ok=True)

    return {
        "candidate"      : asdict(candidate),
        "actual_format"  : selected_format,
        "final_url"      : final_url,
        "artifact_path"  : str(artifact_path),
        "sha256"         : artifact_hash,
        "content_sha256" : canonical_text_sha256(text) if status == "fulltext" else artifact_hash,
        "bytes"          : len(body),
        "content_type"   : content_type or None,
        "retrieved_at"   : retrieved_at or utc_now(),
        "status"         : status,
        "text_path"      : str(text_path) if text else None,
        "text_sha256"    : sha256_bytes((text + "\n").encode("utf-8")) if text else None,
        "statistics"     : statistics,
        "warnings"       : warnings,
    }


# First SciX search result for a query, or None when nothing matches
def ads_search_record(query, token, timeout):

    response = ads_api.request_api(
        "GET",
        "/search/query",
        token,
        # The same fields as search capture, so both describe one source alike
        query   = [("q", query), ("fl", ads_api.DEFAULT_FIELDS), ("rows", 1)],
        timeout = timeout,
    )
    payload = ads_api.decode_json_response(response, "full-text metadata")
    docs    = payload.get("response", {}).get("docs", []) if isinstance(payload, dict) else []

    return docs[0] if docs and isinstance(docs[0], dict) else None


# Whitespace-collapsed text of the first child element called name, or None when it is missing or empty
def child_text(entry, name):

    node = entry.find(name)
    if node is None or not node.text: return None

    return " ".join(node.text.split())


# SciX-shaped metadata record of an arXiv ID, as arxiv_id_from_value gives it, from the arXiv API
# Returns None when arXiv returns no entry or another article, and raises FullTextError when it returns another version of an explicitly versioned ID. The record's identifier is the requested ID: for an ID without a version arXiv answers with its latest version, which the same ID names, so discover lists one set of candidates for it.
def arxiv_metadata_record(arxiv_id, *, timeout, max_bytes):

    base_id    = ARXIV_VERSION_RE.sub("", arxiv_id)
    downloaded = fetch_external("https://export.arxiv.org/api/query?" + urlencode({"id_list": arxiv_id}), timeout=timeout, max_bytes=min(max_bytes, METADATA_MAX_BYTES))
    try:
        root = ElementTree.fromstring(downloaded.body)
    except ElementTree.ParseError as exc:
        raise FullTextError(f"Unable to parse arXiv metadata: {exc}") from exc
    atom  = "{http://www.w3.org/2005/Atom}"
    arxiv = "{http://arxiv.org/schemas/atom}"
    entry = root.find(f"{atom}entry")
    if entry is None: return None
    entry_id    = child_text(entry, f"{atom}id") or ""
    returned_id = arxiv_id_from_value(entry_id)
    if not returned_id or ARXIV_VERSION_RE.sub("", returned_id) != base_id: return None
    if ARXIV_VERSION_RE.search(arxiv_id) and returned_id.casefold() != arxiv_id.casefold(): raise FullTextError("arXiv metadata does not match the explicitly requested version.")
    title     = child_text(entry, f"{atom}title")
    abstract  = child_text(entry, f"{atom}summary")
    published = child_text(entry, f"{atom}published")
    authors   = [" ".join((node.findtext(f"{atom}name") or "").split()) for node in entry.findall(f"{atom}author")]
    authors   = [author for author in authors if author]
    doi       = child_text(entry, f"{arxiv}doi")

    return {
        "title"      : [title] if title else [],
        "author"     : authors,
        "abstract"   : abstract,
        "doi"        : [doi] if doi else [],
        "identifier" : [f"arXiv:{arxiv_id}"],
        "property"   : ["ARTICLE", "EPRINT_OPENACCESS", "OPENACCESS"],
        "doctype"    : "eprint",
        "year"       : published[:4] if published and len(published) >= 4 else None,
        "pub"        : "arXiv e-prints",
    }


# Full-text link records that the SciX resolver lists for a bibcode
def ads_resolver_records(bibcode, token, timeout):

    response = ads_api.request_api("GET", f"/resolver/{quote(bibcode, safe='')}/esource", token, timeout=timeout)
    payload  = ads_api.decode_json_response(response, "full-text resolver")
    if not isinstance(payload, dict): return []
    records = payload.get("links", {}).get("records", [])

    return [record for record in records if isinstance(record, dict)]


# Candidate from a SciX resolver link record, or None for a link that is not full text, an arXiv link or arXiv DOI, or an invalid URL
#   properties : properties of the SciX record; PUB_OPENACCESS marks its publisher links open
# arXiv links are left out because discover turns the arXiv IDs they name into arXiv candidates, and an arXiv abstract page is not full text.
def resolver_candidate(record, properties):

    url       = str(record.get("url") or "").strip()
    link_type = str(record.get("link_type") or "").upper()
    if not url or "|" not in link_type: return None
    subtype = link_type.rsplit("|", 1)[-1]
    if subtype not in RESOLVER_LINK_TYPES: return None
    source, version, output_format, priority = RESOLVER_LINK_TYPES[subtype]
    address = unquote(url).lower()
    if "arxiv.org/abs/" in address or f"doi.org/{ARXIV_DOI_PREFIX}" in address or ("arxiv.org/" in address and arxiv_id_from_value(url)): return None
    access = "open" if subtype.startswith(("ADS_", "EPRINT_", "AUTHOR_")) or "PUB_OPENACCESS" in properties else "unknown"
    if source == "publisher" and access != "open": priority += RESTRICTED_PUBLISHER_DELAY
    try:
        normalized_url = normalize_candidate_url(url)
    except FullTextError:
        return None

    return Candidate(source=source, version=version, format=output_format, url=normalized_url, priority=priority, link_type=link_type, access=access)


# Candidates from the open-access locations that Unpaywall lists for a DOI, the best location first
def unpaywall_candidates(doi, email, *, timeout, max_bytes):

    endpoint   = f"{UNPAYWALL_URL}/{quote(doi, safe='')}?{urlencode({'email': email})}"
    downloaded = fetch_external(endpoint, timeout=timeout, max_bytes=min(max_bytes, METADATA_MAX_BYTES))
    try:
        payload = json.loads(downloaded.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FullTextError("Unpaywall returned invalid JSON.") from exc
    if not isinstance(payload, dict): return []
    locations = []
    best      = payload.get("best_oa_location")
    if isinstance(best, dict): locations.append(best)
    for location in payload.get("oa_locations", []):
        if isinstance(location, dict) and location not in locations: locations.append(location)
    candidates = []
    for index, location in enumerate(locations):
        version       = UNPAYWALL_VERSIONS.get(str(location.get("version")), "unknown")
        source        = "publisher" if location.get("host_type") == "publisher" else "author"
        license_value = str(location.get("license") or "").strip() or None
        for output_format, key, offset in (("html", "url_for_landing_page", 0), ("pdf", "url_for_pdf", UNPAYWALL_PDF_DELAY)):
            url = str(location.get(key) or "").strip()
            if not url: continue
            try:
                normalized_url = normalize_candidate_url(url)
            except FullTextError:
                continue
            candidates.append(Candidate(source=source, version=version, format=output_format, url=normalized_url, priority=UNPAYWALL_PRIORITIES[version] + offset + min(index, UNPAYWALL_ORDER_DELAY), link_type="UNPAYWALL", license=license_value, access="open"))

    return candidates


# Rank of a version kind; a lower rank is the more authoritative text, and unknown kinds rank last
def version_authority(kind):

    return VERSION_AUTHORITY.get(str(kind), len(VERSION_AUTHORITY))


# Metadata of an identifier and, unless find_candidates is false, its full-text candidates
#   source        : candidate source to keep, or auto for all
#   use_unpaywall : also look up the DOI's open-access locations in Unpaywall, with UNPAYWALL_EMAIL
#   output_format : candidate format to keep, or auto for both
#   return        : the record fields of a manifest, the candidates in try order, and warnings about lookups that failed
def discover(identifier, *, source, use_unpaywall, timeout, max_bytes, environ, output_format="auto", find_candidates=True):

    # 1. Metadata from SciX, which a bibcode requires, else from arXiv
    identifier_type, normalized_identifier = classify_identifier(identifier)
    versioned = identifier_type == "arxiv" and ARXIV_VERSION_RE.search(normalized_identifier) is not None  # the request pins an arXiv version
    token     = ads_api.token_if_available(environ)
    record    = None
    warnings  = []
    if identifier_type == "bibcode":
        if not token: raise FullTextError(f"Set {ads_api.TOKEN_ENV} to resolve a bibcode. Create a token at {ads_api.TOKEN_URL}")
        record = ads_search_record(f"bibcode:{normalized_identifier}", token, timeout)
        if record is None: raise FullTextError(f"SciX did not return bibcode {normalized_identifier}.")
    elif token:
        query_name = "arxiv" if identifier_type == "arxiv" else "doi"
        try:
            record = ads_search_record(f'{query_name}:"{normalized_identifier}"', token, timeout)
        except ads_api.CliError as exc:
            warnings.append(f"ads_metadata_lookup_failed: {exc}")
    if record is None and identifier_type == "arxiv":
        try:
            record = arxiv_metadata_record(normalized_identifier, timeout=timeout, max_bytes=max_bytes)
            if record: warnings.append("metadata_source: arxiv")
        except FullTextError as exc:
            warnings.append(f"arxiv_metadata_lookup_failed: {exc}")
    elif versioned:
        # A pinned arXiv version takes its metadata from arXiv, since the SciX abstract may belong to another version
        publication_metadata = record
        record               = {**record, "abstract": None}
        try:
            exact_metadata = arxiv_metadata_record(normalized_identifier, timeout=timeout, max_bytes=max_bytes)
            if exact_metadata:
                record = {
                    **publication_metadata,
                    **exact_metadata,
                    "doi" : ads_api.unique_nonempty([*list_value(publication_metadata.get("doi")), *list_value(exact_metadata.get("doi"))]),
                    # The requested preprint version has no journal locators
                    **{field: None for field in ("volume", "issue", "page", "eid", "pubdate")},
                }
            else:
                warnings.append("metadata_abstract_unverified_for_requested_version")
        except FullTextError as exc:
            warnings.append(f"arxiv_version_metadata_failed: {exc}")

    # 2. Record fields, with the requested DOI or arXiv ID first
    record     = record or {}
    title      = first_value(record.get("title"))
    abstract   = record.get("abstract")
    bibcode    = str(record["bibcode"]) if record.get("bibcode") else None
    properties = set(list_value(record.get("property")))
    doi_values = [value for value in list_value(record.get("doi")) if doi_from_value(value)]
    arxiv_ids  = arxiv_ids_in(list_value(record.get("identifier")))
    if identifier_type == "doi": doi_values.insert(0, normalized_identifier)
    if identifier_type == "arxiv": arxiv_ids.insert(0, normalized_identifier)
    doi_values = ads_api.unique_nonempty(doi_values)
    arxiv_ids  = ads_api.unique_nonempty(arxiv_ids)

    # 3. Candidates from arXiv, the SciX resolver, and Unpaywall; arXiv links of the resolver add arXiv IDs
    candidates = []
    if find_candidates:
        resolver_records = []
        if bibcode and token:
            try:
                resolver_records = ads_resolver_records(bibcode, token, timeout)
            except ads_api.CliError as exc:
                warnings.append(f"ads_resolver_failed: {exc}")
        arxiv_ids = arxiv_ids_in([*arxiv_ids, *(str(resolver_record.get("url") or "") for resolver_record in resolver_records)])
        for arxiv_id in arxiv_ids:
            for arxiv_format, priority in ARXIV_PRIORITIES.items(): candidates.append(Candidate(source="arxiv", version="preprint", format=arxiv_format, url=f"https://arxiv.org/{arxiv_format}/{quote(arxiv_id, safe='/.')}", priority=priority, link_type=f"DIRECT|ARXIV_{arxiv_format.upper()}", access="open"))
        for resolver_record in resolver_records:
            candidate = resolver_candidate(resolver_record, properties)
            if candidate: candidates.append(candidate)
        if use_unpaywall and doi_values:
            email = environ.get("UNPAYWALL_EMAIL", "").strip()
            if not email:
                warnings.append("unpaywall_skipped: set UNPAYWALL_EMAIL")
            else:
                try:
                    candidates.extend(unpaywall_candidates(doi_values[0], email, timeout=timeout, max_bytes=max_bytes))
                except FullTextError as exc:
                    warnings.append(f"unpaywall_failed: {exc}")

    # 4. Keep the requested source, version, and format, in try order: by version authority, then priority, the first candidate of each URL
    if source != "auto": candidates = [candidate for candidate in candidates if candidate.source == source]
    if versioned: candidates = [candidate for candidate in candidates if arxiv_id_from_value(candidate.url) == normalized_identifier]
    if output_format != "auto": candidates = [candidate for candidate in candidates if candidate.format == output_format]
    ranked = {}  # URL without a trailing slash -> its first candidate in try order
    for candidate in sorted(candidates, key=lambda item: (version_authority(item.version), item.priority)): ranked.setdefault(candidate.url.rstrip("/"), candidate)

    return {
        "input"                 : identifier,
        "input_type"            : identifier_type,
        "normalized_identifier" : normalized_identifier,
        "bibcode"               : bibcode,
        "title"                 : title,
        "author"                : list_value(record.get("author")),
        "abstract"              : abstract,
        "doi"                   : doi_values,
        "arxiv_ids"             : arxiv_ids,
        "property"              : sorted(properties),
        "doctype"               : record.get("doctype"),
        "year"                  : record.get("year"),
        "pub"                   : record.get("pub"),
        "citation_count"        : record.get("citation_count"),
        "read_count"            : record.get("read_count"),
        "uat"                   : list_value(record.get("uat")),
        "has"                   : list_value(record.get("has")),
        **{field: record.get(field) for field in ("volume", "issue", "page", "eid", "pubdate")},
        "requested_format" : output_format,
        "candidates"       : list(ranked.values()),
        "warnings"         : warnings,
    }


# Cached manifest of a request, or None when it is missing or fails the checks below, so the request is retrieved
#   prepare_again : when the prepared full text has changed or was prepared under another extraction mode, prepare it again from the verified artifact and write the updated manifest back
# The artifact and the prepared text must match their recorded hashes. Full text is reused while its text_mode is the current mode of its format, since the mode changes with every change of the extraction and validation rules.
def cached_manifest(manifest_path, environ, *, prepare_again):

    # 1. The manifest and its artifact
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    selected = payload.get("selected") if isinstance(payload, dict) else None
    if not isinstance(selected, dict): return None
    status        = payload.get("status")
    artifact      = Path(str(selected.get("artifact_path") or ""))
    artifact_hash = str(selected.get("sha256") or "").lower()
    if not artifact.is_file() or sha256_file(artifact) != artifact_hash: return None

    # 2. Reuse the selection when its prepared text is intact and, for full text, prepared under the current mode of its format
    text_path    = selected.get("text_path")
    text_file    = Path(str(text_path or ""))
    intact       = bool(text_path) and text_file.is_file() and sha256_file(text_file) == str(selected.get("text_sha256") or "").lower()
    statistics   = selected.get("statistics")
    text_mode    = statistics.get("text_mode") if isinstance(statistics, dict) else None
    current_mode = {"html": HTML_TEXT_MODE, "pdf": PDF_TEXT_MODE}.get(selected.get("actual_format"))
    if status == "needs_visual_reading" and (not text_path or intact): return payload
    if status == "fulltext" and intact and text_mode == current_mode: return payload

    # 3. Prepare full text again from the artifact, keeping its retrieval time
    candidate_fields = selected.get("candidate")
    if not prepare_again or status != "fulltext" or selected.get("actual_format") not in {"html", "pdf"} or not isinstance(candidate_fields, dict): return None
    try:
        prepared = prepare_artifact(artifact.read_bytes(), Candidate(**candidate_fields), manifest_path.parent, payload.get("title"), final_url=selected.get("final_url"), content_type=selected.get("content_type"), environ=environ, retrieved_at=selected.get("retrieved_at"))
    except FullTextError:
        return None
    manifest = {
        **payload,
        "status"   : prepared["status"],
        "selected" : prepared,
        "warnings" : ads_api.unique_nonempty([*list_value(payload.get("warnings")), *prepared["warnings"], "text_prepared_again_from_cached_artifact"]),
    }
    write_json_file(manifest_path, manifest)

    return manifest


# Rank of a manifest's selection as (version authority, status rank); lower is better, and a manifest without a selection ranks last
def manifest_selection_rank(manifest):

    selected = manifest.get("selected")
    if not isinstance(selected, dict): return (99, 99)
    candidate    = selected.get("candidate")
    version_rank = version_authority(candidate.get("version") if isinstance(candidate, dict) else None)
    status_rank  = {"fulltext": 0, "needs_visual_reading": 1, "abstract_only": 2}.get(str(manifest.get("status")), 3)

    return (version_rank, status_rank)


# Manifest of one request: tool versions, cache location, the discovered record fields, the candidates and attempts, and the selection
#   selected : the selection from prepare_artifact, or None, which gives the status abstract_only
def new_manifest(record_dir, manifest_path, discovered, candidates, attempts, selected, warnings):

    return {
        "tool_version"  : VERSION,
        "status"        : selected["status"] if selected else "abstract_only",
        "cache_dir"     : str(record_dir),
        "manifest_path" : str(manifest_path),
        "created_at"    : utc_now(),
        **discovered,
        "candidates" : [asdict(candidate) for candidate in candidates],
        "attempts"   : attempts,
        "selected"   : selected,
        "warnings"   : ads_api.unique_nonempty(warnings),
    }


# Fetch one identifier: reuse its cached manifest when it still validates, else try the candidates in order and store a new manifest
#   cache_root : resolved cache root, which holds a directory per identifier
# The first full-text copy is selected unless a copy for visual reading tried before it has higher version authority; without full text the first copy for visual reading is kept. A refresh whose selection ranks below the cached one returns the cached manifest with the attempt under refresh and leaves the stored manifest as it was.
def fetch_one(identifier, *, source, cache_root, refresh, use_unpaywall, timeout, max_bytes, environ, output_format="auto"):

    # 1. Reuse the cached manifest, preparing its text again from the artifact when needed, unless refresh
    record_dir      = cache_root / cache_key(identifier)
    format_variant  = "" if output_format == "auto" else f"-{output_format}"
    request_variant = f"{source}{format_variant}-{'unpaywall' if use_unpaywall else 'resolver'}"
    manifest_path   = record_dir / f"manifest-{request_variant}.json"
    cached          = cached_manifest(manifest_path, environ, prepare_again=not refresh)
    if cached is not None: cached["input"] = identifier  # every spelling of the identifier shares the manifest, and the result names the spelling of this request
    if cached is not None and not refresh: return cached

    # 2. Try the candidates in order: download, keep a pinned arXiv version through redirects, and prepare
    discovered      = discover(identifier, source=source, use_unpaywall=use_unpaywall, timeout=timeout, max_bytes=max_bytes, environ=environ, output_format=output_format)
    candidates      = discovered.pop("candidates")
    required_format = None if output_format == "auto" else output_format
    attempts        = []
    selected        = None
    visual_fallback = None  # first copy that needs visual reading
    for candidate in candidates:
        try:
            downloaded = fetch_external(candidate.url, timeout=timeout, max_bytes=max_bytes)
            pinned     = arxiv_id_from_value(candidate.url)
            if pinned and ARXIV_VERSION_RE.search(pinned) and arxiv_id_from_value(downloaded.final_url) != pinned: raise FullTextError("Downloaded arXiv URL does not preserve the requested version.")
            result = prepare_artifact(downloaded.body, candidate, record_dir, discovered.get("title"), final_url=downloaded.final_url, content_type=downloaded.content_type, environ=environ, required_format=required_format)
        except FullTextError as exc:
            attempts.append({"candidate": asdict(candidate), "status": "failed", "error": str(exc)})
            continue
        attempts.append({"candidate": asdict(candidate), "status": result["status"], "final_url": result["final_url"]})
        if result["status"] == "fulltext":
            keep_visual = visual_fallback is not None and version_authority(visual_fallback["candidate"]["version"]) < version_authority(candidate.version)
            selected    = visual_fallback if keep_visual else result
            break
        if visual_fallback is None: visual_fallback = result
    selected = selected or visual_fallback

    # 3. Store the manifest, unless a refresh found a selection that ranks below the cached one
    warnings = discovered.pop("warnings")
    if selected:
        if selected["candidate"]["version"] == "preprint": warnings.append("selected_fulltext_is_preprint")
        warnings.extend(selected["warnings"])
    if not candidates:
        warnings.append("no_fulltext_candidates")
    elif selected is None:
        warnings.append("all_fulltext_candidates_failed")
    manifest = new_manifest(record_dir, manifest_path, discovered, candidates, attempts, selected, warnings)
    if refresh and cached is not None and manifest_selection_rank(cached) < manifest_selection_rank(manifest):
        attempt = {
            "attempted_at"          : manifest["created_at"],
            "status"                : manifest["status"],
            "attempts"              : manifest["attempts"],
            "warnings"              : manifest["warnings"],
            "kept_cached_authority" : True,
        }
        return {**cached, "refresh": attempt}
    write_json_file(manifest_path, manifest)

    return manifest


# Prepare a user-supplied PDF or HTML copy of an article and store its manifest
#   source_url : HTTPS address the file came from, recorded as its provenance, or None
#   cache_root : resolved cache root, which holds a directory per identifier
# The file passes the same format, extraction, and title-identity checks as a downloaded candidate, and the version the user states becomes its version authority.
def import_local(file_path, identifier, *, version, source_url, cache_root, timeout, max_bytes, environ):

    # 1. Read the file and check the address it came from
    path = file_path.expanduser().resolve()
    if not path.is_file(): raise FullTextError(f"Local article file does not exist: {path}")
    if path.stat().st_size > max_bytes: raise FullTextError(f"Local article file exceeds {max_bytes // (1024 * 1024)} MiB: {path}")
    body = path.read_bytes()
    url  = None
    if source_url:
        parsed = urlsplit(source_url.strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname: raise FullTextError("--source-url must be an HTTPS address.")
        if parsed.username or parsed.password: raise FullTextError("--source-url must not contain credentials.")
        url              = urlunsplit(parsed)
        identifier_arxiv = arxiv_id_from_value(identifier) or ""
        source_arxiv     = arxiv_id_from_value(url) or ""
        if ARXIV_VERSION_RE.search(identifier_arxiv) and ARXIV_VERSION_RE.search(source_arxiv) and identifier_arxiv.casefold() != source_arxiv.casefold(): raise FullTextError(f"--identifier names arXiv {identifier_arxiv} and --source-url names arXiv {source_arxiv}. Give the version the file holds.")

    # 2. Prepare it under the record's metadata and store the manifest
    discovered = discover(identifier, source="auto", use_unpaywall=False, timeout=timeout, max_bytes=max_bytes, environ=environ, find_candidates=False)
    discovered.pop("candidates")
    content_type    = LOCAL_CONTENT_TYPES.get(path.suffix.casefold())
    selected_format = artifact_format(body, content_type)
    candidate       = Candidate(source="user", version=version, format=selected_format, url=url or "", priority=0, link_type="user-supplied", access="user")
    record_dir      = cache_root / cache_key(identifier)
    selected        = prepare_artifact(body, candidate, record_dir, discovered.get("title"), final_url=url, content_type=content_type, environ=environ)
    warnings        = [*discovered.pop("warnings"), "user_supplied_artifact"]
    if version == "preprint": warnings.append("selected_fulltext_is_preprint")
    warnings.extend(selected["warnings"])
    manifest_path = record_dir / f"manifest-import-{selected['sha256'][:16]}.json"
    attempts      = [{"candidate": asdict(candidate), "status": selected["status"], "final_url": url}]
    manifest      = new_manifest(record_dir, manifest_path, discovered, [candidate], attempts, selected, warnings)
    write_json_file(manifest_path, manifest)

    return manifest


# Render pages of a PDF to PNG images with pdftoppm, reusing the images of an earlier render at the same resolution unless refresh
#   pages      : one-based page or inclusive range such as 1-10, at most twenty pages
#   output_dir : directory for the images, or None for <PDF stem>-pages beside the PDF
#   return     : status cached or rendered, the PDF path, page range, resolution, and image paths
def render_pdf(pdf, *, pages, output_dir, dpi, refresh, timeout, environ):

    # 1. Check the PDF, the page range, and the renderer; the PDF signature may follow whitespace, as artifact_format accepts it
    pdf = pdf.expanduser().resolve()
    if not pdf.is_file(): raise FullTextError(f"PDF does not exist: {pdf}", exit_code=2)
    with pdf.open("rb") as handle:
        lead = handle.read(1024)
    if not signature_bytes(lead).startswith(b"%PDF-"): raise FullTextError(f"File is not a PDF: {pdf}", exit_code=2)
    page_range = parse_page_range(pages)
    if page_range is None: raise FullTextError("--pages must be a positive page number or ascending range such as 1-10.", exit_code=2)
    first, last = page_range
    if last - first + 1 > 20: raise FullTextError("Render at most twenty pages per call.", exit_code=2)
    pdftoppm = find_executable(environ, "NASA_ADS_PDFTOPPM", "pdftoppm")
    if not pdftoppm: raise FullTextError("No PDF renderer is installed. Use the host's native PDF vision tool or install Poppler/pdftoppm.", exit_code=2)
    destination = output_dir.expanduser().resolve() if output_dir else pdf.parent / f"{pdf.stem}-pages"
    destination.mkdir(parents=True, exist_ok=True)
    page_count, _counter = pdf_page_count(pdf, environ)
    if page_count is not None and last > page_count: raise FullTextError("Requested page range exceeds the PDF page count.", exit_code=2)

    # 2. Reuse a complete set of images rendered from this PDF at this resolution, else render
    prefix   = destination / f"{sha256_file(pdf)[:16]}-{dpi}dpi-page-{first:04d}-{last:04d}"
    existing = sorted(destination.glob(f"{prefix.name}-*.png"))
    if not refresh and len(existing) == last - first + 1 and all(path.stat().st_size > 0 for path in existing):
        return {"status": "cached", "pdf_path": str(pdf), "page_range": [first, last], "dpi": dpi, "images": [str(path) for path in existing]}
    try:
        completed = subprocess.run([pdftoppm, "-f", str(first), "-l", str(last), "-r", str(dpi), "-png", str(pdf), str(prefix)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FullTextError(f"PDF rendering failed: {exc}") from exc
    images = sorted(destination.glob(f"{prefix.name}-*.png"))
    if completed.returncode != 0 or len(images) != last - first + 1:
        detail = " ".join((completed.stderr or completed.stdout).split())[:500]
        raise FullTextError(f"PDF rendering failed. {detail}".strip())

    return {"status": "rendered", "pdf_path": str(pdf), "page_range": [first, last], "dpi": dpi, "renderer": pdftoppm, "images": [str(path) for path in images]}


# Printed summary of a fetch or import result, without empty fields
# The complete manifest stays in the file at manifest_path. A result with full text carries the article outline, so reading can start from it, and an abstract-only result its abstract and attempts.
def result_summary(result):

    selected   = result.get("selected") or {}
    candidate  = selected.get("candidate") or {}
    statistics = selected.get("statistics") or {}
    summary    = {
        "input"         : result.get("input"),
        "status"        : result.get("status"),
        "error"         : result.get("error"),
        "bibcode"       : result.get("bibcode"),
        "title"         : result.get("title"),
        "version"       : candidate.get("version"),
        "source"        : candidate.get("source"),
        "format"        : selected.get("actual_format"),
        "manifest_path" : result.get("manifest_path"),
        "artifact_path" : selected.get("artifact_path"),
        "text_path"     : selected.get("text_path"),
        "words"         : statistics.get("words"),
        "pages"         : statistics.get("pages"),
        "warnings"      : result.get("warnings"),  # the manifest's list already holds those of the selected candidate
        "literature"    : result.get("literature"),
    }
    if result.get("status") == "abstract_only":
        summary["abstract"] = result.get("abstract")
        summary["attempts"] = result.get("attempts")
    text_path = Path(str(selected.get("text_path") or ""))
    if result.get("status") == "fulltext" and text_path.is_file():
        text                = text_path.read_text(encoding="utf-8", errors="replace")
        summary["lines"]    = text.count("\n") + 1
        summary["sections"] = section_rows(text, article_outline(text, result))

    return {key: value for key, value in summary.items() if value not in (None, "", [])}


# Prepared article text from its own path, or from the text path a fetch manifest names
#   return : (text path, text, the manifest or None); the manifest's HTML headings then inform the outline
def prepared_text(source):

    path      = Path(source).expanduser().resolve()
    manifest  = None
    text_path = path
    if path.suffix.casefold() == ".json" and path.is_file():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FullTextError(f"Unable to read manifest {path}: {exc}", exit_code=2) from exc
        selected  = manifest.get("selected") if isinstance(manifest, dict) else None
        text_path = Path(str((selected or {}).get("text_path") or ""))
    if not text_path.is_file(): raise FullTextError(f"Prepared article text does not exist: {text_path}", exit_code=2)

    return text_path, text_path.read_text(encoding="utf-8", errors="replace"), manifest


# Explicit arXiv versions, such as 2304.14665v2, that the selected article names, casefolded: in its final or candidate URL,
# and for a preprint in the identifier it was fetched or imported as, since a fetch of a versioned arXiv ID selects that version
def arxiv_version_labels(manifest):

    selected = manifest.get("selected")
    if not isinstance(selected, dict): return []
    candidate = selected.get("candidate") if isinstance(selected.get("candidate"), dict) else {}
    labels    = []
    for value in (selected.get("final_url"), candidate.get("url"), manifest.get("input") if candidate.get("version") == "preprint" else None):
        arxiv_id = arxiv_id_from_value(str(value or ""))
        if arxiv_id and ARXIV_VERSION_RE.search(arxiv_id): labels.append(arxiv_id.casefold())

    return ads_api.unique_nonempty(labels)


# Capture parameters that describe the article version a fetch or import prepared
def prepared_article(manifest):

    record   = {"article_status": manifest.get("status"), "manifest_path": manifest.get("manifest_path")}
    selected = manifest.get("selected")
    if isinstance(selected, dict):
        candidate = selected.get("candidate")
        record.update(
            version_kind    = str((candidate.get("version") if isinstance(candidate, dict) else None) or "unknown"),
            artifact_sha256 = selected.get("sha256"),
            content_sha256  = selected.get("content_sha256"),
            arxiv_versions  = arxiv_version_labels(manifest),
        )

    return record


# --max-mib value: a positive number of MiB, at most 500, returned in bytes
def bounded_megabytes(value):

    number = ads_api.positive_int(value)
    if number > 500: raise argparse.ArgumentTypeError("must be at most 500 MiB")

    return number * 1024 * 1024


# --dpi value: an integer from 72 to 300
def bounded_dpi(value):

    number = int(value)
    if not 72 <= number <= 300: raise argparse.ArgumentTypeError("must be between 72 and 300")

    return number


# Command-line parser of the fetch, import, render, and outline commands
def build_parser():

    parser = argparse.ArgumentParser(description="Discover, fetch, cache, and prepare lawful article full text. Scientific reading and visual interpretation remain in the nasa-ads skill instructions.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch = subparsers.add_parser("fetch", help="fetch one or more article records")
    fetch.add_argument("identifiers", nargs="+", help="bibcode, DOI, arXiv ID, or arXiv URL")
    fetch.add_argument("--source", choices=("auto", "publisher", "author", "arxiv", "ads"), default="auto", help="limit candidate sources (default: auto)")
    fetch.add_argument("--format", dest="output_format", choices=("auto", "html", "pdf"), default="auto", help="limit candidate formats (default: auto, preferring readable HTML)")
    fetch.add_argument("--cache-dir", help="cache root; overrides the default")
    fetch.add_argument("--library-dir", help="personal library used for metadata capture")
    fetch.add_argument("--no-store", action="store_true", help="prepare article files without capturing metadata in the personal library")
    fetch.add_argument("--refresh", action="store_true", help="ignore a valid cached manifest")
    fetch.add_argument("--use-unpaywall", action="store_true", help="use UNPAYWALL_EMAIL to discover additional DOI locations")
    fetch.add_argument("--timeout", type=ads_api.bounded_timeout, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds (default: 45)")
    fetch.add_argument("--max-mib", type=bounded_megabytes, default=DEFAULT_MAX_BYTES, metavar="MIB", help="maximum downloaded size per candidate (default: 100 MiB)")

    local = subparsers.add_parser("import", help="prepare a user-supplied PDF or HTML copy of an article for reading")
    local.add_argument("file", help="local PDF or HTML file holding the article")
    local.add_argument("--identifier", required=True, help="bibcode, DOI, or arXiv ID of the article in the file")
    local.add_argument("--version", required=True, choices=("published", "accepted", "preprint", "scan"), help="article version the file holds")
    local.add_argument("--source-url", help="HTTPS address the file came from, recorded as provenance")
    local.add_argument("--cache-dir", help="cache root; overrides the default")
    local.add_argument("--library-dir", help="personal library used for metadata capture")
    local.add_argument("--no-store", action="store_true", help="prepare the file without capturing metadata in the personal library")
    local.add_argument("--timeout", type=ads_api.bounded_timeout, default=DEFAULT_TIMEOUT, help="metadata request timeout in seconds (default: 45)")
    local.add_argument("--max-mib", type=bounded_megabytes, default=DEFAULT_MAX_BYTES, metavar="MIB", help="maximum file size (default: 100 MiB)")

    render = subparsers.add_parser("render", help="render at most twenty PDF pages for visual reading")
    render.add_argument("pdf", help="local PDF path")
    render.add_argument("--pages", required=True, help="one-based page or inclusive range, for example 1-10")
    render.add_argument("--output-dir", help="directory for PNG pages")
    render.add_argument("--dpi", type=bounded_dpi, default=150)
    render.add_argument("--refresh", action="store_true", help="rerender existing page images")
    render.add_argument("--timeout", type=ads_api.bounded_timeout, default=300.0, help="render timeout in seconds (default: 300)")

    outline = subparsers.add_parser("outline", help="extract a reviewable section outline from prepared article text")
    outline.add_argument("text", help="prepared article text path, or a fetch manifest to also use its HTML headings")
    outline.add_argument("--limit", type=ads_api.positive_int, default=OUTLINE_LIMIT, help="maximum headings to return (default: 200)")

    return parser


# Run the parsed command and print its JSON result; returns the exit code, 1 when a fetch, an import, or a library capture failed
def execute(args, *, environ, stdout):

    exit_code = 0
    if args.command in {"fetch", "import"}:
        cache_root  = ads_api.user_dir(args.cache_dir, environ, "NASA_ADS_CACHE_DIR", "XDG_CACHE_HOME", ".cache", "fulltext")
        results     = []
        identifiers = args.identifiers if args.command == "fetch" else [args.identifier]
        for identifier in identifiers:
            try:
                if args.command == "fetch":
                    result     = fetch_one(identifier, source=args.source, cache_root=cache_root, refresh=args.refresh, use_unpaywall=args.use_unpaywall, timeout=args.timeout, max_bytes=args.max_mib, environ=environ, output_format=args.output_format)
                    parameters = {"command": "fulltext", "source": args.source, "format": args.output_format}
                else:
                    result     = import_local(Path(args.file), identifier, version=args.version, source_url=args.source_url, cache_root=cache_root, timeout=args.timeout, max_bytes=args.max_mib, environ=environ)
                    parameters = {"command": "import", "version": args.version, "format": result["selected"]["actual_format"]}
                parameters.update(prepared_article(result))
                if not args.no_store:
                    import library_catalog  # imported here because it imports this module
                    result["literature"] = library_catalog.capture_in_library(args.library_dir, environ, {"response": {"numFound": 1, "docs": [result]}}, query=identifier, parameters=parameters, refresh_metadata=False)
                    if result["literature"]["status"] == "failed": exit_code = 1
            except (FullTextError, ads_api.CliError, OSError) as exc:
                exit_code = 1
                result    = {"input": identifier, "status": "error", "error": str(exc)}
            results.append(result_summary(result))
        output = {"results": results}
    elif args.command == "render":
        output = render_pdf(Path(args.pdf), pages=args.pages, output_dir=Path(args.output_dir) if args.output_dir else None, dpi=args.dpi, refresh=args.refresh, timeout=args.timeout, environ=environ)
    else:  # outline, the parser's only other command
        text_path, article_text, manifest = prepared_text(args.text)
        sections = article_outline(article_text, manifest, limit=args.limit)
        output   = {"status": "outlined", "text_path": str(text_path), "words": count_words(article_text), "lines": article_text.count("\n") + 1, "sections": section_rows(article_text, sections)}
    stdout.write(ads_api.output_json(output))

    return exit_code


# Parse argv and run the command; errors print as "error: <message>" on stderr and return their exit code
def run(argv=None, *, environ=None, stdout=None, stderr=None):

    args = build_parser().parse_args(argv)
    try:
        return execute(args, environ=os.environ if environ is None else environ, stdout=stdout or sys.stdout)
    except (FullTextError, OSError) as exc:
        (stderr or sys.stderr).write(f"error: {exc}\n")
        return exc.exit_code if isinstance(exc, FullTextError) else 1


if __name__ == "__main__":

    ads_api.configure_stdio()
    raise SystemExit(run())

# fmt: on
