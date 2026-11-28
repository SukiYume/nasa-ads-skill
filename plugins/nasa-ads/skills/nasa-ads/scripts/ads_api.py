#!/usr/bin/env python3
# fmt: off

# SciX API command line: builds the requests of the stable, read-only SciX API workflows, sends them with the user's token, and prints the responses.
#   search    : records of a native query, with optional highlights, facet counts, and field statistics
#   bigquery  : records of many bibcodes through the big-query endpoint
#   export    : citations in a SciX export format, a CSL journal style, or a custom format
#   metrics   : aggregate citation, usage, and index metrics of a set of bibcodes
#   suggest   : papers that the citation helper finds missing from a bibliography
#   resolve   : full-text, data, and related links of a bibcode
#   reference : free-text reference strings resolved to bibcodes
#   objects   : astronomical object names resolved through SIMBAD and NED
#   journals  : journals and bibstems in the SciX journal database
#   network   : paper network (shared references) or author network (shared authors) of a set of bibcodes
#   wordcloud : weighted terms across the records of a query
# Search and bigquery store the returned records in the personal literature library unless --no-store is given or --rows is 0.
# ADS_API_TOKEN travels only in the Authorization header: redirects are refused and error details redact the token.
# Output: JSON on stdout (export prints the citation text); errors on stderr with exit code 1, or 2 for usage and token errors.
# Run: python ads_api.py [--library-dir DIR] [--no-store] <command> ...; fulltext.py, literature_db.py, library_catalog.py, and adslib.py import its request, argument, and output helpers.

import argparse, json, os, re, sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property, partial
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION               = "3.4.0"
API_BASE_URL          = "https://api.scixplorer.org/v1"
TOKEN_URL             = "https://scixplorer.org/user/settings/token"
TOKEN_ENV             = "ADS_API_TOKEN"
USER_AGENT            = f"nasa-ads-skill/{VERSION} (+https://github.com/SukiYume/nasa-ads-skill)"  # sent with SciX requests and, by fulltext.py, with article downloads
DEFAULT_FIELDS        = "bibcode,title,author,abstract,year,pub,doi,identifier,citation_count,read_count,property,doctype,esources,volume,issue,page,eid,pubdate,uat,has"
DEFAULT_METRIC_TYPES  = ("basic", "citations", "indicators")
METRIC_TYPES          = ("basic", "citations", "indicators", "histograms", "timeseries")
HISTOGRAM_TYPES       = ("publications", "reads", "downloads", "citations")
EXPORT_FORMATS        = ("bibtex", "bibtexabs", "ads", "endnote", "procite", "ris", "refworks", "medlars", "aastex", "icarus", "mnras", "soph", "dcxml", "refxml", "refabsxml", "votable", "rss", "ieee", "csl", "custom")
CSL_STYLES            = ("aastex", "icarus", "mnras", "soph", "aspc", "apsj", "aasj", "ieee")
CSL_FORMATS           = {"unicode": 1, "html": 2, "latex": 3}                       # SciX code of each --csl-format
JOURNAL_FORMATS       = {"macros": 1, "abbreviations": 2, "full": 3}                # SciX code of each --journal-format
JOURNAL_FORMAT_STYLES = ("aastex", "aspc", "aasj")                                  # csl styles that take --journal-format
WRITING_ROLES         = ("review", "intro", "methods", "discussion", "comparison")  # manuscript sections a paper can serve; library_catalog validates against the same list

MANAGED_SEARCH_PARAMETERS = {"q", "fl", "rows", "start", "sort", "fq", "wt"}  # set by the CLI's own search options, refused in --param
HIGHLIGHT_DEFAULTS        = {"hl.snippets": 3, "hl.fragsize": 200}            # snippets per field and snippet length in characters; --param replaces them
FACET_DEFAULTS            = {"facet.mincount": 1}                             # --param facet.mincount replaces it
MAX_ROWS                  = 2000                                              # largest page of records SciX returns
WORD_CLOUD_MAX_ROWS       = 500                                               # most records a word cloud takes
ERROR_DETAIL_CHARS        = 800                                               # longest service error detail quoted in a message

REFERENCE_BATCH_SIZE = 16                                                          # the reference service resolves at most 16 strings per request and silently drops the rest
DEFAULT_TIMEOUT      = 30.0                                                        # seconds per request
COMMAND_TIMEOUTS     = {"reference": 120.0, "network": 120.0, "wordcloud": 120.0}  # seconds; a full reference batch, a network, or a word cloud can take tens of seconds
RATE_LIMIT_HEADERS   = ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset")


# User-facing error: run() prints it as "error: <message>" and returns exit_code (1 for service failures, 2 for usage and token errors)
class CliError(Exception):

    def __init__(self, message, exit_code=1):

        super().__init__(message)
        self.exit_code = exit_code


# Body and headers of a successful SciX API response
@dataclass(frozen=True)
class ApiResponse:

    body    : bytes
    headers : Mapping[str, str]

    # JSON value of the body, parsed on first use and kept; a body that is not UTF-8 JSON raises UnicodeDecodeError or JSONDecodeError
    @cached_property
    def payload(self):

        return json.loads(self.body.decode("utf-8"))


# Refuses every redirect, so the Authorization header never leaves the SciX API origin; urllib then raises HTTPError for the 3xx response
class RejectRedirectHandler(HTTPRedirectHandler):

    def redirect_request(self, _request, _file_pointer, _code, _message, _headers, _new_url):

        return None


# argparse type: an integer of at least 1
def positive_int(value):

    number = int(value)
    if number < 1: raise argparse.ArgumentTypeError("must be at least 1")

    return number


# argparse type: an integer of at least 0
def nonnegative_int(value):

    number = int(value)
    if number < 0: raise argparse.ArgumentTypeError("must be at least 0")

    return number


# argparse type of bigquery --rows: 1 to MAX_ROWS
def rows_int(value):

    number = positive_int(value)
    if number > MAX_ROWS: raise argparse.ArgumentTypeError(f"must be at most {MAX_ROWS}")

    return number


# argparse type of search --rows: 0 to MAX_ROWS; 0 returns only counts, facets, and statistics
def search_rows(value):

    number = nonnegative_int(value)
    if number > MAX_ROWS: raise argparse.ArgumentTypeError(f"must be at most {MAX_ROWS}")

    return number


# argparse type of wordcloud --rows: 1 to WORD_CLOUD_MAX_ROWS
def word_cloud_rows(value):

    number = positive_int(value)
    if number > WORD_CLOUD_MAX_ROWS: raise argparse.ArgumentTypeError(f"must be at most {WORD_CLOUD_MAX_ROWS}")

    return number


# argparse type of --timeout: seconds from 1 to 300
def bounded_timeout(value):

    number = float(value)
    if not 1 <= number <= 300: raise argparse.ArgumentTypeError("must be between 1 and 300 seconds")

    return number


# Command-line parser: global options, then one subcommand per SciX service
def build_parser():

    parser = argparse.ArgumentParser(description="Call stable, read-only SciX API workflows. Research decisions and result synthesis remain in the nasa-ads skill instructions.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--library-dir", help="personal literature library used by search capture")
    parser.add_argument("--no-store", action="store_true", help="run a metadata/API check without local search capture")
    parser.add_argument("--timeout", type=bounded_timeout, help="request timeout in seconds (default: 30; 120 per reference batch and for network and wordcloud; range: 1-300)")
    parser.add_argument("--show-rate-limit", action="store_true", help="write SciX rate-limit response headers to stderr")

    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="search SciX literature")
    search.add_argument("-q", "--query", required=True, help="native SciX query")
    search.add_argument("--fields", default=DEFAULT_FIELDS, help="comma-separated fields to return")
    search.add_argument("--rows", type=search_rows, default=10, help=f"records to return (0-{MAX_ROWS}; 0 returns only counts, facets, and stats)")
    search.add_argument("--start", type=nonnegative_int, default=0)
    search.add_argument("--sort", help='sort expression, for example "date desc"')
    search.add_argument("--highlight", action="append", default=[], metavar="FIELD", help="return matching snippets from a field such as title, abstract, or body")
    search.add_argument("--highlight-query", help="terms to highlight (default: the quoted phrases of --query)")
    search.add_argument("--facet", action="append", default=[], metavar="FIELD", help="count matches by a facet field such as year, bibstem_facet, or doctype")
    search.add_argument("--facet-limit", type=positive_int, default=20, help="facet values to return per field (default: 20)")
    search.add_argument("--stats", action="append", default=[], metavar="FIELD", help="summary statistics of a numeric field such as citation_count")
    search.add_argument("--param", action="append", default=[], metavar="KEY=VALUE", help="another search parameter, such as hl.fragsize=300 or facet.pivot=year,doctype")
    search.add_argument("--collection", action="append", default=[])
    search.add_argument("--role", action="append", choices=WRITING_ROLES, default=[])
    search.add_argument("--fq", dest="filter", action="append", default=[], help="filter query; repeat for multiple fq values")

    bigquery = subparsers.add_parser("bigquery", help="look up many bibcodes through the big-query endpoint")
    bigquery.add_argument("bibcodes", nargs="*", help="bibcodes to look up")
    bigquery.add_argument("--bibcodes-file", help="UTF-8 file containing one bibcode per line; use - for stdin")
    bigquery.add_argument("-q", "--query", default="*:*", help="main SciX query")
    bigquery.add_argument("--fields", default=DEFAULT_FIELDS)
    bigquery.add_argument("--collection", action="append", default=[])
    bigquery.add_argument("--role", action="append", choices=WRITING_ROLES, default=[])
    bigquery.add_argument("--rows", type=rows_int, default=MAX_ROWS)
    bigquery.add_argument("--start", type=nonnegative_int, default=0)
    bigquery.add_argument("--sort")
    bigquery.add_argument("--fq", dest="filter", action="append", default=[], help="additional filter query; repeat for multiple values")

    export = subparsers.add_parser("export", help="export citations")
    export.add_argument("bibcodes", nargs="+")
    export.add_argument("--format", choices=EXPORT_FORMATS, default="bibtex", help="citation format (default: bibtex)")
    export.add_argument("--sort", help="SciX export sort expression")
    export.add_argument("--style", choices=CSL_STYLES, help="journal style of the csl format")
    export.add_argument("--csl-format", choices=tuple(CSL_FORMATS), default="unicode", help="text encoding of the csl format (default: unicode)")
    export.add_argument("--journal-format", choices=tuple(JOURNAL_FORMATS), help="journal names in aastex, aspc, and aasj csl styles")
    export.add_argument("--custom-format", help='custom format string, for example "%%1H:%%Y:%%q" (custom format only)')

    metrics = subparsers.add_parser("metrics", help="retrieve aggregate metrics")
    metrics.add_argument("bibcodes", nargs="+")
    metrics.add_argument("--type", dest="types", choices=METRIC_TYPES, action="append", help="metric type; repeat as needed (default: basic, citations, indicators)")
    metrics.add_argument("--histogram", choices=HISTOGRAM_TYPES, action="append", help="histogram category; repeat as needed")

    suggest = subparsers.add_parser("suggest", help="suggest potentially missing citations")
    suggest.add_argument("bibcodes", nargs="+", help="two or more bibcodes that define the existing bibliography")

    resolve = subparsers.add_parser("resolve", help="resolve full-text, data, and related resource links")
    resolve.add_argument("bibcode")
    resolve.add_argument("--link-type", help="optional resolver type such as esource, data, citations, or references")

    reference = subparsers.add_parser("reference", help="resolve free-text reference strings to bibcodes")
    reference.add_argument("references", nargs="*", help="reference strings, each shell-quoted")
    reference.add_argument("--references-file", help="UTF-8 file containing one reference per line; use - for stdin")

    objects = subparsers.add_parser("objects", help="resolve astronomical object names through SIMBAD and NED")
    objects.add_argument("identifiers", nargs="*", help="object names or identifiers")
    objects.add_argument("--query", dest="object_query", help="translate an object: query into the SciX search query it runs")

    journals = subparsers.add_parser("journals", help="find journals and their bibstems in the SciX journal database")
    journals.add_argument("term", help="journal name or abbreviation, or a bibstem")
    journals.add_argument("--summary", action="store_true", help="return the journal summary for the bibstem given as the term")
    journals.add_argument("--completeness", action="store_true", help="keep the per-volume completeness details in a journal summary")

    network = subparsers.add_parser("network", help="group papers by shared references or shared authors")
    network.add_argument("kind", choices=("paper", "author"))
    network.add_argument("bibcodes", nargs="*")
    network.add_argument("--bibcodes-file", help="UTF-8 file containing one bibcode per line; use - for stdin")
    network.add_argument("--full", action="store_true", help="keep the per-paper graph of a paper network")

    cloud = subparsers.add_parser("wordcloud", help="weighted terms across the records a query returns")
    cloud.add_argument("-q", "--query", required=True, help="native SciX query")
    cloud.add_argument("--rows", type=word_cloud_rows, default=150, help=f"records to use (default: 150; at most {WORD_CLOUD_MAX_ROWS})")
    cloud.add_argument("--sort", help="sort expression for selecting the records")

    return parser


# The SciX token from ADS_API_TOKEN, stripped, or None when it is unset or blank
def token_if_available(environ):

    return environ.get(TOKEN_ENV, "").strip() or None


# The SciX token, or a CliError with exit code 2 that says where to create one
def resolve_token(environ):

    token = token_if_available(environ)
    if not token: raise CliError(f"Set {TOKEN_ENV}, then retry. Create a token at {TOKEN_URL}", exit_code=2)

    return token


# Directory that holds one kind of the skill's data: value when given, else the directory the environment variable override
# names, else nasa-ads/<name> under LOCALAPPDATA on Windows and under the XDG base directory elsewhere
#   xdg, default : XDG variable of the base directory and its default under the home directory, such as XDG_CACHE_HOME and .cache
def user_dir(value, environ, override, xdg, default, name):

    chosen = value or environ.get(override, "").strip()
    if chosen: return Path(chosen).expanduser().resolve()
    if os.name == "nt": base = environ.get("LOCALAPPDATA", "").strip() or Path.home() / "AppData/Local"
    else: base = environ.get(xdg, "").strip() or Path.home() / default

    return (Path(base).expanduser() / "nasa-ads" / name).resolve()


# Stripped values without blanks and repeats, in first-seen order
def unique_nonempty(values):

    result = []
    seen   = set()
    for value in values:
        stripped = value.strip()
        if stripped and stripped not in seen:
            seen.add(stripped)
            result.append(stripped)

    return result


# Positional values followed by the lines of an optional UTF-8 input file ("-" reads stdin), through unique_nonempty
def input_values(values, path, stdin):

    lines = []
    try:
        if path == "-": lines = list(stdin)
        elif path:
            with open(path, encoding="utf-8-sig") as handle:
                lines = list(handle)
    except OSError as exc:
        raise CliError(f"Unable to read input file {path!r}: {exc}", exit_code=2) from exc
    except UnicodeDecodeError as exc:
        raise CliError(f"Input file {path!r} is not UTF-8 text: {exc}", exit_code=2) from exc

    return unique_nonempty([*values, *lines])


# Compact UTF-8 JSON bytes of a request body
def json_bytes(value):

    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# Error detail for a message: whitespace collapsed, the token replaced by [redacted], then cut to ERROR_DETAIL_CHARS
# Redaction comes before the cut, so a cut never leaves part of the token
def redacted_detail(detail, token):

    return " ".join(detail.split()).replace(token, "[redacted]")[:ERROR_DETAIL_CHARS]


# Detail of an HTTP error body: the error, message, or detail field of a JSON object, otherwise the whole body; empty for an empty body
def concise_response_text(body, token):

    text = body.decode("utf-8", errors="replace").strip()
    if not text: return ""
    try:
        detail = json.loads(text)
    except json.JSONDecodeError:
        detail = text
    if isinstance(detail, dict): detail = detail.get("error") or detail.get("message") or detail.get("detail") or detail

    return redacted_detail(str(detail), token)


# Detail of an error that SciX reports with HTTP 200 as a JSON object with an Error or error key; empty for any other body
def application_error_text(response, token):

    try:
        payload = response.payload
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict) or ("Error" not in payload and "error" not in payload): return ""

    parts  = [payload.get("Error") or payload.get("error"), payload.get("Error Info") or payload.get("message") or payload.get("detail")]
    detail = ": ".join(str(part) for part in parts if part)

    return redacted_detail(detail, token) or "SciX returned an unspecified application error."


# SciX rate-limit headers as Name=value pairs joined by spaces; empty when none is present
def format_rate_limit(headers):

    normalized = {name.lower(): value for name, value in headers.items()}
    values     = []
    for name in RATE_LIMIT_HEADERS:
        value = normalized.get(name.lower())
        if value is not None: values.append(f"{name}={value}")

    return " ".join(values)


# Send one SciX API request; the token goes only into the Authorization header
#   query   : (key, value) pairs of the URL query string
#   body    : request bytes, described by content_type
#   timeout : seconds
#   opener  : callable(request, timeout=...) that tests pass instead of the redirect-refusing opener
#   accept  : Accept header
#   return  : ApiResponse; HTTP errors, refused redirects, unreachable hosts, dropped connections, malformed or interrupted responses, and error payloads in a 200 response raise CliError with the token redacted
def request_api(method, path, token, *, query=None, body=None, content_type=None, timeout=DEFAULT_TIMEOUT, opener=None, accept="application/json, text/plain;q=0.9, */*;q=0.8"):

    url = f"{API_BASE_URL}{path}"
    if query: url = f"{url}?{urlencode(query, doseq=True)}"
    headers = {"Authorization": f"Bearer {token}", "Accept": accept, "User-Agent": USER_AGENT}
    if content_type: headers["Content-Type"] = content_type

    request      = Request(url, data=body, headers=headers, method=method)
    open_request = opener or build_opener(RejectRedirectHandler()).open
    try:
        with open_request(request, timeout=timeout) as response:
            result = ApiResponse(body=response.read(), headers=dict(response.headers.items()))
            detail = application_error_text(result, token)
            if detail: raise CliError(f"SciX API returned an application error. {detail}")
            return result
    except HTTPError as exc:
        if 300 <= exc.code < 400: raise CliError(f"SciX API returned HTTP {exc.code} {exc.reason}; the redirect was not followed.") from exc
        parts = [f"SciX API returned HTTP {exc.code} {exc.reason}.", concise_response_text(exc.read(), token), format_rate_limit(exc.headers or {})]
        raise CliError(" ".join(part for part in parts if part)) from exc
    except (OSError, HTTPException) as exc:  # URLError, timeouts, and connections reset while the body is read are OSErrors
        reason = getattr(exc, "reason", exc)
        raise CliError(f"Unable to reach the SciX API: {reason}") from exc


# JSON value of a response body; label names the service in the CliError for an invalid body
def decode_json_response(response, label):

    try:
        return response.payload
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(f"SciX returned an invalid {label} response.") from exc


# Fields to request: --fields, plus id when highlighting (SciX keys snippets by record id) and DEFAULT_FIELDS when the records are stored
# Bigquery has no --highlight option, hence the getattr
def capture_fields(args):

    fields = args.fields.split(",")
    if getattr(args, "highlight", None): fields.append("id")
    if not args.no_store: fields += DEFAULT_FIELDS.split(",")

    return ",".join(unique_nonempty(fields))


# (key, value) pairs of the --param options; CliError for an item without KEY=VALUE or a key that a search option sets
def passthrough_parameters(args):

    parameters = []
    for item in args.param:
        key, separator, value = item.partition("=")
        key                   = key.strip()
        if not separator or not key: raise CliError(f"--param needs KEY=VALUE: {item!r}", exit_code=2)
        if key in MANAGED_SEARCH_PARAMETERS: raise CliError(f"Set {key} with its own search option.", exit_code=2)
        parameters.append((key, value))

    return parameters


# parameters, then the defaults whose key no passthrough pair sets, then the passthrough pairs
def with_overrides(parameters, defaults, passthrough):

    replaced = {key for key, _value in passthrough}

    return [*parameters, *((key, value) for key, value in defaults.items() if key not in replaced), *passthrough]


# Facet parameters of one field, with the --facet-limit
def facet_parameters(args, field):

    return [("facet", "true"), ("facet.field", field), ("facet.limit", args.facet_limit)]


# Query pairs of the main search request: query, fields, page, sort, and filters, then the highlight, facet, statistics, and --param pairs
# SciX returns highlights only for an explicit hl.q, so the quoted phrases of the query are the default highlight terms
# The SciX gateway keeps one value per facet or statistics field, so this request carries the first field of each and add_field_counts the rest
def search_query(args):

    query = [("q", args.query), ("fl", capture_fields(args)), ("rows", args.rows), ("start", args.start)]
    if args.sort: query.append(("sort", args.sort))
    query.extend(("fq", value) for value in args.filter)
    defaults = {}
    if args.highlight:
        terms = args.highlight_query or " OR ".join(f'"{phrase.strip()}"' for phrase in re.findall(r'"([^"]+)"', args.query) if phrase.strip())
        if not terms: raise CliError("Give --highlight-query with the terms to highlight; --query has no quoted phrase.", exit_code=2)
        query += [("hl", "true"), ("hl.fl", ",".join(unique_nonempty(args.highlight))), ("hl.q", terms)]
        defaults.update(HIGHLIGHT_DEFAULTS)
    facets = unique_nonempty(args.facet)
    if facets:
        query += facet_parameters(args, facets[0])
        defaults.update(FACET_DEFAULTS)
    statistics = unique_nonempty(args.stats)
    if statistics: query += [("stats", "true"), ("stats.field", statistics[0])]

    return with_overrides(query, defaults, passthrough_parameters(args))


# Add the facet counts and statistics of every facet and statistics field after the first to a search response (a dict)
# Each field gets its own count-only request, which keeps the --param pairs of its own kind (facet.* or stats.*)
#   api : request_api bound to the command's token, timeout, and opener
def add_field_counts(payload, args, api):

    # Count-only requests as (response section, field table, field, query pairs)
    base        = [("q", args.query), ("fl", "id"), ("rows", 0), ("start", 0), *(("fq", value) for value in args.filter)]
    passthrough = passthrough_parameters(args)
    facet_own   = [(key, value) for key, value in passthrough if key.startswith("facet.")]
    stats_own   = [(key, value) for key, value in passthrough if key.startswith("stats.")]
    requests    = []
    for field in unique_nonempty(args.facet)[1:]: requests.append(("facet_counts", "facet_fields", field, with_overrides([*base, *facet_parameters(args, field)], FACET_DEFAULTS, facet_own)))
    for field in unique_nonempty(args.stats)[1:]: requests.append(("stats", "stats_fields", field, [*base, ("stats", "true"), ("stats.field", field), *stats_own]))

    # Copy each field's entry of its response into payload
    for section, table, field, query in requests:
        counted = decode_json_response(api("GET", "/search/query", query=query), "search")
        source  = ((counted.get(section) or {}).get(table) or {}) if isinstance(counted, dict) else {}
        if field in source: payload.setdefault(section, {}).setdefault(table, {})[field] = source[field]


# Nonempty highlight snippets of a search response (a dict), each with the bibcode of its record id
def search_highlights(payload):

    highlighting = payload.get("highlighting")
    if not isinstance(highlighting, dict): return []
    docs     = (payload.get("response") or {}).get("docs") or []
    bibcodes = {str(doc.get("id")): doc.get("bibcode") for doc in docs if isinstance(doc, dict)}

    return [{"bibcode": bibcodes.get(str(record_id)), "id": record_id, "fields": fields} for record_id, fields in highlighting.items() if fields]


# Bibcodes of bigquery and network from the arguments and --bibcodes-file; CliError when there is none
def input_bibcodes(args, stdin):

    bibcodes = input_values(args.bibcodes, args.bibcodes_file, stdin)
    if not bibcodes: raise CliError("Provide at least one bibcode or --bibcodes-file.", exit_code=2)

    return bibcodes


# One line of compact JSON in key order, the output of every command that prints JSON
def output_json(value):

    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


# Print a search or bigquery response with the result of storing its records in the personal library under "literature"
# --no-store and a count-only search (--rows 0) print the response as it is
# A failed capture prints the response with the error under "literature", then raises CliError
def write_search_result(payload, args, stdout, environ, token):

    if args.no_store or args.rows == 0:
        stdout.write(output_json(payload))
        return
    if not isinstance(payload, dict): raise CliError("SciX search returned an invalid response object.")

    # library_catalog imports ads_api, so it loads here, and only when records are stored
    import library_catalog

    parameters = {"command": args.command, "fields": capture_fields(args), "start": args.start, "rows": args.rows, "sort": args.sort, "filters": args.filter}
    if getattr(args, "param", None): parameters["params"] = args.param  # only search has --param
    capture = library_catalog.capture_in_library(args.library_dir, environ, payload, query=args.query, parameters=parameters, collections=args.collection, roles=args.role)
    failed  = capture["status"] == "failed"
    if failed: capture["error"] = capture["error"].replace(token, "[redacted]")
    stdout.write(output_json({**payload, "literature": capture}))
    if failed: raise CliError("Search succeeded; literature capture failed. Save the response and retry capture. " + capture["error"])


# Run one parsed command: build its requests, send them, and write the result
#   stdin   : source of "--bibcodes-file -" and "--references-file -"
#   stderr  : receives the rate-limit headers of the command's response (the main one of a search, the last batch of reference) with --show-rate-limit
#   opener  : HTTP opener that tests pass to request_api, None otherwise
#   environ : environment that locates the default library for search capture
def execute(args, token, *, stdin, stdout, stderr, opener, environ):

    # Every request of a command shares the token, the timeout, and the opener
    api = partial(request_api, token=token, timeout=args.timeout, opener=opener)
    if args.command == "search":
        response = api("GET", "/search/query", query=search_query(args))
        payload  = decode_json_response(response, "search")
        if isinstance(payload, dict):
            add_field_counts(payload, args, api)
            if args.highlight: payload["highlights"] = search_highlights(payload)
        write_search_result(payload, args, stdout, environ, token)
    elif args.command == "bigquery":
        # The bibcodes are posted as CSV, and the {!bitset} filter limits the main query to them
        bibcodes = input_bibcodes(args, stdin)
        query    = [("q", args.query), ("fl", capture_fields(args)), ("rows", args.rows), ("start", args.start), ("fq", "{!bitset}")]
        if args.sort: query.append(("sort", args.sort))
        query.extend(("fq", value) for value in args.filter)
        body     = ("bibcode\n" + "\n".join(bibcodes) + "\n").encode("utf-8")
        response = api("POST", "/search/bigquery", query=query, body=body, content_type="big-query/csv")
        write_search_result(decode_json_response(response, "big-query"), args, stdout, environ, token)
    elif args.command == "export":
        # Options that do not fit the format are refused before the request
        bibcodes = unique_nonempty(args.bibcodes)
        if not bibcodes: raise CliError("Provide at least one bibcode.", exit_code=2)
        if args.format == "csl" and not args.style: raise CliError("The csl format requires --style.", exit_code=2)
        if args.format == "custom" and not args.custom_format: raise CliError("The custom format requires --custom-format.", exit_code=2)
        if args.style and args.format != "csl": raise CliError("--style applies to the csl format.", exit_code=2)
        if args.custom_format and args.format != "custom": raise CliError("--custom-format applies to the custom format.", exit_code=2)
        if args.journal_format and args.style not in JOURNAL_FORMAT_STYLES: raise CliError("--journal-format applies to the aastex, aspc, and aasj csl styles.", exit_code=2)

        # One bibcode in a plain format is a GET of the citation text; anything else is a JSON POST that answers {"export": text}
        if len(bibcodes) == 1 and args.format not in {"csl", "custom"}:
            response = api("GET", f"/export/{args.format}/{quote(bibcodes[0], safe='')}")
            try:
                export_text = response.body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CliError("SciX returned an invalid citation export.") from exc
        else:
            payload = {"bibcode": bibcodes}
            if args.format == "csl":
                payload["style"]  = args.style
                payload["format"] = CSL_FORMATS[args.csl_format]
                if args.journal_format: payload["journalformat"] = JOURNAL_FORMATS[args.journal_format]
            elif args.format == "custom":
                payload["format"] = args.custom_format
            if args.sort: payload["sort"] = args.sort
            response = api("POST", f"/export/{args.format}", body=json_bytes(payload), content_type="application/json")
            payload  = decode_json_response(response, "citation export")
            if not isinstance(payload, dict) or not isinstance(payload.get("export"), str): raise CliError("SciX citation export response lacks an export field.")
            export_text = payload["export"]
        stdout.write(export_text)
        if not export_text.endswith("\n"): stdout.write("\n")
    elif args.command == "metrics":
        # The types default to DEFAULT_METRIC_TYPES, and --histogram needs --type histograms
        bibcodes = unique_nonempty(args.bibcodes)
        if not bibcodes: raise CliError("Provide at least one bibcode.", exit_code=2)
        payload = {"bibcodes": bibcodes, "types": args.types or list(DEFAULT_METRIC_TYPES)}
        if args.histogram:
            if "histograms" not in payload["types"]: raise CliError("--histogram requires --type histograms.", exit_code=2)
            payload["histograms"] = args.histogram
        response = api("POST", "/metrics", body=json_bytes(payload), content_type="application/json")
        stdout.write(output_json(decode_json_response(response, "metrics")))
    elif args.command == "suggest":
        bibcodes = unique_nonempty(args.bibcodes)
        if len(bibcodes) < 2: raise CliError("Citation helper requires at least two distinct bibcodes.", exit_code=2)
        response = api("POST", "/citation_helper", body=json_bytes({"bibcodes": bibcodes}), content_type="application/json")
        stdout.write(output_json(decode_json_response(response, "citation-helper")))
    elif args.command == "resolve":
        # The link type keeps its colons (doi:...) and encodes its slashes
        path = f"/resolver/{quote(args.bibcode, safe='')}"
        if args.link_type: path += f"/{quote(args.link_type, safe=':')}"
        response = api("GET", path)
        stdout.write(output_json(decode_json_response(response, "resolver")))
    elif args.command == "reference":
        # Batches of REFERENCE_BATCH_SIZE strings, merged into one list; an unresolved entry (a bibcode of dots) gets a null bibcode
        references = input_values(args.references, args.references_file, stdin)
        if not references: raise CliError("Provide at least one reference string or --references-file.", exit_code=2)
        resolved = []
        for start in range(0, len(references), REFERENCE_BATCH_SIZE):
            # The service answers in plain text unless JSON is the only accepted type
            response = api("POST", "/reference/text", body=json_bytes({"reference": references[start : start + REFERENCE_BATCH_SIZE]}), content_type="application/json", accept="application/json")
            payload  = decode_json_response(response, "reference service")
            entries  = payload.get("resolved") if isinstance(payload, dict) else None
            if not isinstance(entries, list): raise CliError("SciX reference service response lacks a resolved list.")
            for entry in entries:
                if not isinstance(entry, dict): raise CliError("SciX reference service returned an invalid entry.")
                bibcode = entry.get("bibcode")
                resolved.append({**entry, "bibcode": bibcode if isinstance(bibcode, str) and bibcode.strip(". ") else None})
        stdout.write(output_json({"count": len(resolved), "resolved_count": sum(1 for entry in resolved if entry["bibcode"]), "resolved": resolved}))
    elif args.command == "objects":
        # Identifiers resolve names, and --query translates an object: query; exactly one of them is given
        identifiers = unique_nonempty(args.identifiers)
        if bool(identifiers) == bool(args.object_query): raise CliError("Provide object identifiers or --query, but not both.", exit_code=2)
        path, body = ("/objects/query", {"query": [args.object_query]}) if args.object_query else ("/objects", {"identifiers": identifiers})
        response   = api("POST", path, body=json_bytes(body), content_type="application/json")
        stdout.write(output_json(decode_json_response(response, "objects")))
    elif args.command == "journals":
        # A search for the term, or with --summary the summary of the bibstem; without --completeness the summary drops its
        # per-volume completeness table, which dwarfs the rest, and lists the dropped path under omitted
        term = args.term.strip()
        if not term: raise CliError("Provide a journal name, abbreviation, or bibstem.", exit_code=2)
        response = api("GET", f"/journals/{'summary' if args.summary else 'journal'}/{quote(term, safe='')}")
        payload  = decode_json_response(response, "journals")
        summary  = payload.get("summary") if isinstance(payload, dict) else None
        master   = summary.get("master") if isinstance(summary, dict) else None
        if args.summary and not args.completeness and isinstance(master, dict) and "completeness_details" in master:
            summary["master"]  = {key: value for key, value in master.items() if key != "completeness_details"}
            payload["omitted"] = ["summary.master.completeness_details"]
        stdout.write(output_json(payload))
    elif args.command == "network":
        # Without --full a paper network keeps its paper groups and drops the per-paper graph, listed under omitted;
        # a small paper set yields no groups, and its per-paper graph is then all there is and stays
        response = api("POST", f"/vis/{args.kind}-network", body=json_bytes({"bibcodes": input_bibcodes(args, stdin)}), content_type="application/json")
        payload  = decode_json_response(response, "network")
        data     = payload.get("data") if isinstance(payload, dict) else None
        if args.kind == "paper" and not args.full and isinstance(data, dict) and "fullGraph" in data and data.get("summaryGraph"):
            payload["data"]    = {key: value for key, value in data.items() if key != "fullGraph"}
            payload["omitted"] = ["data.fullGraph"]
        stdout.write(output_json(payload))
    elif args.command == "wordcloud":
        # The service takes every value as a one-item list
        payload = {"q": [args.query], "rows": [args.rows]}
        if args.sort: payload["sort"] = [args.sort]
        response = api("POST", "/vis/word-cloud", body=json_bytes(payload), content_type="application/json")
        stdout.write(output_json(decode_json_response(response, "word cloud")))

    if args.show_rate_limit:
        rate_limit = format_rate_limit(response.headers)
        if rate_limit: stderr.write(f"{rate_limit}\n")


# Command-line entry: parse argv, read the token, and execute the command
#   environ, stdin, stdout, stderr, opener : replacements that tests pass for os.environ, the standard streams, and the HTTP opener
#   return                                 : exit code; a CliError is printed to stderr as "error: <message>" and returns its exit_code
def run(argv=None, *, environ=None, stdin=None, stdout=None, stderr=None, opener=None):

    args = build_parser().parse_args(argv)
    if args.timeout is None: args.timeout = COMMAND_TIMEOUTS.get(args.command, DEFAULT_TIMEOUT)
    environ = os.environ if environ is None else environ
    stderr  = stderr or sys.stderr
    try:
        token = resolve_token(environ)
        execute(args, token, stdin=stdin or sys.stdin, stdout=stdout or sys.stdout, stderr=stderr, opener=opener, environ=environ)
    except CliError as exc:
        stderr.write(f"error: {exc}\n")
        return exc.exit_code

    return 0


# Switch the standard streams to UTF-8; a stream without reconfigure (replaced or absent) stays as it is
def configure_stdio():

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure): reconfigure(encoding="utf-8")


if __name__ == "__main__":

    configure_stdio()
    raise SystemExit(run())

# fmt: on
