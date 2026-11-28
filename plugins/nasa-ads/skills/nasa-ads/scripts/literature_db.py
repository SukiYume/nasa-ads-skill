#!/usr/bin/env python3
# fmt: off

# Personal literature library: each investigated SciX paper with its verified article and a digest of the reading, reused by later work.
#   1. Schema: the SQLite tables, an FTS5 index over one search document per digested version, and the connections.
#   2. Digests: validation, the rules for a newly authored digest, quote and section checks against the text, and merges.
#   3. Ingest: check a fulltext.py manifest, copy its files into the object store, merge paper identities, store the digest.
#   4. Reuse: lookup, show, bounded passages of the stored text, search, and list.
#   5. Evidence tables: citable findings and parameter values from stored digests, as JSON or CSV.
#   6. Maintenance: stats, audit, backup, restore, reindex, and compact.
#   7. Commands: the parser, the dispatch, and the trimmed JSON each command prints; library_catalog.py adds its own.
# Output: literature.sqlite3 and objects/ under the library directory (--library-dir, NASA_ADS_LITERATURE_DIR, or the
# platform default); each command prints compact JSON to stdout.
# Run: python literature_db.py [--library-dir DIR] <command>; library_catalog.py, library_web.py, and adslib.py also
# import its functions.

import argparse, csv, io, json, math, os, re, shutil, sqlite3, sys, unicodedata, uuid
from bisect import bisect_left
from pathlib import Path, PurePosixPath, PureWindowsPath

# Run as a script this module is __main__; the alias, set before the modules below load, gives library_catalog, which
# imports literature_db, this same module rather than a second copy with its own LiteratureError
sys.modules.setdefault("literature_db", sys.modules[__name__])

import ads_api, fulltext, library_catalog

# Release and schema versions
VERSION                 = "3.4.0"
DATABASE_SCHEMA_VERSION = 4  # PRAGMA user_version of a current database
DIGEST_SCHEMA_VERSION   = 4  # schema_version of a current digest

# Database connections
DATABASE_TIMEOUT = 10.0  # seconds a connection waits for another connection's write lock

# Digest structure, vocabularies, and validation messages
DIGEST_REQUIRED_FIELDS  = ("schema_version", "language", "facets", "reading")
DIGEST_LANGUAGE         = "zh-CN"  # language of an authored digest's prose
DIGEST_LIST_FIELDS      = ("keywords", "entities", "datasets", "methods", "global_limitations", "assessment", "data_products")
DIGEST_FIELDS           = {*DIGEST_REQUIRED_FIELDS, "overview", *DIGEST_LIST_FIELDS}
READING_STATUSES        = {"full", "targeted", "visual"}
READING_STATUS_RANK     = {"targeted": 1, "visual": 2, "full": 3}  # a merged reading keeps the higher status
FINDING_KINDS           = {"measurement", "constraint", "interpretation", "prediction", "nondetection", "method", "comparison", "limitation"}
CONFIDENCE_LEVELS       = {"high", "medium", "low"}
STUDY_TYPES             = {"observational", "theoretical", "simulation", "laboratory", "instrumentation", "methods", "catalog", "review"}
ENTITY_TYPES            = {"source", "instrument", "survey", "catalog", "software", "simulation", "model", "other"}
DATASET_TYPES           = {"observation", "survey", "archival", "catalog", "simulation", "laboratory"}
LOCATOR_FIELDS          = ("section", "page", "figure", "table", "equation", "appendix", "paragraph")
VALUE_STATUSES          = {"measured", "fitted", "derived", "fixed", "assumed", "predicted", "upper-limit", "lower-limit"}
VALUE_TEXT_FIELDS       = ("symbol", "unit", "uncertainty", "qualifier", "model", "dataset", "method", "condition", "cited_from")
PARAMETER_FIELDS        = ("name", "value", "range", "status", *VALUE_TEXT_FIELDS)
DATA_PRODUCT_TYPES      = {"data", "code", "catalog", "table", "software", "other"}
GENERIC_SECTION_LABELS  = {"all sections", "complete article", "entire article", "full article", "full paper", "whole article", "全文", "全部章节", "整篇文章", "整篇论文"}  # labels of the whole article, refused where a section is required
NUMBER_TEXT_PATTERN     = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")  # a number written as a string, accepted as a range bound
MESSAGE_ID_LIMIT        = 12  # finding ids or fields a digest error or warning names before "and N more"

# Search: the search_documents columns each --scope matches (all matches every column), and the column order of search_documents and search_fts
SCOPE_COLUMNS  = {"all": (), "metadata": ("title", "authors", "abstract", "identifiers", "entities"), "summary": ("topics", "overview", "facets", "findings", "methods", "limitations"), "fulltext": ("full_text",)}
SEARCH_COLUMNS = ("paper_id", "version_id", "digest_id", "title", "authors", "abstract", "identifiers", "entities", "topics", "overview", "facets", "findings", "methods", "limitations", "full_text")

# Quote anchors and section matching
MIN_QUOTE_ANCHOR_CHARS = 12  # shortest quote, in letters and digits, that can anchor a finding
SPLIT_QUOTE_CHARS      = 40  # a quote at least this long also tries each half, so one miscopied stretch still anchors it
MIN_TITLE_MATCH_CHARS  = 4   # shortest heading title, without its number, that matches as part of a longer label
# Match numbers in the original text so their boundaries survive the removal of spaces and markup.
COMPARISON_SIGNS     = "<>=≤≥≲≳⩽⩾≪≫"
NUMBER_DASHES        = str.maketrans("‐‑–−", "----")  # one source character per replacement preserves offsets
NUMBER_MARK_PATTERN  = re.compile(r"[-⁻](?=\.?[\d⁰¹²³⁴⁵⁶⁷⁸⁹])|(?<![A-Za-z])\.(?=\d)")
POWER_EXPONENT       = r"(?:\^\{?[+-]?\d+\}?|[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)"
QUOTE_NUMBER_PATTERN = re.compile(rf"(?:[{COMPARISON_SIGNS}]+\s*)?[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+|(?:\s*(?:[×x·]|\\times|\\cdot)\s*10)?{POWER_EXPONENT})?")

# Section and locator labels as articles print them
SECTION_PREFIX_PATTERN     = re.compile(r"^(?:(?:sections?|sects?|secs?)(?![a-z])\.?|§)\s*", re.IGNORECASE)                       # "Sec." or "§" before a section number
LOCATOR_LABEL_PATTERNS     = {"table": r"tab(?:le)?\.?", "figure": r"fig(?:ure)?s?\.?", "equation": r"eq(?:uation)?s?\.?"}        # how an article prints each label
LOCATOR_PART_PATTERN       = re.compile(r"\s*(?:[;,]|\band\b)\s*", re.IGNORECASE)                                                 # separator of a compound locator such as 2; Table 1
LOCATOR_RANGE_PATTERN      = re.compile(r"^((?:§\s*)?(?:[a-z]?\d+(?:\.\d+)*|[ivxlc]+))\s*[-\u2013\u2014]\s*\S+$", re.IGNORECASE)  # a section range such as III-IV; group 1 is its first section
SECTION_TEXT_LABEL_PATTERN = re.compile(r"\b(tab(?:le)?|fig(?:ure)?s?|eq(?:uation)?s?)\.?\s*([A-Z]?\d+[a-z]?)", re.IGNORECASE)    # a table, figure, or equation label inside a section locator
# Leading number of a heading, such as 2.3, A.1, IV, or Appendix B
HEADING_NUMBER_PATTERN     = re.compile(
    r"^(?:§\s*)?((?:appendix|supplement)\s+[a-z0-9]+|[a-z]?\d+(?:\.\d+)*"
    r"|[a-z](?:\.\d+)+|[ivxlc]+(?:\.\d+)*)[.):]?(?=\s|$)",
    re.IGNORECASE,
)

# Section summaries
SUMMARIZED_SECTION_WORDS   = 150  # shortest section, in words, that a full reading summarizes
UNREAD_SECTION_WORDS       = 30   # shortest section, in words, that a targeted reading lists as unread; a shorter one is a lead-in to its subsections or a link block of the page
WORDS_PER_SUMMARY_CHAR     = 20   # a summary shorter than one character per this many section words is thin
MAX_REQUIRED_SUMMARY_CHARS = 200  # a summary of at least this many characters is never thin
# Headings no reading needs to summarize: front matter, abstract, references, footnotes, and acknowledgment, funding,
# availability, ethics, and author statements
UNSUMMARIZED_HEADING_RE    = re.compile(
    r"front matter|abstract|key ?words?|"
    r"(?:notes and )?references?(?: and notes| cited| list)?|bibliography|literature cited|footnotes?|"
    r"acknowledge?ments?(?: and (?:disclosure of )?funding)?|funding|authors?'? contributions?|"
    r"(?:data|code|software|materials?)(?: and (?:code|software|materials?))? availability(?: statements?)?|"
    r"ethics (?:approval|declarations?|statements?)|reporting summary|"
    r"competing interests?|conflicts? of interest|orcid ids"
)

# Paragraphs and passages of the stored text
HEADING_LINE_CHARS   = 150   # longest line that can be a heading between two paragraphs
MIN_GREP_CHUNK_CHARS = 1500  # --grep cuts a paragraph longer than this or --max-chars, whichever is larger, at line breaks
PASSAGE_MAX_CHARS    = 3000  # default --max-chars, the longest passage in characters
PASSAGE_GREP_LIMIT   = 5     # default --limit, the most --grep paragraphs returned

PARAGRAPH_END_PATTERN          = re.compile(r"[.!?:]['\")\]]*$")               # text that ends a sentence
PARAGRAPH_CONTINUATION_PATTERN = re.compile(r"^[a-z$\\,.;:)\]\u2013\u2014-]")  # text that continues the previous block's sentence

# Queries
VERSION_AUTHORITY_SQL  = "CASE v.version_kind " + " ".join(f"WHEN '{kind}' THEN {rank}" for kind, rank in fulltext.VERSION_AUTHORITY.items()) + f" ELSE {len(fulltext.VERSION_AUTHORITY)} END"  # SQL rank of a version kind, most authoritative first
TOPIC_VALUE_FIELDS     = ("name", "symbol", "model", "condition", "dataset", "method")  # value fields a topic can match
QUERY_TERM_PATTERN     = re.compile(r"[^\s,;:()]+")  # one term of a search query
FTS_SNIPPET_TOKENS     = 28                          # tokens of the snippet of an FTS5 match
OVERVIEW_SNIPPET_CHARS = 300                         # characters of the overview shown as the snippet of a literal match

# Evidence tables: the default row limit, and the CSV columns of the two row units, findings and values
EVIDENCE_LIMIT       = 200  # default --limit of findings and parameters
EVIDENCE_CSV_COLUMNS = {
    "findings" : ("bibcode", "citekey", "year", "title", "facet", "finding_id", "kind", "confidence", "statement", "locator", "quote", "quote_match", "cited_from", "compared_with", "values", "version_kind", "arxiv_versions", "reading_status"),
    "values"   : ("bibcode", "citekey", "year", "title", "facet", "finding_id", "statement", "kind", "confidence", "locator", "quote_match", *PARAMETER_FIELDS, "version_kind", "arxiv_versions", "reading_status"),
}

# Command output views
ROW_INTERNAL_FIELDS   = {"paper_id", "version_id", "artifact_sha256", "content_sha256", "score", "brief", "notes"}  # search and list row fields an agent does not act on
EVIDENCE_PAPER_FIELDS = ("bibcode", "title", "year", "version_kind", "arxiv_versions", "reading_status")            # paper fields an evidence table lists once per paper

# Database tables; library_catalog.SCHEMA_SQL adds the capture, organization, and citation tables
# settings belongs to the stored schema 4 and stays in it; the current code neither reads nor writes it
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    canonical_key TEXT NOT NULL UNIQUE,
    bibcode TEXT UNIQUE,
    title TEXT NOT NULL,
    authors_json TEXT NOT NULL DEFAULT '[]',
    abstract TEXT,
    year INTEGER,
    pub TEXT,
    doctype TEXT,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identifiers (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    normalized_value TEXT NOT NULL,
    UNIQUE(kind, normalized_value)
);
CREATE INDEX IF NOT EXISTS identifiers_paper_idx ON identifiers(paper_id);

CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    text_sha256 TEXT,
    content_sha256 TEXT NOT NULL,
    source TEXT NOT NULL,
    version_kind TEXT NOT NULL,
    format TEXT NOT NULL,
    final_url TEXT,
    artifact_path TEXT NOT NULL,
    text_path TEXT,
    manifest_path TEXT NOT NULL,
    retrieved_at TEXT,
    word_count INTEGER,
    page_count INTEGER,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(paper_id, version_kind, content_sha256)
);
CREATE INDEX IF NOT EXISTS versions_paper_idx ON versions(paper_id);
CREATE INDEX IF NOT EXISTS versions_artifact_hash_idx ON versions(sha256);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    text_sha256 TEXT,
    source TEXT NOT NULL,
    format TEXT NOT NULL,
    final_url TEXT,
    artifact_path TEXT NOT NULL,
    text_path TEXT,
    manifest_path TEXT NOT NULL,
    retrieved_at TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(version_id, sha256)
);
CREATE INDEX IF NOT EXISTS artifacts_version_idx ON artifacts(version_id);

CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL UNIQUE REFERENCES versions(id) ON DELETE CASCADE,
    reading_status TEXT NOT NULL,
    digest_hash TEXT NOT NULL,
    digest_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_documents (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL,
    version_id INTEGER NOT NULL UNIQUE,
    digest_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    authors TEXT NOT NULL,
    abstract TEXT NOT NULL,
    identifiers TEXT NOT NULL,
    entities TEXT NOT NULL,
    topics TEXT NOT NULL,
    overview TEXT NOT NULL,
    facets TEXT NOT NULL,
    findings TEXT NOT NULL,
    methods TEXT NOT NULL,
    limitations TEXT NOT NULL,
    full_text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS search_documents_paper_idx
    ON search_documents(paper_id);
"""

# FTS5 index that reads its text from search_documents; the triggers keep it in step with that table
FTS_TABLE_SQL  = "CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(paper_id UNINDEXED, version_id UNINDEXED, digest_id UNINDEXED, " + ", ".join(SEARCH_COLUMNS[3:]) + ", content = 'search_documents', content_rowid = 'id', tokenize = 'unicode61 remove_diacritics 2')"
FTS_INSERT_SQL = f"INSERT INTO search_fts(rowid, {', '.join(SEARCH_COLUMNS)}) VALUES (new.id, " + ", ".join(f"new.{column}" for column in SEARCH_COLUMNS) + ");"
FTS_DELETE_SQL = f"INSERT INTO search_fts(search_fts, rowid, {', '.join(SEARCH_COLUMNS)}) VALUES ('delete', old.id, " + ", ".join(f"old.{column}" for column in SEARCH_COLUMNS) + ");"
FTS_TRIGGERS   = {
    "search_documents_insert" : f"AFTER INSERT ON search_documents BEGIN {FTS_INSERT_SQL} END",
    "search_documents_delete" : f"AFTER DELETE ON search_documents BEGIN {FTS_DELETE_SQL} END",
    "search_documents_update" : f"AFTER UPDATE ON search_documents BEGIN {FTS_DELETE_SQL} {FTS_INSERT_SQL} END",
}


# Error that run() prints as "error: <message>"; exit_code is the command's exit status, 2 for invalid input or an unusable library
class LiteratureError(Exception):

    def __init__(self, message, exit_code=1):

        super().__init__(message)
        self.exit_code = exit_code


# Canonical JSON (sorted keys, no spaces): the stored form of every JSON column and the input of stable_digest
def json_text(value):

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# SHA-256 of the canonical JSON of value; stored as a digest's digest_hash and a brief's source_hash
def stable_digest(value):

    return fulltext.sha256_bytes(json_text(value).encode("utf-8"))


# Library directory: the --library-dir value when given, else NASA_ADS_LITERATURE_DIR, else nasa-ads/literature under
# %LOCALAPPDATA% on Windows and under $XDG_DATA_HOME or ~/.local/share elsewhere
def resolve_library_dir(value, environ):

    return ads_api.user_dir(value, environ, "NASA_ADS_LITERATURE_DIR", "XDG_DATA_HOME", ".local/share", "literature")


# Create the FTS5 table and its triggers; raises sqlite3.OperationalError when SQLite lacks FTS5
def create_search_index(connection):

    connection.execute(FTS_TABLE_SQL)
    for name, body in FTS_TRIGGERS.items(): connection.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")


# Error for a database whose user_version is not DATABASE_SCHEMA_VERSION: an older one points to the release that converts it, a newer one to an update
def unsupported_schema(version):

    if version < DATABASE_SCHEMA_VERSION:
        return LiteratureError(f"Database schema {version} comes from an earlier release. This release reads schema {DATABASE_SCHEMA_VERSION} only and leaves the library unchanged; convert it with release 3.2.3 (literature_db.py migrate) or choose another --library-dir.", 2)

    return LiteratureError(f"Database schema {version} is newer than this release, which uses schema {DATABASE_SCHEMA_VERSION}; update the skill.", 2)


# Create any missing tables of an empty or current database, which the caller has checked; returns whether FTS5 is available
def initialize_schema(connection):

    connection.executescript(SCHEMA_SQL)
    connection.executescript(library_catalog.SCHEMA_SQL)
    connection.execute(f"PRAGMA user_version = {DATABASE_SCHEMA_VERSION}")
    fts5 = True
    try:
        create_search_index(connection)
    except sqlite3.OperationalError as exc:
        if "fts5" not in str(exc).lower(): raise
        fts5 = False
    connection.commit()

    return fts5


# Open the library for writing, creating the directory, object store, and tables as needed; returns (connection, fts5 available)
def connect_library(library_dir):

    (library_dir / "objects").mkdir(parents=True, exist_ok=True)
    database_path          = library_dir / "literature.sqlite3"
    connection             = sqlite3.connect(database_path, timeout=DATABASE_TIMEOUT)
    connection.row_factory = sqlite3.Row
    version                = int(connection.execute("PRAGMA user_version").fetchone()[0])
    # Checked before the PRAGMAs too: journal_mode = WAL persists in the file, so a database from another release is refused unchanged
    if version not in (0, DATABASE_SCHEMA_VERSION):
        connection.close()
        raise unsupported_schema(version)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    try:
        return connection, initialize_schema(connection)
    except Exception:
        connection.close()
        raise


# Open the library read-only; returns (connection, fts5 available)
#   allow_missing : a library without a database reads as an empty in-memory one
def connect_library_readonly(library_dir, *, allow_missing=False):

    database_path = (library_dir / "literature.sqlite3").resolve()
    if not database_path.is_file():
        if not allow_missing: raise LiteratureError(f"Literature database does not exist: {database_path}", 2)
        connection             = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        return connection, initialize_schema(connection)
    connection             = sqlite3.connect(f"{database_path.as_uri()}?mode=ro", uri=True, timeout=DATABASE_TIMEOUT)
    connection.row_factory = sqlite3.Row
    version                = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version != DATABASE_SCHEMA_VERSION:
        connection.close()
        raise unsupported_schema(version)
    fts_table = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'search_fts'").fetchone()

    return connection, fts_table is not None


# Parsed JSON from a file path, or from stdin when path_value is -
def load_json(path_value, stdin):

    try:
        if path_value == "-": return json.load(stdin)
        return json.loads(Path(path_value).expanduser().read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LiteratureError(f"Unable to read JSON from {path_value}: {exc}", 2) from exc


# Shallow copy of value, which must be a JSON object; name labels it in the error
def require_mapping(value, name):

    if not isinstance(value, dict): raise LiteratureError(f"{name} must be an object.", 2)

    return dict(value)


# value stripped of surrounding whitespace; it must be a string, and non-empty unless allow_empty
def require_string(value, name, *, allow_empty=False):

    if not isinstance(value, str): raise LiteratureError(f"{name} must be a string.", 2)
    result = value.strip()
    if not result and not allow_empty: raise LiteratureError(f"{name} cannot be empty.", 2)

    return result


# Stripped non-empty strings in first-seen order, dropping later ones that differ only in case
def ordered_unique_casefolded_strings(values):

    result = []
    seen   = set()
    for value in values:
        stripped = value.strip()
        key      = stripped.casefold()
        if stripped and key not in seen:
            seen.add(key)
            result.append(stripped)

    return result


# Validated array of non-empty strings, deduplicated as ordered_unique_casefolded_strings does
def string_list(value, name):

    if not isinstance(value, list): raise LiteratureError(f"{name} must be an array of strings.", 2)

    return ordered_unique_casefolded_strings([require_string(item, f"{name}[{index}]") for index, item in enumerate(value)])


# Validate record[field] as an optional string list in place; an empty list removes the field
def optional_string_list(record, field, name):

    values = string_list(record.get(field, []), f"{name}.{field}")
    if values:
        record[field] = values
    else:
        record.pop(field, None)


# Validate each of fields in value as an optional string in place: stripped, and removed when null or blank
def validate_optional_string_fields(value, name, fields):

    for field in fields:
        text = "" if value.get(field) is None else require_string(value[field], f"{name}.{field}", allow_empty=True)
        if text:
            value[field] = text
        else:
            value.pop(field, None)


# Check that value has no field outside allowed
def reject_unknown_fields(value, name, allowed):

    unknown = set(value) - set(allowed)
    if unknown: raise LiteratureError(f"{name} has unsupported fields: {', '.join(sorted(unknown))}.", 2)


# value as a non-empty string that belongs to vocabulary
def require_vocabulary(value, name, vocabulary):

    text = require_string(value, name)
    if text not in vocabulary: raise LiteratureError(f"{name} must be one of {', '.join(sorted(vocabulary))}.", 2)

    return text


# Check that value names an entry of digest.<layer>, whose casefolded names are names; None skips the check
def require_reference(value, name, names, layer):

    if names is not None and value.casefold() not in names: raise LiteratureError(f"{name} must name an entry of digest.{layer}.", 2)


# Heading, section label, or object name with whitespace collapsed and case folded, for comparing them
def normalized_label(value):

    return " ".join(str(value).split()).casefold()


# Validated locator: known string fields, at least one of them set, and a section that names a real section of the article
def validate_locator(value, name):

    locator = require_mapping(value, name)
    reject_unknown_fields(locator, name, LOCATOR_FIELDS)
    validate_optional_string_fields(locator, name, LOCATOR_FIELDS)
    if not any(locator.values()): raise LiteratureError(f"{name} must identify a section, page, figure, table, equation, appendix, or paragraph.", 2)
    section = locator.get("section")
    if section and normalized_label(section) in GENERIC_SECTION_LABELS: raise LiteratureError(f"{name}.section must identify a specific article section.", 2)

    return locator


# Validated array of records that each have a name
#   optional_fields : optional string fields
#   list_fields     : optional string-list fields
#   locator         : whether a record may carry a locator; an empty one is dropped
def validate_named_records(value, name, *, optional_fields, list_fields=(), locator=False):

    if not isinstance(value, list): raise LiteratureError(f"{name} must be an array.", 2)
    allowed = {"name", *optional_fields, *list_fields}
    if locator: allowed.add("locator")
    result = []
    for index, raw in enumerate(value):
        item_name = f"{name}[{index}]"
        item      = require_mapping(raw, item_name)
        reject_unknown_fields(item, item_name, allowed)
        item["name"] = require_string(item.get("name"), f"{item_name}.name")
        validate_optional_string_fields(item, item_name, optional_fields)
        for field in list_fields: optional_string_list(item, field, item_name)
        if locator and "locator" in item:
            raw_locator = item["locator"]
            empty       = raw_locator is None or (isinstance(raw_locator, dict) and not any(str(part).strip() for part in raw_locator.values() if part is not None))
            if empty:
                del item["locator"]
            else:
                item["locator"] = validate_locator(raw_locator, f"{item_name}.locator")
        result.append(item)

    return result


# A range bound as a finite float, or None; a bound may be a number written as a string, which keeps the printed digits
def range_bound(bound):

    if isinstance(bound, bool): return None
    if isinstance(bound, (int, float)): return float(bound) if math.isfinite(bound) else None
    if isinstance(bound, str) and NUMBER_TEXT_PATTERN.fullmatch(bound.strip()):
        number = float(bound)
        return number if math.isfinite(number) else None

    return None


# Validated values of a finding: a name, a status, a value or a [low, high] range, and optional text fields
#   datasets, methods : casefolded names that a value's dataset and method must match; None skips the check
def validate_values(value, name, *, datasets=None, methods=None):

    if not isinstance(value, list): raise LiteratureError(f"{name} must be an array.", 2)
    result = []
    for index, raw in enumerate(value):
        item_name = f"{name}[{index}]"
        item      = require_mapping(raw, item_name)
        reject_unknown_fields(item, item_name, PARAMETER_FIELDS)
        item["name"] = require_string(item.get("name"), f"{item_name}.name")
        bounds       = item.get("range")
        if bounds is None or bounds == []:
            item.pop("range", None)
        else:
            numbers = [range_bound(bound) for bound in bounds] if isinstance(bounds, list) and len(bounds) == 2 else None
            if numbers is None or None in numbers: raise LiteratureError(f"{item_name}.range must be [low, high], each a finite number or a number written as a string such as \"57175.743510388\".", 2)
            if numbers[0] > numbers[1]: raise LiteratureError(f"{item_name}.range low exceeds high.", 2)
            item["range"] = [bound.strip() if isinstance(bound, str) else bound for bound in bounds]
        item_value = item.get("value")
        if "range" in item and (item_value is None or (isinstance(item_value, str) and not item_value.strip())):
            item.pop("value", None)
        elif isinstance(item_value, bool) or not isinstance(item_value, (str, int, float)):
            raise LiteratureError(f"{item_name}.value must be a string or number; give a range for an interval without a central value.", 2)
        elif isinstance(item_value, float) and not math.isfinite(item_value):
            raise LiteratureError(f"{item_name}.value must be finite.", 2)
        validate_optional_string_fields(item, item_name, VALUE_TEXT_FIELDS)
        item["status"] = require_vocabulary(item.get("status"), f"{item_name}.status", VALUE_STATUSES)
        if "dataset" in item: require_reference(item["dataset"], f"{item_name}.dataset", datasets, "datasets")
        if "method" in item: require_reference(item["method"], f"{item_name}.method", methods, "methods")
        result.append(item)

    return result


# Validated reading.sections: each entry, a heading string or {heading, gist}, is stored as {heading[, gist]}
# A repeated heading keeps its first entry, which takes the later gist only when it has none
def validate_section_entries(value, name):

    if not isinstance(value, list): raise LiteratureError(f"{name} must be an array.", 2)
    result    = []
    positions = {}
    for index, raw in enumerate(value):
        item_name = f"{name}[{index}]"
        item      = require_mapping({"heading": raw} if isinstance(raw, str) else raw, item_name)
        reject_unknown_fields(item, item_name, {"heading", "gist"})
        heading = require_string(item.get("heading"), f"{item_name}.heading")
        key     = normalized_label(heading)
        if key in GENERIC_SECTION_LABELS: raise LiteratureError(f"{item_name}.heading must name a real article section.", 2)
        gist = require_string(item.get("gist") or "", f"{item_name}.gist", allow_empty=True)
        if key in positions:
            if gist and "gist" not in result[positions[key]]: result[positions[key]]["gist"] = gist
            continue
        entry = {"heading": heading}
        if gist: entry["gist"] = gist
        positions[key] = len(result)
        result.append(entry)

    return result


# Validated stored form of a digest; optional fields left empty are dropped
#   raw              : the digest as parsed JSON
#   check_references : check that values and facets name only datasets and methods of this digest; None checks a complete reading only
# A complete (full or visual) reading carries the overview, study types, and research questions; a targeted reading holds only what it adds,
# and may name records of the stored digest it extends, so ingest checks its references on the merged digest
def validate_digest(raw, *, check_references=None):

    # Top-level fields and schema version
    digest  = require_mapping(raw, "digest")
    missing = set(DIGEST_REQUIRED_FIELDS) - set(digest)
    if missing: raise LiteratureError(f"digest is missing required fields: {', '.join(sorted(missing))}.", 2)
    unknown = set(digest) - DIGEST_FIELDS
    if unknown: raise LiteratureError(f"digest has unsupported fields: {', '.join(sorted(unknown))}.", 2)
    if digest["schema_version"] != DIGEST_SCHEMA_VERSION: raise LiteratureError(f"digest.schema_version must be {DIGEST_SCHEMA_VERSION}; generate the skeleton with literature_db.py template.", 2)
    for field in DIGEST_LIST_FIELDS:
        if digest.get(field) is None: digest[field] = []

    # Reading status, which decides what the rest must hold
    reading  = require_mapping(digest["reading"], "digest.reading")
    status   = require_vocabulary(reading.get("status"), "digest.reading.status", READING_STATUSES)
    complete = status in {"full", "visual"}
    if check_references is None: check_references = complete

    # Language, overview, and keywords
    digest["language"] = require_string(digest["language"], "digest.language")
    if "overview" not in digest:
        if complete: raise LiteratureError("digest is missing required fields: overview.", 2)
        digest["overview"] = {}
    overview = require_mapping(digest["overview"], "digest.overview")
    reject_unknown_fields(overview, "digest.overview", {"tldr", "summary", "questions", "study_types"})
    for field in ("tldr", "summary"):
        if complete:
            overview[field] = require_string(overview.get(field), f"digest.overview.{field}")
        else:
            validate_optional_string_fields(overview, "digest.overview", (field,))
    overview["questions"] = string_list(overview.get("questions", []), "digest.overview.questions")
    optional_string_list(overview, "study_types", "digest.overview")
    for index, study_type in enumerate(overview.get("study_types", [])): require_vocabulary(study_type, f"digest.overview.study_types[{index}]", STUDY_TYPES)
    if complete and "study_types" not in overview: raise LiteratureError("digest.overview.study_types must name at least one study type.", 2)
    digest["overview"] = overview
    digest["keywords"] = string_list(digest["keywords"], "digest.keywords")

    # Entities, datasets, and methods; the names of the last two are what values and facets may reference
    digest["entities"] = validate_named_records(digest["entities"], "digest.entities", optional_fields=("type", "description"), list_fields=("aliases",))
    digest["datasets"] = validate_named_records(digest["datasets"], "digest.datasets", optional_fields=("type", "description", "cited_from"), list_fields=("identifiers",), locator=True)
    digest["methods"]  = validate_named_records(digest["methods"], "digest.methods", optional_fields=("description", "cited_from"), list_fields=("assumptions",), locator=True)
    for layer, vocabulary in (("entities", ENTITY_TYPES), ("datasets", DATASET_TYPES)):
        for index, record in enumerate(digest[layer]): require_vocabulary(record.get("type"), f"digest.{layer}[{index}].type", vocabulary)
    dataset_names = {record["name"].casefold() for record in digest["datasets"]} if check_references else None
    method_names  = {record["name"].casefold() for record in digest["methods"]} if check_references else None

    # Facets and their findings
    facets_raw = digest["facets"]
    if not isinstance(facets_raw, list) or not facets_raw: raise LiteratureError("digest.facets must contain at least one facet.", 2)
    facets     = []
    facet_keys = set()
    for facet_index, raw_facet in enumerate(facets_raw):
        facet_name = f"digest.facets[{facet_index}]"
        facet      = require_mapping(raw_facet, facet_name)
        reject_unknown_fields(facet, facet_name, {"key", "label", "summary", "aliases", "keywords", "methods", "findings"})
        key = require_string(facet.get("key"), f"{facet_name}.key").lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", key): raise LiteratureError(f"{facet_name}.key must be a lowercase slug up to 64 characters.", 2)
        if key in facet_keys: raise LiteratureError(f"duplicate facet key: {key}.", 2)
        facet_keys.add(key)
        facet["key"]     = key
        facet["label"]   = require_string(facet.get("label"), f"{facet_name}.label")
        facet["summary"] = require_string(facet.get("summary"), f"{facet_name}.summary")
        for field in ("aliases", "keywords", "methods"): optional_string_list(facet, field, facet_name)
        for index, method in enumerate(facet.get("methods", [])): require_reference(method, f"{facet_name}.methods[{index}]", method_names, "methods")
        findings_raw = facet.get("findings")
        if not isinstance(findings_raw, list) or not findings_raw: raise LiteratureError(f"{facet_name}.findings cannot be empty.", 2)
        findings = []
        for finding_index, raw_finding in enumerate(findings_raw):
            finding_name = f"{facet_name}.findings[{finding_index}]"
            finding      = require_mapping(raw_finding, finding_name)
            reject_unknown_fields(finding, finding_name, {"statement", "kind", "confidence", "locator", "quote", "quote_match", "values", "keywords", "cited_from", "compared_with"})
            finding["statement"]  = require_string(finding.get("statement"), f"{finding_name}.statement")
            finding["kind"]       = require_vocabulary(finding.get("kind"), f"{finding_name}.kind", FINDING_KINDS)
            finding["confidence"] = require_vocabulary(finding.get("confidence"), f"{finding_name}.confidence", CONFIDENCE_LEVELS)
            finding["locator"]    = validate_locator(finding.get("locator"), f"{finding_name}.locator")
            values                = validate_values(finding.get("values", []), f"{finding_name}.values", datasets=dataset_names, methods=method_names)
            if values:
                finding["values"] = values
            else:
                finding.pop("values", None)
            for field in ("keywords", "compared_with"): optional_string_list(finding, field, finding_name)
            validate_optional_string_fields(finding, finding_name, ("cited_from", "quote"))
            if "quote" in finding: finding["quote"] = " ".join(finding["quote"].split())
            findings.append(finding)
        facet["findings"] = findings
        facets.append(facet)
    digest["facets"] = facets

    # Limitations, assessment, and data products
    for field in ("global_limitations", "assessment"): digest[field] = string_list(digest[field], f"digest.{field}")
    products = validate_named_records(digest["data_products"], "digest.data_products", optional_fields=("type", "url", "availability", "locator"))
    for index, product in enumerate(products):
        product["type"] = product.get("type", "other")
        require_vocabulary(product["type"], f"digest.data_products[{index}].type", DATA_PRODUCT_TYPES)
    digest["data_products"] = products

    # Reading record: the sections read, and what a complete reading may not leave out
    reject_unknown_fields(reading, "digest.reading", {"status", "sections", "visual_page_ranges", "unread_sections", "notes"})
    reading["status"]   = status
    reading["sections"] = validate_section_entries(reading.get("sections", []), "digest.reading.sections")
    if not reading["sections"]: raise LiteratureError("digest.reading.sections must list the sections that were read.", 2)
    for field in ("visual_page_ranges", "unread_sections"): optional_string_list(reading, field, "digest.reading")
    validate_optional_string_fields(reading, "digest.reading", ("notes",))
    if status == "visual" and not reading.get("visual_page_ranges"): raise LiteratureError("digest.reading.visual_page_ranges cannot be empty for visual reading.", 2)
    if complete and reading.get("unread_sections"): raise LiteratureError("A complete full or visual digest cannot list unread sections.", 2)
    if complete and not overview["questions"]: raise LiteratureError("A complete full or visual digest requires at least one research question.", 2)
    digest["reading"] = reading

    return digest


# Stable reference <facet key>.<n> to the index-th (zero-based) finding of a facet; n counts from 1
def finding_id(facet_key, index):

    return f"{facet_key}.{index + 1}"


# (finding_id, facet, finding) for every finding of a digest, in stored order
def iter_findings(digest):

    for facet in digest.get("facets", []):
        for index, finding in enumerate(facet.get("findings", [])): yield finding_id(facet["key"], index), facet, finding


# ids joined with commas for a message: the first limit of them, then how many more there are
def listed_ids(ids, limit=MESSAGE_ID_LIMIT):

    shown = ", ".join(ids[:limit])

    return shown + (f", and {len(ids) - limit} more" if len(ids) > limit else "")


# Whether value contains a CJK ideograph
def contains_cjk(value):

    return bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", value))


# Rules for a newly authored digest beyond the structure of a stored one: it declares DIGEST_LANGUAGE and writes each prose
# field in Chinese, so the library reads in one language, and gives each read section a gist, so the stored record can
# stand in for those sections in later work
def require_authored_digest(digest):

    # Language of the prose fields
    if digest["language"] != DIGEST_LANGUAGE:
        raise LiteratureError(f"digest.language must be {DIGEST_LANGUAGE}; write the prose fields in Chinese and keep quotes, names, symbols, and units as the article prints them.", 2)
    prose  = [(f"overview.{field}", digest["overview"].get(field, "")) for field in ("tldr", "summary")]
    prose += [(f"overview.questions[{index}]", question) for index, question in enumerate(digest["overview"].get("questions", []))]
    for layer in ("datasets", "methods"): prose += [(f"{layer}[{index}].description", record.get("description", "")) for index, record in enumerate(digest[layer])]
    for index, facet in enumerate(digest["facets"]): prose.append((f"facets[{index}].summary", facet["summary"]))
    prose += [(f"finding {identifier}", finding["statement"]) for identifier, _facet, finding in iter_findings(digest)]
    prose += [(f"reading.sections[{index}].gist", section.get("gist", "")) for index, section in enumerate(digest["reading"]["sections"])]
    for field in ("global_limitations", "assessment"): prose += [(f"{field}[{index}]", text) for index, text in enumerate(digest[field])]
    foreign = [path for path, text in prose if text and not contains_cjk(text)]
    if foreign: raise LiteratureError("Write these digest fields in Chinese: " + listed_ids(foreign) + ".", 2)

    # A gist for every read section
    missing = [section["heading"] for section in digest["reading"]["sections"] if not section.get("gist")]
    if missing: raise LiteratureError("Summarize each read section in its gist, whatever the current question needs: " + listed_ids(missing) + ".", 2)


# Skeleton of a current digest for the template command; validation drops the optional fields left blank
def digest_template():

    return {
        "schema_version"     : DIGEST_SCHEMA_VERSION,
        "language"           : DIGEST_LANGUAGE,
        "overview"           : {"tldr": "", "summary": "", "questions": [""], "study_types": ["observational"]},
        "keywords"           : [],
        "entities"           : [{"name": "", "type": "source", "aliases": []}],
        "datasets"           : [{"name": "", "type": "observation", "description": "", "locator": {"section": ""}}],
        "methods"            : [{"name": "", "description": "", "assumptions": [], "locator": {"section": ""}}],
        "facets"             : [{"key": "topic-slug", "label": "", "summary": "", "findings": [{"statement": "", "kind": "measurement", "confidence": "high", "locator": {"section": ""}, "quote": "", "values": [{"name": "", "value": "", "uncertainty": "", "unit": "", "status": "measured"}], "cited_from": "", "compared_with": []}]}],
        "global_limitations" : [],
        "assessment"         : [],
        "data_products"      : [],
        "reading"            : {"status": "full", "sections": [{"heading": "1 Introduction", "gist": ""}, {"heading": "2 Observations", "gist": ""}], "notes": ""},
    }


# Searchable article characters, their original offsets, and the boundary positions inside a printed number.
# Comparisons and numeric marks retain their meaning across whitespace, ligature, and word-hyphenation differences.
def text_skeleton(text):

    text       = text.translate(NUMBER_DASHES)
    marks      = {match.start() for match in NUMBER_MARK_PATTERN.finditer(text)}  # offsets of the minus signs and decimal points kept
    characters = []
    offsets    = []
    for index, character in enumerate(text):
        if index in marks:
            pieces = "." if character == "." else "-"
        elif character in COMPARISON_SIGNS:
            pieces = character
        elif character.isascii():
            pieces = character.lower() if character.isalnum() else ""
        else:
            pieces = "".join(piece for piece in unicodedata.normalize("NFKC", "x" if character == "×" else character).casefold() if piece.isalnum())
        characters.append(pieces)
        offsets.extend([index] * len(pieces))

    # Offsets bridge extraction differences. A match boundary inside one printed number would change its value.
    inside_number = set()
    for number in QUOTE_NUMBER_PATTERN.finditer(text):
        start = bisect_left(offsets, number.start())
        end   = bisect_left(offsets, number.end())
        inside_number.update(range(start + 1, end))

    return "".join(characters), offsets, inside_number


# Span in the text of a quote, searched on the text's skeleton and offsets; an occurrence that begins or ends inside a
# number of the text, such as 1.23 of -1.23 or 12 of 120, is passed over for the next one. A quote of at least
# SPLIT_QUOTE_CHARS that does not match whole tries each half, the first checked only at its start and the second only
# at its end, since their other end is a cut of the quote
#   within : (start, end) span of the text to search first, before the whole text
#   return : (start, end, exact), exact False when only half of the quote matched; None when it is absent or too short
def locate_quote(skeleton, offsets, inside_number, quote, *, within=None):

    needle = text_skeleton(quote)[0]
    if len(needle) < MIN_QUOTE_ANCHOR_CHARS: return None
    pieces = [(needle, True, True)]  # (piece, whether it begins the quote, whether it ends it); only the whole quote does both
    if len(needle) >= SPLIT_QUOTE_CHARS:
        half = len(needle) // 2
        pieces.extend([(needle[:half], True, False), (needle[half:], False, True)])
    spans = [(bisect_left(offsets, within[0]), bisect_left(offsets, within[1]))] if within else []  # the span in skeleton positions
    spans.append((0, len(skeleton)))
    for piece, head, tail in pieces:
        for start, end in spans:
            position = skeleton.find(piece, start, end)
            while position >= 0 and ((head and position in inside_number) or (tail and position + len(piece) in inside_number)):
                position = skeleton.find(piece, position + 1, end)
            if position >= 0: return offsets[position], offsets[position + len(piece) - 1] + 1, head and tail

    return None


# Casefolded leading number of a heading, such as 2.3 or appendix b, or None
def heading_number(heading):

    match = HEADING_NUMBER_PATTERN.match(" ".join(heading.split()))

    return match.group(1).casefold() if match else None


# Normalized title of a heading without its leading number, such as observations for 2. Observations
def heading_title(heading):

    return HEADING_NUMBER_PATTERN.sub("", normalized_label(heading)).strip(" .:)")


# Section that one label names, or None; tried in turn as the exact heading, a section number (or its first subsection),
# part of a heading, and text containing a heading's title; a table, figure, or equation label names no section
def match_section_label(sections, label):

    key = normalized_label(label or "")
    if not key or SECTION_TEXT_LABEL_PATTERN.fullmatch(key): return None
    for section in sections:
        if normalized_label(section["heading"]) == key: return section
    bare   = SECTION_PREFIX_PATTERN.sub("", key).strip()
    number = heading_number(bare)
    if number and HEADING_NUMBER_PATTERN.fullmatch(bare):
        numbered = [(heading_number(section["heading"]) or "", section) for section in sections]
        for candidate, section in numbered:
            if candidate == number: return section
        for candidate, section in numbered:
            if candidate.startswith(number + "."): return section
        return None
    for section in sections:
        if bare and bare in normalized_label(section["heading"]): return section
    for section in sections:
        title = heading_title(section["heading"])
        if len(title) >= MIN_TITLE_MATCH_CHARS and title in bare: return section

    return None


# Section that a locator or user label such as 2.3, Sec. 4, or a heading names, or None; a compound label such as
# 2; Table 1 or III-IV resolves through its first part that names a section
def match_section(sections, label):

    found = match_section_label(sections, label)
    if found is not None or not label: return found
    for part in LOCATOR_PART_PATTERN.split(label):
        part   = SECTION_PREFIX_PATTERN.sub("", part.strip())
        ranged = LOCATOR_RANGE_PATTERN.match(part)
        for candidate in (part, ranged.group(1) if ranged else ""):
            if candidate and candidate != label:
                found = match_section_label(sections, candidate)
                if found is not None: return found

    return None


# Sections of the stored text as dicts of heading, start, end, line, and lines, from the manifest outline or inferred
# headings; the digest's read sections fill headings the outline missed
def article_sections(text, manifest=None, digest=None):

    read_headings = [section["heading"] for section in digest["reading"]["sections"]] if digest else []

    return fulltext.article_outline(text, manifest, reading_headings=read_headings)


# Section that holds offset, else the last section, or None without sections
def section_at(sections, offset):

    for section in sections:
        if section["start"] <= offset < section["end"]: return section

    return sections[-1] if sections else None


# Record the computed quote_match on every incoming finding, searching its named section first
#   sections : the article_sections of the text
#   return   : counts quoted and located, and the ids of the findings whose quote matches only in part or is unlocated
def quote_anchors(digest, text, sections):

    skeleton          = text_skeleton(text) if text is not None else None
    located           = 0
    quoted            = 0
    partial           = []
    unlocated         = []
    for identifier, _facet, finding in iter_findings(digest):
        finding["quote_match"] = "missing" if not finding.get("quote") else "unchecked"
        if not finding.get("quote") or skeleton is None: continue
        quoted += 1
        section = match_section(sections, finding.get("locator", {}).get("section"))
        hit     = locate_quote(*skeleton, finding["quote"], within=(section["start"], section["end"]) if section else None)
        if hit is None:
            finding["quote_match"] = "unlocated"
            unlocated.append(identifier)
        else:
            finding["quote_match"] = "exact" if hit[2] else "partial"
            located               += 1
            if not hit[2]: partial.append(identifier)

    return {"quoted": quoted, "located": located, "partial": partial, "unlocated": unlocated} if skeleton is not None else None


# The digest's section gists keyed by the start of the article section each heading matches; the first gist wins
def summaries_by_section(digest, sections):

    summaries = {}
    for entry in digest["reading"]["sections"]:
        section = match_section(sections, entry["heading"])
        if section is not None and entry.get("gist"): summaries.setdefault(section["start"], entry["gist"])

    return summaries


# Check the digest's section gists against the article's own sections
#   sections : the article_sections of the text
#   title    : article title, whose heading never needs a summary
#   return   : summarized (sections with a gist), thin (headings whose gist is short for the section), and for a targeted reading unread
# The sections a reading covers leave out the front matter before the abstract, the title, and the headings
# UNSUMMARIZED_HEADING_RE names. A full reading summarizes each of the others that has at least SUMMARIZED_SECTION_WORDS
# words, and leaving one out raises LiteratureError; a targeted reading lists as unread each one without a gist that has
# at least UNREAD_SECTION_WORDS words
def section_coverage(digest, text, sections, *, title=None):

    summaries    = summaries_by_section(digest, sections)
    status       = digest["reading"]["status"]
    names        = [heading_title(section["heading"]) for section in sections]
    body_start   = sections[names.index("abstract")]["start"] if "abstract" in names else 0
    title_key    = fulltext.heading_key(title or "")
    unsummarized = []  # sections a full reading must summarize
    unread       = []  # sections a targeted reading has not covered
    thin         = []
    for section, name in zip(sections, names):
        words   = fulltext.count_words(text[section["start"] : section["end"]])
        summary = summaries.get(section["start"])
        if summary is None:
            if UNSUMMARIZED_HEADING_RE.fullmatch(name) or section["start"] < body_start or fulltext.heading_key(section["heading"]) == title_key: continue
            if words >= SUMMARIZED_SECTION_WORDS: unsummarized.append(section["heading"])
            if words >= UNREAD_SECTION_WORDS: unread.append(section["heading"])
        elif len(summary) < min(MAX_REQUIRED_SUMMARY_CHARS, words // WORDS_PER_SUMMARY_CHAR):
            thin.append(section["heading"])
    if status == "full" and unsummarized:
        raise LiteratureError("A full reading summarizes every section of the article. Add these sections under their printed headings, each with its gist: " + listed_ids(unsummarized, len(unsummarized)) + ".", 2)
    coverage = {"summarized": len(summaries), "thin": thin}
    if status == "targeted": coverage["unread"] = unread

    return coverage


# Warnings for unquoted findings of a full reading, quotes not found in the text, and thin section gists; the reader fixes
# each one or confirms it is a false positive
#   anchors, coverage : the quote_anchors and section_coverage results, both None for a version without extracted text
def digest_warnings(digest, anchors, coverage):

    warnings = []
    unquoted = [identifier for identifier, _facet, finding in iter_findings(digest) if not finding.get("quote")]
    if digest["reading"]["status"] == "full" and unquoted:
        warnings.append({"path": "facets", "message": f"Add a short verbatim quote to {listed_ids(unquoted)} so passage can return the paragraph that states each result."})
    if anchors and anchors["unlocated"]:
        warnings.append({"path": "facets", "message": f"Quotes for {listed_ids(anchors['unlocated'])} do not occur in the article text; copy each one verbatim from the prepared text."})
    if coverage and coverage["thin"]:
        warnings.append({"path": "reading.sections", "message": f"The summaries of {listed_ids(coverage['thin'])} are short for those sections; state what each section says, in proportion to its length."})

    return warnings


# Union of two string lists in first-seen order, deduplicated as ordered_unique_casefolded_strings does
def merge_string_lists(current, incoming):

    return ordered_unique_casefolded_strings([*current, *incoming])


# Merge records matched by the casefolded value of key: an unmatched incoming record is appended, and a matched one
# unions its list fields into the stored record and fills the stored record's empty fields
def merge_record_lists(current, incoming, key):

    result    = [dict(item) for item in current]
    positions = {str(item.get(key, "")).strip().casefold(): index for index, item in enumerate(result) if str(item.get(key, "")).strip()}
    for item in incoming:
        record_key = str(item.get(key, "")).strip().casefold()
        if record_key and record_key in positions:
            old = result[positions[record_key]]
            for field, value in item.items():
                if isinstance(value, list):
                    old[field] = merge_string_lists(old.get(field, []), value)
                elif value and not old.get(field):
                    old[field] = value
        else:
            positions[record_key] = len(result)
            result.append(dict(item))

    return result


# What makes two findings the same: the casefolded statement and the locator
def finding_identity(finding):

    return str(finding.get("statement", "")).strip().casefold(), json_text(finding.get("locator", {}))


# Merge findings: an incoming finding replaces the stored one with the same finding_identity, and the others are appended
def merge_findings(current, incoming):

    result    = [dict(item) for item in current]
    positions = {finding_identity(item): index for index, item in enumerate(result)}
    for item in incoming:
        key = finding_identity(item)
        if key in positions:
            result[positions[key]] = dict(item)
        else:
            positions[key] = len(result)
            result.append(dict(item))

    return result


# Merge facets by key: a new key is appended; a stored facet takes the incoming label and summary when given, unions
# aliases, keywords, and methods, and merges findings
def merge_facets(current, incoming):

    result    = [dict(item) for item in current]
    positions = {item["key"]: index for index, item in enumerate(result)}
    for new_facet in incoming:
        key = new_facet["key"]
        if key not in positions:
            positions[key] = len(result)
            result.append(dict(new_facet))
            continue
        old = result[positions[key]]
        for field in ("label", "summary"):
            if new_facet.get(field): old[field] = new_facet[field]
        for field in ("aliases", "keywords", "methods"): old[field] = merge_string_lists(old.get(field, []), new_facet.get(field, []))
        old["findings"] = merge_findings(old["findings"], new_facet["findings"])

    return result


# Merge a new reading into the stored digest of the same article version; returns the merge, validated with references checked
# Lists are unioned, records and facets merged by name and key, read sections appended, and the higher reading status kept
def merge_digests(current, incoming):

    merged       = json.loads(json.dumps(current))
    targeted     = incoming["reading"]["status"] == "targeted"
    was_complete = merged["reading"]["status"] in {"full", "visual"}
    # The overview of a complete reading stands; later readings refine a partial one
    if not (targeted and was_complete):
        merged["language"] = incoming["language"]
        for field in ("tldr", "summary"):
            if incoming["overview"].get(field): merged["overview"][field] = incoming["overview"][field]
    for field in ("questions", "study_types"): merged["overview"][field] = merge_string_lists(merged["overview"].get(field, []), incoming["overview"].get(field, []))
    for field in ("keywords", "global_limitations", "assessment"): merged[field] = merge_string_lists(merged[field], incoming[field])
    for field in ("entities", "datasets", "methods", "data_products"): merged[field] = merge_record_lists(merged[field], incoming[field], "name")
    merged["facets"] = merge_facets(merged["facets"], incoming["facets"])
    reading          = merged["reading"]
    new_reading      = incoming["reading"]
    if READING_STATUS_RANK[new_reading["status"]] > READING_STATUS_RANK[reading["status"]]: reading["status"] = new_reading["status"]
    reading["visual_page_ranges"] = merge_string_lists(reading.get("visual_page_ranges", []), new_reading.get("visual_page_ranges", []))
    reading["sections"]           = [*reading["sections"], *new_reading["sections"]]
    if not was_complete: reading["unread_sections"] = new_reading.get("unread_sections", [])
    new_notes = new_reading.get("notes", "")
    if new_notes and new_notes not in reading.get("notes", ""): reading["notes"] = "\n".join(part for part in (reading.get("notes", ""), new_notes) if part)

    return validate_digest(merged, check_references=True)


# Casefolded comparison form of a bibcode, DOI, or arXiv ID (kind bibcode, doi, or arxiv) that is not blank; an arXiv ID
# drops its version suffix
def normalize_identifier(kind, value):

    if kind == "doi":
        normalized = fulltext.doi_from_value(value)
        if not normalized: raise LiteratureError(f"Invalid DOI: {value}", 2)
        return normalized.casefold()
    if kind == "arxiv":
        normalized = fulltext.arxiv_id_from_value(value)
        if not normalized: raise LiteratureError(f"Invalid arXiv identifier: {value}", 2)
        return fulltext.ARXIV_VERSION_RE.sub("", normalized).casefold()

    return value.strip().casefold()


# Append the (kind, display, normalized) alias of value to aliases unless it is blank or already listed
def add_alias(aliases, kind, value):

    if not isinstance(value, str) or not value.strip(): return
    normalized = normalize_identifier(kind, value)
    if any((item[0], item[2]) == (kind, normalized) for item in aliases): return
    display = value.strip()
    if kind == "arxiv": display = re.sub(r"^arxiv:\s*", "", display, flags=re.IGNORECASE)
    aliases.append((kind, display, normalized))


# Check that a manifest has a title and at least one identifier; returns the (kind, display, normalized) aliases of every
# bibcode, DOI, and arXiv ID it names, where an arXiv DOI adds its arXiv ID
def validate_paper_metadata(manifest):

    require_string(manifest.get("title"), "manifest.title")
    aliases = []
    add_alias(aliases, "bibcode", manifest.get("bibcode"))
    for bibcode in fulltext.list_value(manifest.get("alternate_bibcode")): add_alias(aliases, "bibcode", bibcode)
    for doi in fulltext.list_value(manifest.get("doi")):
        add_alias(aliases, "doi", doi)
        arxiv_doi = re.match(r"10\.48550/arxiv\.(.+)", doi, re.IGNORECASE)
        if arxiv_doi and fulltext.arxiv_id_from_value(arxiv_doi[1]): add_alias(aliases, "arxiv", arxiv_doi[1])
    for arxiv_id in fulltext.list_value(manifest.get("arxiv_ids")): add_alias(aliases, "arxiv", arxiv_id)
    input_type = manifest.get("input_type")
    if input_type in {"bibcode", "doi", "arxiv"}: add_alias(aliases, input_type, manifest.get("normalized_identifier"))
    if not aliases: raise LiteratureError("Manifest contains no usable bibcode, DOI, or arXiv ID.", 2)

    return aliases


# Key of a new paper row from its aliases (validate_paper_metadata returns at least one): kind:normalized of the first
# bibcode, else of a DOI (one outside arXiv first), else of an arXiv ID
def canonical_key(aliases):

    for preferred in ("bibcode", "doi", "arxiv"):
        matches = [item for item in aliases if item[0] == preferred]
        if preferred == "doi":
            non_arxiv = [item for item in matches if not item[2].startswith(fulltext.ARXIV_DOI_PREFIX)]
            matches   = non_arxiv or matches
        if matches: return f"{preferred}:{matches[0][2]}"


# The one manifest of a fulltext.py payload: the payload itself, or the result of a multi-result wrapper whose input,
# normalized identifier, or bibcode is identifier
def select_manifest_result(payload, identifier):

    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        results = [item for item in payload["results"] if isinstance(item, dict)]
        if identifier:
            matches = [item for item in results if identifier in {item.get("input"), item.get("normalized_identifier"), item.get("bibcode")}]
            if len(matches) != 1: raise LiteratureError(f"Unable to select exactly one manifest result for {identifier}.", 2)
            return dict(matches[0])
        if len(results) != 1: raise LiteratureError("A multi-result manifest requires --identifier.", 2)
        return dict(results[0])

    return require_mapping(payload, "manifest")


# Version kind of the selected candidate of a manifest that validate_ingest_manifest checked, such as published or
# preprint, or unknown
def manifest_version_kind(manifest):

    return str(manifest["selected"]["candidate"].get("version") or "unknown")


# Check that a digest's visual page ranges cover every page of the selected document, whose page count must be known
def validate_visual_coverage(selected, digest):

    pages = (selected.get("statistics") or {}).get("pages")
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 1: raise LiteratureError("Visual completeness requires a verified positive page count.", 2)
    covered = set()
    for value in digest["reading"].get("visual_page_ranges", []):
        page_range = fulltext.parse_page_range(value)
        if page_range is None: raise LiteratureError("Visual page ranges must contain positive page numbers or ascending ranges.", 2)
        first, last = page_range
        if last > pages: raise LiteratureError("Visual page ranges exceed the verified document bounds.", 2)
        covered.update(range(first, last + 1))
    if len(covered) != pages: raise LiteratureError("Visual reading must cover every page of the document.", 2)


# Check a manifest's files against its hashes and the digest's reading status
#   fulltext             : the content hash is the canonical-text hash of the extracted text; the reading is full or targeted
#   needs_visual_reading : the content hash is the artifact hash; ingest_record checks the page coverage of the digest to store
#   return               : the checked files, hashed and read once for the whole ingest: artifact_path and its sha256,
#                          text_path, text_sha256, and text (all None without extracted text), and the content_sha256 of the
#                          article version
def validate_ingest_manifest(manifest, digest):

    # Manifest status, selected files, and the candidate whose fields name the version kind and source
    status = manifest.get("status")
    if status not in {"fulltext", "needs_visual_reading"}: raise LiteratureError("A digest requires a fulltext or needs_visual_reading manifest.", 2)
    selected = require_mapping(manifest.get("selected"), "manifest.selected")
    require_mapping(selected.get("candidate"), "manifest.selected.candidate")

    # Artifact hash
    artifact = Path(require_string(selected.get("artifact_path"), "artifact_path"))
    if not artifact.is_file(): raise LiteratureError(f"Selected artifact does not exist: {artifact}", 2)
    expected_hash = require_string(selected.get("sha256"), "selected.sha256")
    artifact_hash = fulltext.sha256_file(artifact)
    if artifact_hash != expected_hash: raise LiteratureError("Selected artifact hash does not match its full-text manifest.", 2)

    # Extracted text, which a fulltext manifest requires and a visual one may carry
    text_path = Path(str(selected["text_path"])) if selected.get("text_path") else None
    if status == "fulltext" and text_path is None: raise LiteratureError("A fulltext manifest requires an existing text_path.", 2)
    text_hash = text = None
    if text_path is not None:
        if not text_path.is_file(): raise LiteratureError(f"Selected text does not exist: {text_path}", 2)
        text_hash = fulltext.sha256_file(text_path)
        text      = text_path.read_text(encoding="utf-8", errors="replace")

    # Content identity and the reading status it allows
    if status == "fulltext":
        if selected.get("text_sha256") and text_hash != selected["text_sha256"]: raise LiteratureError("Selected text hash does not match its full-text manifest.", 2)
        content_hash = fulltext.canonical_text_sha256(text)
        if selected.get("content_sha256") and content_hash != selected["content_sha256"]: raise LiteratureError("Selected content hash does not match its full-text manifest.", 2)
        if digest["reading"]["status"] == "visual": raise LiteratureError("A text-bearing fulltext manifest cannot use visual-only reading status.", 2)
    else:
        if digest["reading"]["status"] == "full": raise LiteratureError("A needs_visual_reading manifest takes a visual digest; a full reading needs extracted text.", 2)
        content_hash = artifact_hash
        if selected.get("content_sha256") and selected["content_sha256"] != artifact_hash: raise LiteratureError("A visual-reading manifest must use the raw artifact hash as its content identity.", 2)

    return {"artifact_path": artifact, "sha256": artifact_hash, "text_path": text_path, "text_sha256": text_hash, "text": text, "content_sha256": content_hash}


# Copy source to destination through a temporary name; a destination that holds the content is kept, and a damaged one is replaced
#   sha256 : hash of the source, which the caller has checked
def atomic_copy(source, destination, sha256):

    if destination.is_file() and fulltext.sha256_file(destination) == sha256: return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
    finally:
        if temporary.exists(): temporary.unlink()


# Copy the artifact and text that validate_ingest_manifest checked into objects/<hash[:2]>/<artifact hash>/ and write the
# stored manifest there
#   checked : the validate_ingest_manifest result, whose hashes name the copies
#   return  : the stored paths and hashes: artifact_path, text_path, manifest_path, sha256, text_sha256, and content_sha256
def store_objects(library_dir, manifest, checked):

    # Artifact
    selected      = manifest["selected"]
    artifact_hash = checked["sha256"]
    object_dir    = library_dir / "objects" / artifact_hash[:2] / artifact_hash
    output_format = str(selected.get("actual_format") or "artifact").lower()
    if output_format not in {"pdf", "html"}: output_format = "artifact"
    artifact_destination = object_dir / f"article.{output_format}"
    atomic_copy(checked["artifact_path"], artifact_destination, artifact_hash)
    artifact_path = str(artifact_destination.resolve())

    # Extracted text, named by its own hash
    text_hash = checked["text_sha256"]
    text_path = None
    if text_hash is not None:
        text_destination = object_dir / f"article-{text_hash}.txt"
        atomic_copy(checked["text_path"], text_destination, text_hash)
        text_path = str(text_destination.resolve())

    # Stored manifest, named by the source and content it describes; selected points at the stored copies
    content_hash                     = checked["content_sha256"]
    manifest_identity                = stable_digest({"source": selected.get("candidate"), "final_url": selected.get("final_url"), "content_sha256": content_hash, "text_sha256": text_hash, "status": manifest.get("status")})
    manifest_destination             = object_dir / f"manifest-{manifest_identity}.json"
    manifest_path                    = str(manifest_destination.resolve())
    stored_manifest                  = dict(manifest)
    stored_manifest["selected"]      = {**selected, "artifact_path": artifact_path, "text_path": text_path, "text_sha256": text_hash, "content_sha256": content_hash}
    stored_manifest["manifest_path"] = manifest_path
    fulltext.write_json_file(manifest_destination, stored_manifest)

    return {"artifact_path": artifact_path, "text_path": text_path, "manifest_path": manifest_path, "sha256": artifact_hash, "text_sha256": text_hash, "content_sha256": content_hash}


# Ids of the stored papers that any of the aliases names
def paper_ids_for_aliases(connection, aliases):

    paper_ids = set()
    for kind, _display, normalized in aliases:
        row = connection.execute("SELECT paper_id FROM identifiers WHERE kind = ? AND normalized_value = ?", (kind, normalized)).fetchone()
        if row: paper_ids.add(int(row["paper_id"]))

    return paper_ids


# Digest row of an article version, or None
def stored_digest_row(connection, version_id):

    return connection.execute("SELECT * FROM digests WHERE version_id = ?", (version_id,)).fetchone()


# Refuse to merge two copies of one article version automatically when both have a stored digest and the digests differ
def require_compatible_stored_digests(target, source):

    if target is not None and source is not None:
        if json.loads(source["digest_json"]) != json.loads(target["digest_json"]):
            raise LiteratureError(f"Automatic paper merge found different stored digests for duplicate full-text versions {source['version_id']} and {target['version_id']}. Reconcile both stored digests explicitly before retrying.", 2)


# Combine paper rows that one SciX manifest identifies as the same work, such as a preprint captured before its publication
# was indexed and the published record; runs inside the caller's transaction and returns the surviving paper id
#   paper_ids : the set of ids of the papers to combine
# The survivor, the first paper with stored versions, then a published record, then the lowest id, keeps the read versions;
# the first published record supplies the bibliographic fields
def merge_papers(connection, paper_ids):

    rows              = [connection.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone() for paper_id in sorted(paper_ids)]
    has_versions      = {row["id"]: connection.execute("SELECT 1 FROM versions WHERE paper_id = ? LIMIT 1", (row["id"],)).fetchone() is not None for row in rows}
    survivor, *others = sorted(rows, key=lambda row: (not has_versions[row["id"]], row["doctype"] == "eprint", row["id"]))
    published         = next((row for row in rows if row["doctype"] != "eprint"), survivor)
    target            = survivor["id"]
    metadata          = json.loads(survivor["metadata_json"])
    for row in others:
        source = row["id"]

        # Metadata: lists are unioned; the published record's values win, and the others fill gaps
        for field, value in json.loads(row["metadata_json"]).items():
            if isinstance(value, list):
                metadata[field] = ordered_unique_casefolded_strings([*fulltext.list_value(metadata.get(field)), *value])
            elif source == published["id"] or metadata.get(field) is None:
                metadata[field] = value if value is not None else metadata.get(field)

        # Identifiers and versions; a version the survivor already holds gives that copy its digest (when the copy has none
        # and the two do not differ), artifacts, and arXiv labels, and is deleted
        connection.execute("UPDATE identifiers SET paper_id = ? WHERE paper_id = ?", (target, source))
        for version in connection.execute("SELECT id, version_kind, content_sha256 FROM versions WHERE paper_id = ?", (source,)).fetchall():
            duplicate = connection.execute("SELECT id FROM versions WHERE paper_id = ? AND version_kind = ? AND content_sha256 = ?", (target, version["version_kind"], version["content_sha256"])).fetchone()
            if duplicate is None:
                connection.execute("UPDATE versions SET paper_id = ? WHERE id = ?", (target, version["id"]))
                continue
            kept_digest   = stored_digest_row(connection, duplicate["id"])
            source_digest = stored_digest_row(connection, version["id"])
            require_compatible_stored_digests(kept_digest, source_digest)
            if source_digest is not None and kept_digest is None: connection.execute("UPDATE digests SET version_id = ? WHERE id = ?", (duplicate["id"], source_digest["id"]))
            connection.execute("UPDATE OR IGNORE artifacts SET version_id = ? WHERE version_id = ?", (duplicate["id"], version["id"]))
            connection.execute("INSERT OR IGNORE INTO version_labels(version_id, arxiv_id) SELECT ?, arxiv_id FROM version_labels WHERE version_id = ?", (duplicate["id"], version["id"]))
            connection.execute("DELETE FROM search_documents WHERE version_id = ?", (version["id"],))
            connection.execute("DELETE FROM versions WHERE id = ?", (version["id"],))

        # Search documents, search hits, and briefs; a brief of the same source snapshot merges into the survivor's
        connection.execute("UPDATE search_documents SET paper_id = ? WHERE paper_id = ?", (target, source))
        connection.execute("UPDATE OR IGNORE search_hits SET paper_id = ? WHERE paper_id = ?", (target, source))
        connection.execute("DELETE FROM search_hits WHERE paper_id = ?", (source,))
        for brief in connection.execute("SELECT * FROM briefs WHERE paper_id = ?", (source,)).fetchall():
            kept = connection.execute("SELECT * FROM briefs WHERE paper_id = ? AND source_hash = ?", (target, brief["source_hash"])).fetchone()
            if kept is None:
                connection.execute("UPDATE briefs SET paper_id = ? WHERE id = ?", (target, brief["id"]))
                continue
            connection.execute("UPDATE search_hits SET brief_id = ? WHERE brief_id = ?", (kept["id"], brief["id"]))
            connection.execute("DELETE FROM briefs WHERE id = ?", (brief["id"],))

        # Organization, notes, and the cached citation, which moves over when it cites the published bibcode
        for table, column in (("paper_collections", "collection_path"), ("paper_tags", "tag"), ("paper_roles", "role")):
            connection.execute(f"INSERT OR IGNORE INTO {table}(paper_id, {column}) SELECT ?, {column} FROM {table} WHERE paper_id = ?", (target, source))
        connection.execute("UPDATE OR IGNORE paper_notes SET paper_id = ? WHERE paper_id = ?", (target, source))
        citation = connection.execute("SELECT citekey FROM citations WHERE paper_id = ?", (source,)).fetchone()
        if citation and citation["citekey"] == published["bibcode"]:
            connection.execute("DELETE FROM citations WHERE paper_id = ?", (target,))
            connection.execute("UPDATE citations SET paper_id = ? WHERE paper_id = ?", (target, source))
        connection.execute("DELETE FROM papers WHERE id = ?", (source,))

    # The survivor takes the published record's bibliographic fields, falling back on its own
    connection.execute(
        """
        UPDATE papers
        SET bibcode = ?, title = ?, authors_json = ?, abstract = ?, year = ?,
            pub = ?, doctype = ?, metadata_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            published["bibcode"] or survivor["bibcode"],
            published["title"],
            published["authors_json"],
            published["abstract"] if str(published["abstract"] or "").strip() else survivor["abstract"],
            published["year"] if published["year"] is not None else survivor["year"],
            published["pub"] or survivor["pub"],
            published["doctype"] or survivor["doctype"],
            json_text(metadata),
            fulltext.utc_now(),
            target,
        ),
    )

    return target


# Ids of the stored papers the aliases name, merged into one paper when they name several; runs inside the caller's transaction
def resolve_paper_identity(connection, aliases):

    matches = paper_ids_for_aliases(connection, aliases)
    if len(matches) > 1: matches = {merge_papers(connection, matches)}

    return matches


# Searchable text of records: the string and number fields of each record in key order, one per line, nested ones expanded
def join_record_text(records):

    parts = []
    for record in records:
        for key in sorted(record):
            value = record[key]
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                parts.append(str(value))
            elif isinstance(value, list):
                parts.extend(join_record_text([item]) if isinstance(item, dict) else str(item) for item in value)
            elif isinstance(value, dict):
                parts.append(join_record_text([value]))

    return "\n".join(parts)


# Names of a facet: its key, label, aliases, and keywords; the search document's topics, and part of the text that topics,
# search results, and evidence rows match against a facet
def facet_names(facet):

    return [facet["key"], facet["label"], *facet.get("aliases", []), *facet.get("keywords", [])]


# [{kind, value}] of a paper's identifiers, ordered by kind and value
def paper_aliases(connection, paper_id):

    rows = connection.execute("SELECT kind, value FROM identifiers WHERE paper_id = ? ORDER BY kind, value", (paper_id,)).fetchall()

    return [{"kind": row["kind"], "value": row["value"]} for row in rows]


# What a paper gives the search document of each of its digested versions: paper_id, title, authors, abstract, and
# identifiers as SEARCH_COLUMNS strings, and uat, its SciX subject terms, which join the topics; fetched once per paper
def paper_search_fields(connection, paper_id):

    paper = connection.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()

    return {
        "paper_id"    : str(paper_id),
        "title"       : str(paper["title"]),
        "authors"     : "\n".join(json.loads(paper["authors_json"])),
        "abstract"    : str(paper["abstract"] or ""),
        "identifiers" : "\n".join(f"{alias['kind']}:{alias['value']}" for alias in paper_aliases(connection, paper_id)),
        "uat"         : json.loads(paper["metadata_json"]).get("uat", []),
    }


# Search document of one digested version: the SEARCH_COLUMNS values as strings, from the paper_search_fields of its paper,
# the digest, and the text
def build_search_document(paper, version_id, digest_id, digest, full_text_value):

    topics        = [*digest["keywords"], *paper["uat"]]
    facet_parts   = []
    finding_parts = []
    limitations   = [*digest["global_limitations"], *digest.get("assessment", [])]
    for facet in digest["facets"]:
        topics.extend(facet_names(facet))
        facet_parts.extend([facet["label"], facet["summary"], *facet.get("methods", [])])
        for finding in facet["findings"]:
            finding_parts.append(finding["statement"])
            finding_parts.append(join_record_text(finding.get("values", [])))
            finding_parts.extend(finding.get("keywords", []))
            finding_parts.append(finding.get("cited_from", ""))
            finding_parts.extend(finding.get("compared_with", []))
    facet_parts.extend(section["gist"] for section in digest["reading"]["sections"] if "gist" in section)
    overview = digest["overview"]

    return {
        "paper_id"    : paper["paper_id"],
        "version_id"  : str(version_id),
        "digest_id"   : str(digest_id),
        "title"       : paper["title"],
        "authors"     : paper["authors"],
        "abstract"    : paper["abstract"],
        "identifiers" : paper["identifiers"],
        "entities"    : join_record_text(digest["entities"]),
        "topics"      : "\n".join(ordered_unique_casefolded_strings(topics)),
        "overview"    : "\n".join([overview["tldr"], overview["summary"], *overview["questions"]]),
        "facets"      : "\n".join(facet_parts),
        "findings"    : "\n".join(finding_parts),
        "methods"     : "\n".join([join_record_text(digest["methods"]), join_record_text(digest["datasets"])]),
        "limitations" : "\n".join(ordered_unique_casefolded_strings(limitations)),
        "full_text"   : full_text_value,
    }


# Text of a stored text file, or "" when the version has none or the file is missing
def stored_text(path_value):

    path = Path(path_value) if path_value else None

    return path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else ""


# Rebuild the search document of one digested version as the only one of that version
#   paper : the paper_search_fields of its paper
#   row   : version_id, text_path, digest_id, and digest_json of the version
def index_version(connection, paper, row):

    document     = build_search_document(paper, int(row["version_id"]), int(row["digest_id"]), json.loads(row["digest_json"]), stored_text(row["text_path"]))
    placeholders = ", ".join("?" for _ in SEARCH_COLUMNS)
    connection.execute("DELETE FROM search_documents WHERE version_id = ?", (row["version_id"],))
    connection.execute(f"INSERT INTO search_documents({', '.join(SEARCH_COLUMNS)}, updated_at) VALUES ({placeholders}, ?)", (*(document[column] for column in SEARCH_COLUMNS), fulltext.utc_now()))


# Rebuild the search documents of every digested version of a paper; returns how many there are
def reindex_paper_documents(connection, paper_id):

    rows = connection.execute(
        """
        SELECT v.id AS version_id, v.text_path, d.id AS digest_id, d.digest_json
        FROM versions v
        JOIN digests d ON d.version_id = v.id
        WHERE v.paper_id = ?
        ORDER BY v.id
        """,
        (paper_id,),
    ).fetchall()
    if not rows: return 0  # a paper known only from a search has no digested version
    paper = paper_search_fields(connection, paper_id)
    for row in rows: index_version(connection, paper, row)

    return len(rows)


# Whether a record's doctype, bibcode, or journal marks it as an arXiv preprint
def is_preprint(doctype, bibcode, pub):

    return doctype == "eprint" or "arxiv" in str(bibcode or "").casefold() or str(pub or "").casefold() in {"arxiv", "arxiv e-prints"}


# Insert or update the paper the aliases name, merging the papers they name together, and add its identifiers; returns its id
#   manifest, aliases : a manifest and the aliases validate_paper_metadata returned for it
#   refresh_metadata  : the manifest is current SciX metadata (capture, enrich) that replaces the fields of a stored paper with
#                       the same or no bibcode; otherwise, as in an ingest that may reuse an older artifact manifest, it replaces
#                       stored fields only when it upgrades a preprint to its publication
def upsert_paper(connection, manifest, aliases, *, refresh_metadata=False):

    # Incoming fields from the manifest
    matches  = resolve_paper_identity(connection, aliases)
    now      = fulltext.utc_now()
    title    = manifest["title"].strip()
    authors  = [str(author) for author in manifest.get("author")] if isinstance(manifest.get("author"), list) else []
    abstract = str(manifest.get("abstract") or "")
    bibcode  = str(manifest.get("bibcode") or "").strip() or None
    year     = int(manifest["year"]) if manifest.get("year") is not None else None
    metadata = {
        "property"       : ordered_unique_casefolded_strings(fulltext.list_value(manifest.get("property"))),
        "doi"            : ordered_unique_casefolded_strings(fulltext.list_value(manifest.get("doi"))),
        "arxiv_ids"      : ordered_unique_casefolded_strings(fulltext.list_value(manifest.get("arxiv_ids"))),
        "citation_count" : manifest.get("citation_count"),
        "read_count"     : manifest.get("read_count"),
        **{field: ordered_unique_casefolded_strings(fulltext.list_value(manifest.get(field))) for field in ("uat", "has")},
        **{field: manifest.get(field) for field in ("volume", "issue", "page", "eid", "pubdate")},
    }

    # A stored paper chooses between its stored and the incoming value of each field; a new paper takes the incoming ones
    if matches:
        paper_id          = matches.pop()
        existing          = connection.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        existing_authors  = json.loads(existing["authors_json"])
        existing_metadata = json.loads(existing["metadata_json"])
        # SciX lists a replaced bibcode, such as a preprint or .tmp. record, among the alternates of the current record
        superseded        = bibcode is not None and existing["bibcode"] not in (None, bibcode) and existing["bibcode"] in fulltext.list_value(manifest.get("alternate_bibcode"))
        existing_preprint = is_preprint(existing["doctype"], existing["bibcode"], existing["pub"])
        incoming_preprint = is_preprint(manifest.get("doctype"), bibcode, manifest.get("pub"))
        upgrade           = superseded or (existing_preprint and manifest.get("doctype") == "article" and not incoming_preprint and bool(bibcode or manifest.get("pub")))
        # Capture and enrich refresh the current source; ingest can reuse an older artifact manifest, whose bibliographic fields stay historical
        preserve_publication = incoming_preprint and not existing_preprint and existing["doctype"] == "article" and bool(existing["bibcode"] or existing["pub"])
        prefer_incoming      = not preserve_publication and (upgrade or (refresh_metadata and (not existing["bibcode"] or existing["bibcode"] == bibcode)))
        # A publication awaiting indexing keeps its preprint bibcode as an alias
        bibcode  = existing["bibcode"] if preserve_publication else bibcode if upgrade else str(existing["bibcode"] or "").strip() or bibcode
        title    = title if prefer_incoming else str(existing["title"] or "").strip() or title
        authors  = (authors or existing_authors) if prefer_incoming else existing_authors or authors
        abstract = (abstract or existing["abstract"]) if prefer_incoming else str(existing["abstract"] or "").strip() or abstract
        year     = year if prefer_incoming and year is not None else existing["year"] if existing["year"] is not None else year
        pub      = (manifest.get("pub") or existing["pub"]) if prefer_incoming else str(existing["pub"] or "").strip() or manifest.get("pub")
        doctype  = (manifest.get("doctype") or existing["doctype"]) if prefer_incoming else str(existing["doctype"] or "").strip() or manifest.get("doctype")
        for field in ("doi", "arxiv_ids"): metadata[field] = ordered_unique_casefolded_strings([*fulltext.list_value(existing_metadata.get(field)), *metadata[field]])
        metadata["property"] = metadata["property"] or existing_metadata.get("property", []) if prefer_incoming else existing_metadata.get("property") or metadata["property"]
        for field in ("citation_count", "read_count"):
            if metadata[field] is None: metadata[field] = existing_metadata.get(field)
        for field in ("uat", "has"): metadata[field] = metadata[field] or existing_metadata.get(field, [])
        for field in ("volume", "issue", "page", "eid", "pubdate"):
            metadata[field] = metadata[field] or existing_metadata.get(field) if prefer_incoming else existing_metadata.get(field) or metadata[field]
        # The cached citation is dropped when a field it prints changes
        cited_fields_changed = (bibcode, title, authors, year, pub, doctype) != (existing["bibcode"], existing["title"], existing_authors, existing["year"], existing["pub"], existing["doctype"]) or any(metadata[field] != existing_metadata.get(field) for field in ("doi", "arxiv_ids", "volume", "issue", "page", "eid"))
        if cited_fields_changed: connection.execute("DELETE FROM citations WHERE paper_id = ?", (paper_id,))
        connection.execute(
            """
            UPDATE papers
            SET bibcode = ?, title = ?, authors_json = ?,
                abstract = ?, year = ?, pub = ?, doctype = ?,
                metadata_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (bibcode, title, json_text(authors), abstract, year, pub, doctype, json_text(metadata), now, paper_id),
        )
    else:
        cursor = connection.execute(
            """
            INSERT INTO papers(
                canonical_key, bibcode, title, authors_json, abstract, year,
                pub, doctype, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (canonical_key(aliases), bibcode, title, json_text(authors), abstract, year, manifest.get("pub"), manifest.get("doctype"), json_text(metadata), now, now),
        )
        paper_id = int(cursor.lastrowid)

    # Identifiers the paper does not hold yet
    connection.executemany(
        """
        INSERT INTO identifiers(paper_id, kind, value, normalized_value)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(kind, normalized_value) DO NOTHING
        """,
        [(paper_id, kind, display, normalized) for kind, display, normalized in aliases],
    )

    return paper_id


# Insert or update the version row of the stored objects (one per paper, version kind, and content hash) and record the
# artifact under it; returns (version_id, version_created)
def upsert_version(connection, paper_id, manifest, stored):

    # The version row, updated when the paper already holds this version kind and content
    selected     = manifest["selected"]
    candidate    = selected["candidate"]
    version_kind = manifest_version_kind(manifest)
    existing     = connection.execute("SELECT id FROM versions WHERE paper_id = ? AND version_kind = ? AND content_sha256 = ?", (paper_id, version_kind, stored["content_sha256"])).fetchone()
    statistics   = selected.get("statistics") or {}
    source       = candidate.get("source") or "unknown"
    file_format  = selected.get("actual_format") or candidate.get("format") or "unknown"
    retrieved_at = selected.get("retrieved_at") or manifest.get("created_at")
    paths        = (stored["artifact_path"], stored["text_path"], stored["manifest_path"])
    if existing is not None:
        version_id = int(existing["id"])
        connection.execute(
            """
            UPDATE versions
            SET sha256 = ?, text_sha256 = ?, source = ?, format = ?,
                final_url = ?, artifact_path = ?, text_path = ?, manifest_path = ?,
                retrieved_at = ?, word_count = ?, page_count = ?, status = ?
            WHERE id = ?
            """,
            (stored["sha256"], stored["text_sha256"], source, file_format, selected.get("final_url"), *paths, retrieved_at, statistics.get("words"), statistics.get("pages"), manifest.get("status"), version_id),
        )
        version_created = False
    else:
        cursor = connection.execute(
            """
            INSERT INTO versions(
                paper_id, sha256, text_sha256, content_sha256, source,
                version_kind, format, final_url, artifact_path, text_path,
                manifest_path, retrieved_at, word_count, page_count, status,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (paper_id, stored["sha256"], stored["text_sha256"], stored["content_sha256"], source, version_kind, file_format, selected.get("final_url"), *paths, retrieved_at, statistics.get("words"), statistics.get("pages"), manifest.get("status"), fulltext.utc_now()),
        )
        version_id      = int(cursor.lastrowid)
        version_created = True

    # The artifact, one row per artifact hash of the version
    connection.execute(
        """
        INSERT INTO artifacts(
            version_id, sha256, text_sha256, source, format, final_url,
            artifact_path, text_path, manifest_path, retrieved_at, status,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(version_id, sha256) DO UPDATE SET
            text_sha256 = excluded.text_sha256,
            source = excluded.source,
            format = excluded.format,
            final_url = excluded.final_url,
            artifact_path = excluded.artifact_path,
            text_path = excluded.text_path,
            manifest_path = excluded.manifest_path,
            retrieved_at = excluded.retrieved_at,
            status = excluded.status
        """,
        (version_id, stored["sha256"], stored["text_sha256"], source, file_format, selected.get("final_url"), *paths, retrieved_at, manifest.get("status"), fulltext.utc_now()),
    )
    library_catalog.record_version_label(connection, version_id, manifest)

    return version_id, version_created


# Store digest for an article version, leaving a stored digest with the same hash as it is; returns (digest_id, changed, created)
def insert_digest(connection, version_id, digest):

    digest_hash   = stable_digest(digest)
    stored_digest = stored_digest_row(connection, version_id)
    if stored_digest and stored_digest["digest_hash"] == digest_hash: return int(stored_digest["id"]), False, False
    values = (digest["reading"]["status"], digest_hash, json_text(digest), fulltext.utc_now())
    if stored_digest:
        connection.execute("UPDATE digests SET reading_status = ?, digest_hash = ?, digest_json = ?, updated_at = ? WHERE id = ?", (*values, stored_digest["id"]))
        return int(stored_digest["id"]), True, False
    cursor = connection.execute("INSERT INTO digests(version_id, reading_status, digest_hash, digest_json, updated_at) VALUES (?, ?, ?, ?, ?)", (version_id, *values))

    return int(cursor.lastrowid), True, True


# The digest to store for an article version, checked against the stored readings of the papers in paper_ids
#   merge          : add the digest to a stored digest of the version (a targeted digest always merges)
#   replace_digest : replace the stored digest of the version with this complete one
#   return         : the incoming digest, or its merge with the stored one
def prepare_ingest_digest(connection, paper_ids, version_kind, content_sha256, digest, *, merge, replace_digest):

    # Stored readings by (version kind, content hash); papers about to merge must not hold different digests of one version
    readings = {}
    for paper_id in sorted(paper_ids):
        for row in connection.execute("SELECT d.*, v.version_kind, v.content_sha256 FROM versions v JOIN digests d ON d.version_id = v.id WHERE v.paper_id = ?", (paper_id,)):
            key = (row["version_kind"], row["content_sha256"])
            require_compatible_stored_digests(readings.get(key), row)
            readings[key] = row
    stored = readings.get((version_kind, content_sha256))

    # A first digest stands alone: a targeted one must resolve its own references, which validation checked for a complete one
    if stored is None:
        if not (digest["overview"].get("tldr") and digest["overview"].get("summary")): raise LiteratureError("The first digest of an article version needs overview.tldr and overview.summary.", 2)
        if digest["reading"]["status"] == "targeted": validate_digest(digest, check_references=True)

    # Replacement of a stored digest, a merge into it, or an identical repeat
    if replace_digest:
        if digest["reading"]["status"] not in {"full", "visual"}: raise LiteratureError("--replace-digest requires a complete full or whole-document visual digest.", 2)
        if stored is None: raise LiteratureError("--replace-digest requires an existing stored digest for this exact article version.", 2)
    elif stored is not None:
        stored_payload = json.loads(stored["digest_json"])
        # A targeted digest holds only what one reading adds, so it always merges
        if merge or digest["reading"]["status"] == "targeted": return merge_digests(stored_payload, digest)
        if stable_digest(stored_payload) != stable_digest(digest):
            raise LiteratureError("This article version already has a different digest. Use --merge to add this one to it, or --replace-digest for an approved complete replacement.", 2)

    return digest


# Check a digest against its article and the stored readings, then store the objects, paper, version, and digest; returns the report
#   digest                : a digest validate_digest returned
#   merge, replace_digest : how the digest joins a stored digest of the same version, as in prepare_ingest_digest
#   accept_warnings       : store the digest although digest_warnings reports warnings, which otherwise raise LiteratureError
def ingest_record(connection, library_dir, manifest, digest, *, merge, replace_digest=False, accept_warnings=False):

    # 1. Check the manifest and its files before anything is copied
    aliases      = validate_paper_metadata(manifest)
    checked      = validate_ingest_manifest(manifest, digest)
    version_kind = manifest_version_kind(manifest)

    # 2. Compute quote matches before comparing or merging the incoming digest with a stored reading
    sections     = []
    coverage     = None
    article_text = checked["text"]
    if article_text is not None:
        sections = article_sections(article_text, manifest, digest)
        coverage = section_coverage(digest, article_text, sections, title=manifest.get("title"))
    anchors  = quote_anchors(digest, article_text, sections)
    to_store = prepare_ingest_digest(connection, paper_ids_for_aliases(connection, aliases), version_kind, checked["content_sha256"], digest, merge=merge, replace_digest=replace_digest)
    # A scan is read whole: the digest to store, the incoming one or its merge into the stored one, is visual and covers every page
    if manifest["status"] == "needs_visual_reading":
        if to_store["reading"]["status"] != "visual": raise LiteratureError("A needs_visual_reading manifest requires visual reading coverage; a targeted digest adds to a stored visual digest.", 2)
        validate_visual_coverage(manifest["selected"], to_store)

    warnings = digest_warnings(digest, anchors, coverage)
    if warnings and not accept_warnings:
        raise LiteratureError("The digest was not stored. Fix each point below, or pass --accept-warnings when the remaining ones are false positives:\n" + "\n".join(f"- {warning['message']}" for warning in warnings), 2)

    # 3. Copy the objects, then merge identities and store the paper, version, digest, and search documents in one transaction
    stored = store_objects(library_dir, manifest, checked)
    try:
        connection.execute("BEGIN IMMEDIATE")
        matching_papers = resolve_paper_identity(connection, aliases)
        digest          = prepare_ingest_digest(connection, matching_papers, version_kind, stored["content_sha256"], digest, merge=merge, replace_digest=replace_digest)
        if digest["reading"]["status"] == "targeted" and article_text is not None:
            # The stored record names the sections no reading has covered yet
            digest["reading"]["unread_sections"] = section_coverage(digest, article_text, article_sections(article_text, manifest, digest), title=manifest.get("title"))["unread"]
        paper_id                                  = upsert_paper(connection, manifest, aliases)
        version_id, version_created               = upsert_version(connection, paper_id, manifest, stored)
        digest_id, digest_changed, digest_created = insert_digest(connection, version_id, digest)
        reindex_paper_documents(connection, paper_id)
        library_catalog.annotate_paper(connection, paper_id, tags=digest["keywords"])
        connection.commit()
    except Exception:
        connection.rollback()
        raise

    # 4. Report
    return {
        "status"          : ("ingested" if digest_created else "updated" if digest_changed else "unchanged"),
        "paper_id"        : paper_id,
        "version_id"      : version_id,
        "digest_id"       : digest_id,
        "version_created" : version_created,
        "bibcode"         : manifest.get("bibcode"),
        "title"           : manifest.get("title"),
        "artifact_sha256" : stored["sha256"],
        "content_sha256"  : stored["content_sha256"],
        "object_paths"    : {"artifact": stored["artifact_path"], "text": stored["text_path"], "manifest": stored["manifest_path"]},
        "reading_status"  : digest["reading"]["status"],
        **({"unread_sections": digest["reading"].get("unread_sections", [])} if digest["reading"]["status"] == "targeted" else {}),
        "facets": [facet["key"] for facet in digest["facets"]],
        **({"anchors": anchors} if anchors is not None else {}),
        **({"section_summaries": coverage} if coverage is not None else {}),
        "warnings"              : warnings,
        "classification_status" : "complete" if library_catalog.paper_organization(connection, paper_id)["collections"] else "pending",
    }


# Refresh a stored paper's metadata and identifiers from a SciX manifest, merging the papers it identifies as one, and rebuild
# its search documents; returns the report
def enrich_paper_metadata(connection, manifest):

    aliases = validate_paper_metadata(manifest)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not resolve_paper_identity(connection, aliases): raise LiteratureError("Metadata enrichment requires an existing paper identifier.", 2)
        paper_id           = upsert_paper(connection, manifest, aliases, refresh_metadata=True)
        versions_reindexed = reindex_paper_documents(connection, paper_id)
        paper              = connection.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise

    return {
        "status"             : "enriched",
        "paper_id"           : paper_id,
        "canonical_key"      : paper["canonical_key"],
        "bibcode"            : paper["bibcode"],
        "title"              : paper["title"],
        "authors"            : len(json.loads(paper["authors_json"])),
        "abstract"           : bool(str(paper["abstract"] or "").strip()),
        "year"               : paper["year"],
        "versions_reindexed" : versions_reindexed,
    }


# Paper row that a bibcode, DOI, or arXiv ID names, or None; other input raises fulltext.FullTextError
def find_paper_by_identifier(connection, identifier):

    kind, value = fulltext.classify_identifier(identifier)
    normalized  = normalize_identifier(kind, value)

    return connection.execute(
        """
        SELECT p.*
        FROM papers p
        JOIN identifiers i ON i.paper_id = p.id
        WHERE i.kind = ? AND i.normalized_value = ?
        """,
        (kind, normalized),
    ).fetchone()


# Preferred stored version of a paper with its digest columns, or None: the most authoritative version kind, then the highest
# arXiv version, the latest retrieval, and the highest id
#   artifact_hash : keep only versions that hold this artifact, text, or content hash
#   identifier    : an arXiv ID with a version suffix keeps only versions labelled with it
def preferred_version(connection, paper_id, artifact_hash=None, identifier=None):

    parameters  = [paper_id]
    hash_clause = ""
    if artifact_hash:
        hash_clause = "AND (v.sha256 = ? OR v.text_sha256 = ? OR v.content_sha256 = ? OR EXISTS (SELECT 1 FROM artifacts a WHERE a.version_id = v.id AND (a.sha256 = ? OR a.text_sha256 = ?)))"
        parameters.extend([artifact_hash] * 5)
    arxiv_id = fulltext.arxiv_id_from_value(identifier or "")
    if arxiv_id and fulltext.ARXIV_VERSION_RE.search(arxiv_id):
        hash_clause += " AND EXISTS (SELECT 1 FROM version_labels vl WHERE vl.version_id = v.id AND vl.arxiv_id = ?)"
        parameters.append(arxiv_id.casefold())

    return connection.execute(
        f"""
        SELECT v.*, d.id AS digest_id, d.digest_json, d.reading_status,
               d.updated_at AS digest_updated_at
        FROM versions v
        LEFT JOIN digests d ON d.version_id = v.id
        WHERE v.paper_id = ? {hash_clause}
        ORDER BY
            {VERSION_AUTHORITY_SQL},
            COALESCE((SELECT MAX(CAST(substr(vl.arxiv_id, length(rtrim(vl.arxiv_id, '0123456789')) + 1) AS INTEGER))
                      FROM version_labels vl WHERE vl.version_id = v.id), 0) DESC,
            v.retrieved_at DESC,
            v.id DESC
        LIMIT 1
        """,
        parameters,
    ).fetchone()


# Pattern of a search term, searched in the original text so that match offsets point into it. A term of capital letters,
# such as RM, is an acronym: it matches in capitals at a word start and not before another capital, so RM finds RMs and
# RM_obs but not RMS or rms. Any other term ignores case and matches at a word start when it begins with a Latin letter or
# digit, and anywhere otherwise
def term_pattern(term):

    if re.fullmatch("[A-Z]+", term): return re.compile(r"(?<![0-9A-Za-z])" + term + r"(?![A-Z])")
    word_start = r"(?<![0-9a-z])" if re.match(r"[0-9a-z]", term, re.IGNORECASE) else ""

    return re.compile(word_start + re.escape(term), re.IGNORECASE)


# Whether haystack contains the topic, or each of its words, as term_pattern matches them
def text_covers(haystack, topic):

    words = topic.split()

    return bool(words) and (term_pattern(" ".join(words)).search(haystack) is not None or all(term_pattern(word).search(haystack) for word in words))


# Whether a facet covers a topic, as text_covers decides, through its names and summary or the statements, quotes, keywords,
# and value descriptions (TOPIC_VALUE_FIELDS) of its findings
# The findings' kinds, confidences, locators, attributions, comparisons, and value amounts stay out, so a topic matches what
# the paper studies rather than how a finding is labelled or whom it cites; the facet's methods name digest.methods entries,
# which lookup matches through digest_context_match
def topic_match(facet, topic):

    finding_parts = [part for finding in facet["findings"] for part in (finding["statement"], finding.get("quote", ""), *finding.get("keywords", []), *[value.get(field, "") for value in finding.get("values", []) for field in TOPIC_VALUE_FIELDS])]

    return text_covers("\n".join([*facet_names(facet), facet["summary"], *finding_parts]), topic)


# Whether a topic occurs in a read section's heading or gist, or names the paper's keywords, objects, datasets, or methods
def digest_context_match(digest, topic):

    if any(text_covers(f"{section['heading']}\n{section.get('gist', '')}", topic) for section in digest.get("reading", {}).get("sections", [])): return True
    entity_names = [part for entity in digest.get("entities", []) for part in (entity.get("name", ""), *entity.get("aliases", []))]
    record_names = [record.get("name", "") for field in ("datasets", "methods") for record in digest.get(field, [])]

    return text_covers("\n".join(str(part) for part in (*digest.get("keywords", []), *entity_names, *record_names)), topic)


# Whether a paper's preferred version can be reused for the topics
#   version       : the preferred_version row, or None when no stored version matches
#   artifact_hash : the hash asked about; when no version holds it, the article has changed
#   return        : reuse_status (version_changed, needs_reading, targeted_reading, or reusable), matched_topics, and
#                   missing_topics; a usable digest adds its reading_status (and unread_sections when targeted), an unusable one the reason
def reuse_assessment(version, topics, artifact_hash):

    if version is None:
        status = "version_changed" if artifact_hash else "needs_reading"
        return {"reuse_status": status, "matched_topics": [], "missing_topics": list(topics)}
    if version["digest_id"] is None: return {"reuse_status": "needs_reading", "matched_topics": [], "missing_topics": list(topics)}

    # The stored digest and the files it describes must still check out
    try:
        digest   = validate_digest(json.loads(version["digest_json"]))
        artifact = Path(version["artifact_path"])
        if not artifact.is_file() or fulltext.sha256_file(artifact) != version["sha256"]: raise LiteratureError("Stored article artifact is missing or has changed.")
        if version["status"] == "needs_visual_reading":
            manifest = json.loads(Path(version["manifest_path"]).read_text(encoding="utf-8"))
            validate_visual_coverage(manifest.get("selected") or {}, digest)
        if version["status"] == "fulltext":
            text_path = Path(version["text_path"] or "")
            if not text_path.is_file() or fulltext.sha256_file(text_path) != version["text_sha256"]: raise LiteratureError("Stored article text is missing or has changed.")
    except (LiteratureError, json.JSONDecodeError, OSError) as exc:
        return {"reuse_status": "needs_reading", "reason": str(exc), "matched_topics": [], "missing_topics": list(topics)}

    # Topics that a facet or the digest's context covers
    matched = []
    missing = []
    for topic in topics:
        if any(topic_match(facet, topic) for facet in digest["facets"]) or digest_context_match(digest, topic):
            matched.append(topic)
        else:
            missing.append(topic)
    result = {"reuse_status": "targeted_reading" if missing else "reusable", "matched_topics": matched, "missing_topics": missing, "reading_status": version["reading_status"]}
    if version["reading_status"] == "targeted": result["unread_sections"] = digest["reading"].get("unread_sections", [])

    return result


# Lookup record of one identifier: the paper, its reuse assessment for the topics, brief, and organization, and for a stored
# version its files and, with a usable digest, the facet labels and overview (and with include_digest the digest itself)
def lookup_one(connection, identifier, *, topics, artifact_hash, include_digest):

    paper = find_paper_by_identifier(connection, identifier)
    if paper is None: return {"input": identifier, "found": False, "reuse_status": "not_found", "matched_topics": [], "missing_topics": list(topics)}
    paper_id   = int(paper["id"])
    version    = preferred_version(connection, paper_id, artifact_hash, identifier)
    assessment = reuse_assessment(version, topics, artifact_hash)
    if version is None and fulltext.ARXIV_VERSION_RE.search(fulltext.arxiv_id_from_value(identifier) or ""): assessment["reuse_status"] = "version_changed"
    result = {
        "input"         : identifier,
        "found"         : True,
        "paper_id"      : paper["id"],
        "canonical_key" : paper["canonical_key"],
        "bibcode"       : paper["bibcode"],
        "title"         : paper["title"],
        "year"          : paper["year"],
        "identifiers"   : paper_aliases(connection, paper_id),
        **assessment,
        "brief": library_catalog.brief_value(library_catalog.latest_brief(connection, paper_id)),
        **library_catalog.paper_organization(connection, paper_id),
    }
    if version:
        result["version"] = {
            "id"              : version["id"],
            "artifact_sha256" : version["sha256"],
            "content_sha256"  : version["content_sha256"],
            "source"          : version["source"],
            "version_kind"    : version["version_kind"],
            "format"          : version["format"],
            "artifact_path"   : version["artifact_path"],
            "text_path"       : version["text_path"],
            "manifest_path"   : version["manifest_path"],
            "retrieved_at"    : version["retrieved_at"],
        }
        if version["digest_id"] and "reason" not in assessment:
            digest                 = json.loads(version["digest_json"])
            result["facet_labels"] = [{"key": facet["key"], "label": facet["label"], "findings": len(facet["findings"])} for facet in digest["facets"]]
            result["overview"]     = digest["overview"]
            if include_digest: result["digest"] = digest

    return result


# Everything stored about a paper: its row and identifiers, each version with its digest and artifacts, its brief,
# citation, and organization
def show_paper(connection, identifier):

    paper = find_paper_by_identifier(connection, identifier)
    if paper is None: raise LiteratureError(f"Paper is not in the literature database: {identifier}", 2)
    paper_id       = int(paper["id"])
    versions       = connection.execute("SELECT * FROM versions WHERE paper_id = ? ORDER BY id DESC", (paper_id,)).fetchall()
    version_values = []
    for version in versions:
        digest_row    = stored_digest_row(connection, version["id"])
        digest        = {"id": digest_row["id"], "reading_status": digest_row["reading_status"], "updated_at": digest_row["updated_at"], "digest": json.loads(digest_row["digest_json"])} if digest_row else None
        artifacts     = connection.execute("SELECT id, sha256 AS artifact_sha256, text_sha256, source, format, final_url, artifact_path, text_path, manifest_path, retrieved_at, status, created_at FROM artifacts WHERE version_id = ? ORDER BY id DESC", (version["id"],)).fetchall()
        version_value = {
            "id"              : version["id"],
            "artifact_sha256" : version["sha256"],
            "text_sha256"     : version["text_sha256"],
            "content_sha256"  : version["content_sha256"],
            "source"          : version["source"],
            "version_kind"    : version["version_kind"],
            "format"          : version["format"],
            "final_url"       : version["final_url"],
            "artifact_path"   : version["artifact_path"],
            "text_path"       : version["text_path"],
            "manifest_path"   : version["manifest_path"],
            "retrieved_at"    : version["retrieved_at"],
            "word_count"      : version["word_count"],
            "page_count"      : version["page_count"],
            "status"          : version["status"],
            "digest"          : digest,
            "artifacts"       : [dict(artifact) for artifact in artifacts],
        }
        version_values.append(version_value)

    return {
        "paper": {
            "id"            : paper["id"],
            "canonical_key" : paper["canonical_key"],
            "bibcode"       : paper["bibcode"],
            "title"         : paper["title"],
            "authors"       : json.loads(paper["authors_json"]),
            "abstract"      : paper["abstract"],
            "year"          : paper["year"],
            "pub"           : paper["pub"],
            "doctype"       : paper["doctype"],
            "metadata"      : json.loads(paper["metadata_json"]),
            "identifiers"   : paper_aliases(connection, paper_id),
        },
        "versions" : version_values,
        "brief"    : library_catalog.brief_value(library_catalog.latest_brief(connection, paper_id)),
        "citation" : library_catalog.citation_for_paper(connection, paper_id),
        **library_catalog.paper_organization(connection, paper_id),
    }


# One-based line number of an offset in text
def line_number(text, offset):

    return text.count("\n", 0, offset) + 1


# Clip [floor, ceiling) to at most max_chars characters around [start, end), each cut moved to a word boundary; max_chars 0
# keeps the whole span; returns (left, right, truncated)
def bounded_window(text, start, end, floor, ceiling, max_chars):

    if not max_chars or ceiling - floor <= max_chars: return floor, ceiling, False
    span  = min(end - start, max_chars)
    left  = max(floor, min(start - (max_chars - span) // 2, ceiling - max_chars))
    right = min(ceiling, left + max_chars)
    if left > floor:
        boundary = text.find(" ", left, start) if start > left else -1
        left     = boundary + 1 if boundary >= 0 else left
    if right < ceiling:
        boundary = text.rfind(" ", max(end, left), right)
        right    = boundary if boundary > left else right

    return left, right, True


# Logical paragraphs of text[floor:ceiling] as (start, end) offsets; extracted HTML often isolates inline math between blank
# lines, so a block joins the next one unless it ends a sentence or a heading line and the next one starts a new sentence
def paragraph_blocks(text, floor, ceiling):

    blocks = []
    for match in re.finditer(r"(?:[^\n]|\n(?!\n))+", text[floor:ceiling]):
        chunk = match.group()
        if not chunk.strip(): continue
        start = floor + match.start() + len(chunk) - len(chunk.lstrip())
        end   = floor + match.end() - (len(chunk) - len(chunk.rstrip()))
        if blocks:
            previous  = text[blocks[-1][0] : blocks[-1][1]].strip()
            following = text[start:end].lstrip()
            last_line = previous.rsplit("\n", 1)[-1].strip()
            heading   = len(last_line) <= HEADING_LINE_CHARS and re.match(r"[A-Z0-9§]", last_line) and not PARAGRAPH_END_PATTERN.search(last_line) and re.match(r"[A-Z]", following)
            if not heading and (not PARAGRAPH_END_PATTERN.search(previous) or PARAGRAPH_CONTINUATION_PATTERN.match(following)):
                blocks[-1] = (blocks[-1][0], end)
                continue
        blocks.append((start, end))

    return blocks


# Passage text[left:right] for output with its section heading, how it was found, its first and last line, and whether it was cut
def passage_record(text, sections, left, right, *, match, truncated):

    section = section_at(sections, left)

    return {"section": section["heading"] if section else None, "match": match, "lines": [line_number(text, left), line_number(text, max(right - 1, left))], "truncated": truncated, "text": text[left:right].strip()}


# The paragraphs holding [start, end) within its section, with context paragraphs on each side, clipped to max_chars;
# returns (left, right, truncated)
def paragraph_passage(text, sections, start, end, context, max_chars):

    holder         = section_at(sections, start)
    floor, ceiling = (holder["start"], holder["end"]) if holder else (0, len(text))
    blocks         = paragraph_blocks(text, floor, ceiling)
    if blocks:
        first = next((index for index, (_left, right) in enumerate(blocks) if start < right), len(blocks) - 1)
        last  = first
        while last + 1 < len(blocks) and blocks[last][1] < end: last += 1
        floor, ceiling = blocks[max(first - context, 0)][0], blocks[min(last + context, len(blocks) - 1)][1]

    return bounded_window(text, start, end, floor, ceiling, max_chars)


# Paragraphs of the whole text for --grep as (start, end) offsets; one longer than both max_chars and MIN_GREP_CHUNK_CHARS is
# cut at line breaks, and max_chars 0 keeps every paragraph whole
def paragraph_chunks(text, max_chars):

    chunks = []
    limit  = max(max_chars, MIN_GREP_CHUNK_CHARS) if max_chars else 0
    for start, end in paragraph_blocks(text, 0, len(text)):
        while limit and end - start > limit:
            cut = text.rfind("\n", start, start + limit)
            cut = cut if cut > start else start + limit
            chunks.append((start, cut))
            start = cut
        chunks.append((start, end))

    return chunks


# Bounded passages of a stored article instead of its whole text
#   findings  : finding ids; each passage is the paragraph of the finding's quote, label, or section
#   sections  : section numbers or headings; each passage is the start of that section
#   terms     : --grep terms, blank ones ignored and at least one not blank; passages are the paragraphs that contain all of
#               them, at most limit; term_matches counts them all
#   outline   : list the stored sections with sizes and gists, as is also done when nothing else is asked
#   context   : neighboring paragraphs on each side of a finding's paragraph
#   max_chars : longest passage in characters; 0 returns whole passages
#   return    : the paper, the version, the passages, the requests that did not resolve, and the outline when listed
def article_passages(connection, identifier, *, findings=(), sections=(), terms=(), outline=False, artifact_hash=None, context=0, max_chars=PASSAGE_MAX_CHARS, limit=PASSAGE_GREP_LIMIT):

    # 1. The preferred version, its digest's findings by id, its checked text, and the sections of that text
    paper = find_paper_by_identifier(connection, identifier)
    if paper is None: raise LiteratureError(f"Paper is not in the literature database: {identifier}", 2)
    paper_id = int(paper["id"])
    version  = preferred_version(connection, paper_id, artifact_hash, identifier)
    if version is None: raise LiteratureError(f"No stored article version matches {identifier}.", 2)
    digest    = json.loads(version["digest_json"]) if version["digest_json"] else None
    by_id     = {found_id: finding for found_id, _facet, finding in iter_findings(digest or {})}
    text      = ""
    text_path = Path(version["text_path"]) if version["text_path"] else None
    if text_path is not None:
        if not text_path.is_file() or fulltext.sha256_file(text_path) != version["text_sha256"]:
            raise LiteratureError("Stored article text is missing or has changed; restore a backup or retrieve the exact version again.", 2)
        text = text_path.read_text(encoding="utf-8", errors="replace")
    spans  = article_sections(text, json.loads(Path(version["manifest_path"]).read_text(encoding="utf-8")), digest) if text else []
    result = {
        "paper"      : {"canonical_key": paper["canonical_key"], "bibcode": paper["bibcode"], "citekey": library_catalog.citation_for_paper(connection, paper_id)["citekey"], "title": paper["title"]},
        "version"    : {"id": version["id"], "version_kind": version["version_kind"], "format": version["format"], "reading_status": version["reading_status"], "text_path": version["text_path"], "artifact_path": version["artifact_path"]},
        "passages"   : [],
        "unresolved" : [],
    }

    # 2. Outline: the sections of the text with their sizes and gists, or without text the digest's read sections
    if not (findings or sections or terms): outline = True
    if outline:
        if spans:
            gists             = summaries_by_section(digest, spans) if digest else {}
            result["outline"] = fulltext.section_rows(text, spans)
            for span, entry in zip(spans, result["outline"]):
                if span["start"] in gists: entry["gist"] = gists[span["start"]]
        else:
            result["outline"] = digest["reading"]["sections"] if digest else []

    # 3. Without extracted text nothing resolves; the requested findings' locators point into the artifact
    if not text and (findings or sections or terms):
        locators = {requested: by_id[requested]["locator"] for requested in findings if requested in by_id}
        result["unresolved"].append({"reason": "This version has no extracted text; inspect the artifact at the recorded pages.", "artifact_path": version["artifact_path"], **({"locators": locators} if locators else {})})
        return result

    # 4. Findings: the paragraph of the quote, else of a table, figure, or equation label, else the start of the section
    skeleton = None
    for requested in findings:
        finding = by_id.get(requested)
        if finding is None:
            result["unresolved"].append({"finding": requested, "reason": "No finding has this id; findings and parameters rows list each finding_id."})
            continue
        summary = {"finding_id": requested, "statement": finding["statement"], "kind": finding["kind"], "locator": finding["locator"]}
        locator = finding["locator"]
        section = match_section(spans, locator.get("section"))
        hit     = None
        if finding.get("quote"):
            if skeleton is None: skeleton = text_skeleton(text)
            hit = locate_quote(*skeleton, finding["quote"], within=(section["start"], section["end"]) if section else None)
        if hit:
            start, end, exact      = hit
            left, right, truncated = paragraph_passage(text, spans, start, end, context, max_chars)
            result["passages"].append({**summary, **passage_record(text, spans, left, right, match="quote" if exact else "partial-quote", truncated=truncated)})
            continue
        labels = [(kind, str(locator[kind])) for kind in ("table", "figure", "equation") if locator.get(kind)]
        for word, number in SECTION_TEXT_LABEL_PATTERN.findall(locator.get("section", "")):
            kind = "table" if word.lower().startswith("tab") else ("figure" if word.lower().startswith("fig") else "equation")
            labels.append((kind, number))
        labelled       = None
        floor, ceiling = (section["start"], section["end"]) if section else (0, len(text))
        for kind, value in labels:
            # The label as the article prints it, such as Table 2 or Eq. (3), searched in the section first
            number  = re.escape(re.sub(r"^\D+", "", value.strip()) or value.strip())
            pattern = re.compile(rf"(?<![0-9A-Za-z]){LOCATOR_LABEL_PATTERNS[kind]}\s*{number}(?![0-9])", re.IGNORECASE)
            found   = pattern.search(text, floor, ceiling) or pattern.search(text)
            if found:
                labelled = (found.start(), found.end(), kind)
                break
        if labelled:
            start, end, kind       = labelled
            left, right, truncated = paragraph_passage(text, spans, start, end, context, max_chars)
            result["passages"].append({**summary, **passage_record(text, spans, left, right, match=kind, truncated=truncated)})
        elif section:
            left, right, truncated = bounded_window(text, section["start"], section["start"], section["start"], section["end"], max_chars)
            result["passages"].append({**summary, **passage_record(text, spans, left, right, match="section", truncated=truncated)})
        else:
            result["unresolved"].append({**summary, "reason": "Neither the quote nor the locator resolves in the stored text; search it with --grep or read the artifact at the locator."})

    # 5. Sections: the start of each, with its full line range when the passage is cut
    for label in sections:
        section = match_section(spans, label)
        if section is None:
            result["unresolved"].append({"section": label, "reason": "No stored section matches; run passage --outline for headings."})
            continue
        left, right, truncated = bounded_window(text, section["start"], section["start"], section["start"], section["end"], max_chars)
        result["passages"].append({"request": {"section": label}, **passage_record(text, spans, left, right, match="section", truncated=truncated)})
        if truncated: result["passages"][-1]["section_lines"] = [section["line"], section["line"] + section["lines"] - 1]

    # 6. Terms: paragraphs that contain every term, each centered on the first term
    if terms:
        patterns = [term_pattern(term) for term in terms if term.strip()]
        total    = 0
        for start, end in paragraph_chunks(text, max_chars):
            chunk = text[start:end]
            if not all(pattern.search(chunk) for pattern in patterns): continue
            total += 1
            if total > limit: continue
            first                  = patterns[0].search(chunk)
            left, right, truncated = bounded_window(text, start + first.start(), start + first.end(), start, end, max_chars)
            result["passages"].append({"request": {"grep": list(terms)}, **passage_record(text, spans, left, right, match="terms", truncated=truncated)})
        result["term_matches"] = total
        if total > limit: result["truncated"] = True

    return result


# A string quoted as an FTS5 phrase
def fts_quote(value):

    return '"' + value.replace('"', '""') + '"'


# FTS5 MATCH expression for a non-empty query, restricted to the scope's columns: the query itself in fts mode, the quoted
# query in phrase mode, and every quoted term in terms mode
def build_search_expression(query, mode, scope):

    stripped = query.strip()
    if mode == "fts":
        expression = stripped
    elif mode == "phrase":
        expression = fts_quote(stripped)
    else:
        terms = QUERY_TERM_PATTERN.findall(stripped)
        if not terms: raise LiteratureError("Search query contains no usable terms.", 2)
        expression = " AND ".join(fts_quote(term) for term in terms)
    columns = SCOPE_COLUMNS[scope]
    if columns: return "{" + " ".join(columns) + "} : (" + expression + ")"

    return expression


# Plain terms of a query: the whole query in phrase mode, else its terms, in fts mode without operators and syntax characters
def query_terms(query, mode):

    if mode == "phrase":
        stripped = query.strip()
        return [stripped] if stripped else []
    terms = QUERY_TERM_PATTERN.findall(query)
    if mode == "fts":
        terms = [term for term in terms if term.upper() not in {"AND", "OR", "NOT", "NEAR"}]
        terms = [term.strip('"*{}[]') for term in terms]

    return [term for term in terms if term]


# Check that a publication-year range is not reversed
def require_year_order(year_from, year_to):

    if year_from is not None and year_to is not None and year_from > year_to: raise LiteratureError("year-from must be at most year-to.", 2)


# SQL conditions on p.year for an optional publication-year range, and their parameters
def year_conditions(year_from, year_to):

    require_year_order(year_from, year_to)
    bounds = [(condition, year) for condition, year in (("p.year >= ?", year_from), ("p.year <= ?", year_to)) if year is not None]

    return [condition for condition, _year in bounds], [year for _condition, year in bounds]


# (matched, missing) topics of a digest, where a topic matches when a facet covers it
def topic_filter_matches(digest, topics):

    matched = [topic for topic in topics if any(topic_match(facet, topic) for facet in digest["facets"])]

    return matched, [topic for topic in topics if topic not in matched]


# Key, label, and summary of each facet of a digest
def facet_summaries(digest):

    return [{"key": facet["key"], "label": facet["label"], "summary": facet["summary"]} for facet in digest["facets"]]


# Facets whose text holds a query term as term_pattern matches it, most matched terms first, each with its matched terms
# and the findings holding one
# A facet's text is its names, summary, and methods, which its search document indexes, and every field of its findings,
# so that a search hit through a facet or a finding lists it
def matched_facets(digest, terms):

    patterns = [(term, term_pattern(term)) for term in terms]
    matches  = []
    for facet in digest["facets"]:
        finding_texts = [join_record_text([finding]) for finding in facet["findings"]]
        facet_text    = "\n".join([*facet_names(facet), facet["summary"], *facet.get("methods", []), *finding_texts])
        matched_terms = [term for term, pattern in patterns if pattern.search(facet_text)]
        if not matched_terms: continue
        finding_matches = []
        for finding, finding_text in zip(facet["findings"], finding_texts):
            finding_terms = [term for term, pattern in patterns if pattern.search(finding_text)]
            if finding_terms:
                finding_matches.append({"kind": finding["kind"], "statement": finding["statement"], "confidence": finding["confidence"], "locator": finding["locator"], "values": finding.get("values", []), "matched_terms": finding_terms})
        matches.append({"key": facet["key"], "label": facet["label"], "summary": facet["summary"], "matched_terms": matched_terms, "findings": finding_matches})

    return sorted(matches, key=lambda item: len(item["matched_terms"]), reverse=True)


# Search the digested papers, then fill up to limit with papers known only from their captured briefs
#   query  : search text that is not blank
#   scope  : the SCOPE_COLUMNS group the query must match in
#   mode   : terms (every term), phrase (the whole query), or fts (an FTS5 expression); outside fts mode a query with CJK
#            characters is matched literally, as term_pattern does, since the FTS5 tokenizer does not split CJK words
#   topics : facet topics every result must cover
#   return : the request, the search engine used, and one row per paper with its best version, score, snippet, and facets
def search_library(connection, fts5, query, *, scope, mode, topics, year_from, year_to, limit):

    # 1. Matching search documents, best first: FTS5 ranks by bm25; the literal search, which matches terms as term_pattern does, orders by paper and version
    if mode == "fts" and not fts5: raise LiteratureError("FTS5 is unavailable. Use --mode terms or --mode phrase.", 2)
    conditions, parameters = year_conditions(year_from, year_to)
    year_sql               = "".join(f" AND {condition}" for condition in conditions)
    terms                  = query_terms(query, mode)
    use_fts                = fts5 and (mode == "fts" or not contains_cjk(query))
    if use_fts:
        expression = build_search_expression(query, mode, scope)
        rows       = connection.execute(
            f"""
            SELECT p.id AS paper_id, p.bibcode, p.title, p.year, p.pub,
                   v.id AS version_id, v.version_kind, v.sha256,
                   v.content_sha256,
                   d.id AS digest_id, d.reading_status, d.digest_json,
                   bm25(search_fts) AS score,
                   snippet(search_fts, -1, '[', ']', ' … ', {FTS_SNIPPET_TOKENS}) AS snippet
            FROM search_fts
            JOIN papers p ON p.id = CAST(search_fts.paper_id AS INTEGER)
            JOIN versions v ON v.id = CAST(search_fts.version_id AS INTEGER)
            JOIN digests d ON d.id = CAST(search_fts.digest_id AS INTEGER)
            WHERE search_fts MATCH ? {year_sql}
            ORDER BY score, p.id, v.id
            """,
            (expression, *parameters),
        )
    else:
        columns = SCOPE_COLUMNS[scope] or SEARCH_COLUMNS[3:]
        if not terms: raise LiteratureError("Search query contains no usable terms.", 2)
        combined = " || ' ' || ".join(f"sd.{column}" for column in columns)
        patterns = {term: term_pattern(term) for term in terms}
        connection.create_function("holds_term", 2, lambda text, term: patterns[term].search(str(text)) is not None)
        rows     = connection.execute(
            f"""
            SELECT p.id AS paper_id, p.bibcode, p.title, p.year, p.pub,
                   v.id AS version_id, v.version_kind, v.sha256,
                   v.content_sha256,
                   d.id AS digest_id, d.reading_status, d.digest_json,
                   0.0 AS score, substr(sd.overview, 1, {OVERVIEW_SNIPPET_CHARS}) AS snippet
            FROM search_documents sd
            JOIN papers p ON p.id = sd.paper_id
            JOIN versions v ON v.id = sd.version_id
            JOIN digests d ON d.id = sd.digest_id
            WHERE {" AND ".join("holds_term(" + combined + ", ?)" for _term in terms)} {year_sql}
            ORDER BY p.id, v.id
            """,
            (*terms, *parameters),
        )

    # 2. One row per paper whose digest covers every topic
    results     = []
    seen_papers = set()
    for row in rows:
        paper_id = int(row["paper_id"])
        if paper_id in seen_papers: continue
        digest                         = json.loads(row["digest_json"])
        matched_topics, missing_topics = topic_filter_matches(digest, topics)
        if missing_topics: continue
        seen_papers.add(paper_id)
        results.append(
            {
                "paper_id"        : paper_id,
                "bibcode"         : row["bibcode"],
                "title"           : row["title"],
                "year"            : row["year"],
                "pub"             : row["pub"],
                "version_id"      : row["version_id"],
                "version_kind"    : row["version_kind"],
                "artifact_sha256" : row["sha256"],
                "content_sha256"  : row["content_sha256"],
                "reading_status"  : row["reading_status"],
                "score"           : round(float(row["score"]), 6),
                "snippet"         : row["snippet"],
                "matched_topics"  : matched_topics,
                "matched_facets"  : matched_facets(digest, terms),
                "facets"          : facet_summaries(digest),
            }
        )
        if len(results) >= limit: break

    # 3. Captured papers without a digest fill the remaining places
    if len(results) < limit:
        for item in library_catalog.brief_search_results(connection, query, scope=scope, mode=mode, topics=topics, year_from=year_from, year_to=year_to):
            if len(results) >= limit: break
            if item["paper_id"] not in seen_papers:
                results.append(item)
                seen_papers.add(item["paper_id"])

    return {"query": query, "scope": scope, "mode": mode, "search_engine": "fts5" if use_fts else "literal", "topics": list(topics), "count": len(results), "results": results}


# Stored papers, newest first, with their preferred version, reading status, and facet summaries; with topics, only the
# digested papers that cover them all, otherwise captured papers too
def list_library(connection, *, topics, year_from, year_to, limit):

    conditions, parameters = year_conditions(year_from, year_to)
    where_sql              = "" if not conditions else "WHERE " + " AND ".join(conditions)
    limit_sql              = "" if topics else "LIMIT ?"
    if not topics: parameters.append(limit)
    rows = connection.execute(
        f"""
        SELECT p.id AS paper_id, p.bibcode, p.title, p.year, p.pub
        FROM papers p
        {where_sql}
        ORDER BY p.year DESC, p.title
        {limit_sql}
        """,
        parameters,
    ).fetchall()
    results = []
    for row in rows:
        paper_id = int(row["paper_id"])
        version  = preferred_version(connection, paper_id)
        if version is None or version["digest_id"] is None:
            if not topics:
                brief = library_catalog.latest_brief(connection, paper_id)
                results.append({**dict(row), "version_kind": None, "reading_status": brief["evidence_level"] if brief else "metadata", "facets": [], "matched_topics": []})
            continue
        digest           = json.loads(version["digest_json"])
        matched, missing = topic_filter_matches(digest, topics)
        if missing: continue
        results.append(
            {
                "paper_id"        : paper_id,
                "bibcode"         : row["bibcode"],
                "title"           : row["title"],
                "year"            : row["year"],
                "pub"             : row["pub"],
                "version_kind"    : version["version_kind"],
                "artifact_sha256" : version["sha256"],
                "content_sha256"  : version["content_sha256"],
                "reading_status"  : version["reading_status"],
                "matched_topics"  : matched,
                "facets"          : facet_summaries(digest),
            }
        )
        if len(results) >= limit: break

    return {"count": len(results), "topics": list(topics), "results": results}


# A value as text for a CSV cell, such as name (symbol) = value ± uncertainty [low, high] unit [status, qualifier, condition]
def value_text(value):

    label = str(value.get("name", ""))
    if value.get("symbol"): label += f" ({value['symbol']})"
    uncertainty = str(value.get("uncertainty") or "")
    if uncertainty and uncertainty[0] not in "+-±": uncertainty = f"± {uncertainty}"
    amount = " ".join(str(part) for part in (value.get("value"), uncertainty) if part not in (None, ""))
    if value.get("range"):
        low, high = value["range"]
        amount    = f"{amount} [{low}, {high}]".strip()
    if value.get("unit"): amount = f"{amount} {value['unit']}".strip()
    context = [str(value[field]) for field in ("status", "qualifier", "condition") if value.get(field)]

    return f"{label} = {amount}" + (f" [{', '.join(context)}]" if context else "")


# Whether needle, normalized as normalized_label does, occurs in a name or alias of the digest's entities or an identifier of
# its datasets
def digest_names_entity(digest, needle):

    names = [name for entity in digest.get("entities", []) for name in (entity.get("name", ""), *entity.get("aliases", []))]
    names.extend(identifier for dataset in digest.get("datasets", []) for identifier in dataset.get("identifiers", []))

    return any(needle in normalized_label(name) for name in names)


# Stored digests flattened into citable rows with locators, one per finding (unit findings) or per value (unit values)
#   query                 : terms, matched as term_pattern does, that every row holds in its own text or its context: its
#                           finding and the facet_names of its facet; the facet summary and the facet's other findings stay
#                           out, so a row matches only through what describes or names its own subject
#   identifiers           : restrict to these papers, listing unknown ones as missing and those without a digest as without_digest
#   entity                : restrict to digests that name this object or alias
#   kinds, statuses       : finding kinds and value statuses to keep
#   collection, role, tag : organization filters, as library_catalog.matches_organization applies them
#   return                : the request, the rows up to limit (own-text matches first), and whether more matched
def evidence_table(connection, unit, *, query="", identifiers=(), entity=None, kinds=(), statuses=(), collection=None, role=None, tag=None, year_from=None, year_to=None, limit=EVIDENCE_LIMIT):

    # 1. Candidate papers: the named ones, or every paper
    require_year_order(year_from, year_to)
    terms         = query_terms(query, "terms")
    entity_needle = normalized_label(entity or "")
    missing       = []
    candidates    = []
    if identifiers:
        for identifier in identifiers:
            paper = find_paper_by_identifier(connection, identifier)
            if paper is None:
                missing.append(identifier)
            else:
                candidates.append((paper, identifier))
    else:
        candidates = [(paper, None) for paper in connection.execute("SELECT * FROM papers ORDER BY year DESC, title")]

    # 2. Rows of each digested paper that passes the filters, ranked 0 when the row's own text holds every term, 1 when only its context does
    patterns       = [term_pattern(term) for term in terms]
    matched        = []
    without_digest = []
    papers_scanned = 0
    used_versions  = {}  # paper id -> id of the digested version its rows come from
    for paper, identifier in candidates:
        paper_id = int(paper["id"])
        year     = paper["year"]
        if year_from is not None and (year is None or year < year_from): continue
        if year_to is not None and (year is None or year > year_to): continue
        if not library_catalog.matches_organization(connection, paper_id, collection=collection, role=role, tag=tag): continue
        version = preferred_version(connection, paper_id, identifier=identifier)
        if version is None or version["digest_id"] is None:
            if identifiers: without_digest.append(identifier)
            continue
        # A paper named twice gives its rows once; the output lists a paper under one citekey, which holds one version
        version_id = int(version["id"])
        if paper_id in used_versions:
            if used_versions[paper_id] != version_id: raise LiteratureError(f"--paper names two stored versions of one paper, the second as {identifier}; query one version at a time.", 2)
            continue
        used_versions[paper_id] = version_id
        labels                  = sorted(row[0] for row in connection.execute("SELECT arxiv_id FROM version_labels WHERE version_id = ?", (version_id,)))
        digest                  = json.loads(version["digest_json"])
        if entity_needle and not digest_names_entity(digest, entity_needle): continue
        papers_scanned += 1
        for facet in digest["facets"]:
            facet_text = "\n".join(facet_names(facet))
            for finding_index, finding in enumerate(facet["findings"]):
                if kinds and finding["kind"] not in kinds: continue
                values       = finding.get("values", [])
                finding_text = "\n".join([finding["statement"], *finding.get("keywords", []), finding.get("cited_from") or "", *finding.get("compared_with", [])])
                base         = {
                    "paper_id"       : paper_id,
                    "bibcode"        : paper["bibcode"],
                    "citekey"        : None,
                    "title"          : paper["title"],
                    "year"           : year,
                    "version_id"     : version_id,
                    "version_kind"   : version["version_kind"],
                    "arxiv_versions" : labels,
                    "reading_status" : version["reading_status"],
                    "facet"          : facet["key"],
                    "facet_label"    : facet["label"],
                    "finding_id"     : finding_id(facet["key"], finding_index),
                    "statement"      : finding["statement"],
                    "kind"           : finding["kind"],
                    "confidence"     : finding["confidence"],
                    "locator"        : finding["locator"],
                    "quote_match"    : finding["quote_match"],
                    "cited_from"     : finding.get("cited_from"),
                    "compared_with"  : finding.get("compared_with", []),
                }
                if unit == "findings":
                    if statuses and not any(value.get("status") in statuses for value in values): continue
                    own_text               = "\n".join([finding_text, join_record_text(values)])
                    candidates_for_finding = [(own_text, "", {**base, "quote": finding.get("quote"), "keywords": finding.get("keywords", []), "values": values})]
                else:
                    candidates_for_finding = []
                    for value in values:
                        if statuses and value.get("status") not in statuses: continue
                        own_text      = "\n".join(str(value[field]) for field in PARAMETER_FIELDS if field not in {"value", "range"} and value.get(field) is not None)
                        value_context = "\n".join([str(value.get("value")), finding_text])
                        candidates_for_finding.append((own_text, value_context, {**base, **{field: value.get(field) for field in PARAMETER_FIELDS}, "cited_from": value.get("cited_from") or finding.get("cited_from")}))
                for own_text, row_context, row in candidates_for_finding:
                    context = "\n".join([own_text, row_context, facet_text])
                    if not all(pattern.search(context) for pattern in patterns): continue
                    rank = 0 if all(pattern.search(own_text) for pattern in patterns) else 1
                    matched.append((rank, row))

    # 3. The best rows up to limit, in scan order within a rank, each with its paper's citekey
    matched.sort(key=lambda item: item[0])
    truncated = len(matched) > limit
    own_label = "finding" if unit == "findings" else "value"
    rows      = []
    citekeys  = {}
    for rank, row in matched[:limit]:
        row["match"] = "all" if not terms else "context" if rank else own_label
        if row["paper_id"] not in citekeys: citekeys[row["paper_id"]] = library_catalog.citation_for_paper(connection, row["paper_id"])["citekey"]
        row["citekey"] = citekeys[row["paper_id"]]
        rows.append(row)

    return {
        "query"          : query,
        "unit"           : unit,
        "filters"        : {"papers": list(identifiers), "entity": entity, "kind": list(kinds), "status": list(statuses), "collection": collection, "role": role, "tag": tag, "year_from": year_from, "year_to": year_to},
        "papers_scanned" : papers_scanned,
        "count"          : len(rows),
        "truncated"      : truncated,
        "missing"        : missing,
        "without_digest" : without_digest,
        "results"        : rows,
    }


# An evidence table as CSV text with the EVIDENCE_CSV_COLUMNS of its unit; locators, values, and lists become text
def evidence_csv(table):

    columns = EVIDENCE_CSV_COLUMNS[table["unit"]]
    buffer  = io.StringIO()
    writer  = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for row in table["results"]:
        cells = []
        for column in columns:
            if column == "locator":
                cells.append("; ".join(f"{key} {row['locator'][key]}" for key in LOCATOR_FIELDS if row["locator"].get(key)))  # such as section 2.3; table 1
            elif column == "values":
                cells.append("; ".join(value_text(value) for value in row["values"]))
            elif column in {"compared_with", "arxiv_versions"}:
                cells.append("; ".join(row[column]))
            elif column == "range":
                bounds = row.get("range")
                cells.append(f"[{bounds[0]}, {bounds[1]}]" if bounds else "")
            elif row.get(column) is None:
                cells.append("")
            else:
                cells.append(row[column])
        writer.writerow(cells)

    return buffer.getvalue()


# Library overview: versions, paths, FTS5 availability, row counts of the main tables, digests by reading status, and the
# object store's file count and size
def library_stats(connection, fts5, library_dir):

    tables       = ("papers", "versions", "artifacts", "digests", "briefs", "search_runs", "collections", "citations")
    counts       = {table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in tables}
    reading_rows = connection.execute("SELECT reading_status, COUNT(*) AS count FROM digests GROUP BY reading_status").fetchall()
    reading      = {row["reading_status"]: row["count"] for row in reading_rows}
    complete     = reading.get("full", 0) + reading.get("visual", 0)
    object_bytes = 0
    object_files = 0
    objects_dir  = library_dir / "objects"
    if objects_dir.is_dir():
        for path in objects_dir.rglob("*"):
            if path.is_file():
                object_files += 1
                object_bytes += path.stat().st_size

    return {
        "tool_version"            : VERSION,
        "database_schema_version" : DATABASE_SCHEMA_VERSION,
        "digest_schema_version"   : DIGEST_SCHEMA_VERSION,
        "library_dir"             : str(library_dir),
        "database_path"           : str(library_dir / "literature.sqlite3"),
        "fts5"                    : fts5,
        "counts"                  : {**counts, "complete_digests": complete},
        "reading_status"          : reading,
        "objects"                 : {"files": object_files, "bytes": object_bytes},
    }


# Whether path resolves to parent or to a path under it
def path_is_within(path, parent):

    return path.resolve().is_relative_to(parent.resolve())


# (staged copy, final path) in a copied library of a stored Windows or POSIX object path under the objects/ of an old root
def relocated_path(value, staged_root, final_root, old_roots):

    path_type = PureWindowsPath if re.match(r"^(?:[A-Za-z]:|\\\\)", value) else PurePosixPath
    source    = path_type(value)
    for root in old_roots:
        original = path_type(str(root))
        if not source.is_absolute() or not original.is_absolute(): continue
        if source.is_relative_to(original / "objects"):
            relative = Path(*source.relative_to(original).parts)
            staged   = staged_root / relative
            if not path_is_within(staged, staged_root / "objects") or not staged.is_file(): raise LiteratureError(f"Backup object is missing or outside its store: {relative}", 2)
            return staged, final_root / relative
    raise LiteratureError("A stored object path is outside the source library.", 2)


# SHA-256 of a file, computed on its first lookup and then taken from hashes (resolved path → hash); a versions row and its
# artifacts rows name the same files
def cached_sha256(hashes, path):

    key = path.resolve()
    if key not in hashes: hashes[key] = fulltext.sha256_file(path)

    return hashes[key]


# Point the object paths of a copied database and of its stored manifests under final_root, checking each copied object's hash
#   staged_root : where the copy is staged
#   old_roots   : library roots the stored paths may start with
def relocate_object_paths(database, staged_root, final_root, old_roots):

    connection             = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    manifests              = set()
    hashes                 = {}
    try:
        with connection:
            for table in ("versions", "artifacts"):
                for row in connection.execute(f"SELECT * FROM {table}").fetchall():
                    changes = {}
                    for column in ("artifact_path", "text_path", "manifest_path"):
                        if row[column]:
                            staged, final   = relocated_path(row[column], staged_root, final_root, old_roots)
                            changes[column] = str(final.resolve())
                            if column == "manifest_path": manifests.add(staged)
                            expected = row["sha256"] if column == "artifact_path" else row["text_sha256"] if column == "text_path" else None
                            if expected and cached_sha256(hashes, staged) != expected: raise LiteratureError("Backup object failed hash verification.", 2)
                    connection.execute(f"UPDATE {table} SET " + ", ".join(f"{key} = ?" for key in changes) + " WHERE id = ?", (*changes.values(), row["id"]))
            for path in manifests:
                payload  = json.loads(path.read_text(encoding="utf-8"))
                selected = payload["selected"]
                for field in ("artifact_path", "text_path"):
                    if selected.get(field): selected[field] = str(relocated_path(selected[field], staged_root, final_root, old_roots)[1].resolve())
                payload["manifest_path"] = str((final_root / path.relative_to(staged_root)).resolve())
                fulltext.write_json_file(path, payload)
    finally:
        connection.close()


# PRAGMA integrity_check result of a database file, ["ok"] when it is sound
def database_integrity(database):

    check = sqlite3.connect(database)
    try:
        return [row[0] for row in check.execute("PRAGMA integrity_check")]
    finally:
        check.close()


# Back up the database and object store to a new directory, by default backups/literature-<time> beside the library, written
# under a temporary name and renamed when complete; returns the report
def create_library_backup(connection, fts5, library_dir, destination_value):

    # 1. Destination outside the live library
    timestamp   = fulltext.utc_now()
    stamp       = re.sub(r"[^0-9A-Za-z]", "", timestamp)[:15]
    destination = Path(destination_value).expanduser().resolve() if destination_value else (library_dir.parent / "backups" / f"literature-{stamp}").resolve()
    if path_is_within(destination, library_dir): raise LiteratureError("Backup destination must be outside the live library.", 2)
    if destination.exists(): raise LiteratureError(f"Backup destination already exists: {destination}", 2)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    if temporary.exists(): raise LiteratureError(f"Temporary backup path already exists: {temporary}", 2)
    try:
        # 2. Database and objects, with the copied object paths pointing into the backup
        temporary.mkdir()
        backup_database = temporary / "literature.sqlite3"
        target          = sqlite3.connect(backup_database)
        try:
            connection.backup(target)
        finally:
            target.close()
        objects_source = library_dir / "objects"
        if objects_source.is_dir(): shutil.copytree(objects_source, temporary / "objects")
        relocate_object_paths(backup_database, temporary, destination, [library_dir])
        if database_integrity(backup_database) != ["ok"]: raise LiteratureError("Backup database failed its integrity check.")

        # 3. backup.json with the fields restore reads and the creation time, then the rename that completes the backup
        record = {
            "database_schema_version" : DATABASE_SCHEMA_VERSION,
            "created_at"              : timestamp,
            "source_library"          : str(library_dir.resolve()),
            "backup_library"          : str(destination.resolve()),
        }
        fulltext.write_json_file(temporary / "backup.json", record)
        os.replace(temporary, destination)
    except Exception:
        if temporary.exists(): shutil.rmtree(temporary)
        raise
    stats = library_stats(connection, fts5, library_dir)

    return {"status": "created", "destination": str(destination), "created_at": timestamp, "counts": stats["counts"], "objects": stats["objects"]}


# Restore a backup into a new library directory, written under a temporary name with its object paths pointed at the
# destination; returns the report
def restore_library(backup, destination):

    backup, destination = backup.expanduser().resolve(), destination.expanduser().resolve()
    if destination.exists() or path_is_within(destination, backup): raise LiteratureError("Restore destination must be a new directory outside the backup.", 2)
    metadata = json.loads((backup / "backup.json").read_text(encoding="utf-8"))
    missing  = [key for key in ("database_schema_version", "source_library", "backup_library") if key not in metadata]
    if missing: raise LiteratureError(f"{backup / 'backup.json'} lacks {', '.join(missing)}; restore reads the backup.json that backup writes.", 2)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.restore")
    if temporary.exists(): raise LiteratureError("Temporary restore destination already exists.", 2)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(backup, temporary)
        relocate_object_paths(temporary / "literature.sqlite3", temporary, destination, [backup, metadata["backup_library"], metadata["source_library"]])
        if database_integrity(temporary / "literature.sqlite3") != ["ok"]: raise LiteratureError("Restored database failed its integrity check.", 2)
        os.replace(temporary, destination)
    except Exception:
        if temporary.exists(): shutil.rmtree(temporary)
        raise

    return {"status": "restored", "library_dir": str(destination), "database_schema_version": metadata["database_schema_version"]}


# Read-only health check of the library; returns its status (healthy, attention, or unhealthy), the database checks, the
# counts, and the errors, warnings, and information found
#   verify_hashes : also hash every stored artifact and text against the recorded hashes
def audit_library(connection, fts5, library_dir, *, verify_hashes):

    # 1. SQLite integrity, foreign keys, and the relations between tables
    errors       = []
    warnings     = []
    information  = {}
    integrity    = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    foreign_keys = [dict(row) for row in connection.execute("PRAGMA foreign_key_check")]
    if integrity != ["ok"]: errors.append({"kind": "sqlite_integrity", "details": integrity})
    if foreign_keys: errors.append({"kind": "foreign_key_violations", "count": len(foreign_keys)})

    relation_checks = {
        "papers_without_versions": """
            SELECT COUNT(*) FROM papers p
            WHERE NOT EXISTS (SELECT 1 FROM versions v WHERE v.paper_id = p.id)
            AND NOT EXISTS (SELECT 1 FROM briefs b WHERE b.paper_id = p.id)
        """,
        "versions_without_digest": """
            SELECT COUNT(*) FROM versions v
            WHERE NOT EXISTS (
                SELECT 1 FROM digests d
                WHERE d.version_id = v.id
            )
        """,
        "digests_without_search_documents": """
            SELECT COUNT(*) FROM digests d
            WHERE NOT EXISTS (
                SELECT 1 FROM search_documents sd WHERE sd.digest_id = d.id
            )
        """,
        "search_documents_without_matching_digest": """
            SELECT COUNT(*) FROM search_documents sd
            WHERE NOT EXISTS (
                SELECT 1 FROM digests d
                WHERE d.id = sd.digest_id AND d.version_id = sd.version_id
            )
        """,
    }
    relation_results = {name: int(connection.execute(sql).fetchone()[0]) for name, sql in relation_checks.items()}
    for name, count in relation_results.items():
        if count: errors.append({"kind": name, "count": count})

    # 2. Paper metadata, capture snapshots, classification, and cached citations
    metadata_missing       = {"bibcode": [], "authors": [], "abstract": [], "year": []}
    arxiv_awaiting_bibcode = []
    for paper in connection.execute("SELECT * FROM papers ORDER BY id"):
        key = str(paper["canonical_key"])
        if not paper["bibcode"]:
            if key.startswith("arxiv:"):
                arxiv_awaiting_bibcode.append(key)
            else:
                metadata_missing["bibcode"].append(key)
        try:
            authors = json.loads(paper["authors_json"])
        except json.JSONDecodeError:
            authors = []
        if not authors: metadata_missing["authors"].append(key)
        if not str(paper["abstract"] or "").strip(): metadata_missing["abstract"].append(key)
        if paper["year"] is None: metadata_missing["year"].append(key)

    invalid_sources = []
    for brief in connection.execute("SELECT * FROM briefs ORDER BY id"):
        try:
            source = json.loads(brief["source_json"])
        except json.JSONDecodeError:
            invalid_sources.append(brief["id"])
            continue
        if not isinstance(source, dict) or stable_digest(source) != brief["source_hash"] or brief["evidence_level"] != ("abstract" if str(source.get("abstract") or "").strip() else "metadata"):
            invalid_sources.append(brief["id"])
    if invalid_sources: errors.append({"kind": "invalid_source_snapshots", "brief_ids": invalid_sources})

    completion = library_catalog.completion_report(connection)
    if completion["status"] != "complete": warnings.append({"kind": "catalog_completion", **completion})
    information["missing_cached_citations"] = [row[0] for row in connection.execute("SELECT p.canonical_key FROM papers p LEFT JOIN citations c ON c.paper_id = p.id WHERE p.bibcode IS NOT NULL AND (c.paper_id IS NULL OR c.citekey <> p.bibcode) ORDER BY p.id")]

    # 3. Each digested version
    rows = connection.execute(
        """
        SELECT p.id AS paper_id, p.canonical_key, v.id AS version_id,
               v.status, v.sha256,
               v.text_sha256, v.content_sha256, v.artifact_path, v.text_path,
               v.manifest_path, d.id AS digest_id, d.digest_json
        FROM papers p
        JOIN versions v ON v.paper_id = p.id
        JOIN digests d ON d.version_id = v.id
        ORDER BY v.id
        """
    ).fetchall()
    invalid_digests        = []
    partial_readings       = []
    search_mismatches      = []
    referenced_object_dirs = set()
    object_issues          = []
    papers                 = {}  # paper_search_fields by paper id, fetched once for all versions of a paper
    hashes                 = {}  # cached_sha256 lookups, shared with the historical artifacts below
    for row in rows:

        # 3.1 The digest validates and, for a visual reading, covers every page
        key = str(row["canonical_key"])
        try:
            digest = validate_digest(json.loads(row["digest_json"]))
            if row["status"] == "needs_visual_reading":
                manifest = json.loads(Path(row["manifest_path"]).read_text(encoding="utf-8"))
                validate_visual_coverage(manifest.get("selected") or {}, digest)
        except (json.JSONDecodeError, LiteratureError, OSError) as exc:
            invalid_digests.append({"paper": key, "error": str(exc)})
            digest = None
        if digest is not None:
            if digest["reading"]["status"] not in {"full", "visual"} or digest["reading"].get("unread_sections"): partial_readings.append(key)

        # 3.2 The stored search document matches the one the digest and text produce
        full_text_value = stored_text(row["text_path"])
        if digest is not None:
            paper_id = int(row["paper_id"])
            if paper_id not in papers: papers[paper_id] = paper_search_fields(connection, paper_id)
            expected_document = build_search_document(papers[paper_id], int(row["version_id"]), int(row["digest_id"]), digest, full_text_value)
            stored_document   = connection.execute("SELECT * FROM search_documents WHERE version_id = ?", (row["version_id"],)).fetchone()
            if stored_document is None or any(str(stored_document[column]) != expected_document[column] for column in SEARCH_COLUMNS): search_mismatches.append(key)

        # 3.3 Object files exist inside the object store and, with verify_hashes, match their hashes
        for column in ("artifact_path", "text_path", "manifest_path"):
            raw_path = row[column]
            if not raw_path:
                if column != "text_path" or row["status"] == "fulltext": object_issues.append({"paper": key, "kind": f"missing_{column}"})
                continue
            path = Path(str(raw_path))
            referenced_object_dirs.add(path.parent.resolve())
            if not path.is_file():
                object_issues.append({"paper": key, "kind": f"missing_{column}", "path": str(path)})
            elif not path_is_within(path, library_dir / "objects"):
                object_issues.append({"paper": key, "kind": "path_outside_object_store", "path": str(path)})
        artifact_path = Path(str(row["artifact_path"])) if row["artifact_path"] else None
        text_path     = Path(str(row["text_path"])) if row["text_path"] else None
        if verify_hashes and artifact_path and artifact_path.is_file():
            if cached_sha256(hashes, artifact_path) != row["sha256"]: object_issues.append({"paper": key, "kind": "artifact_hash_mismatch"})
        if verify_hashes and text_path and text_path.is_file():
            if cached_sha256(hashes, text_path) != row["text_sha256"]: object_issues.append({"paper": key, "kind": "text_hash_mismatch"})
            if row["status"] == "fulltext" and fulltext.canonical_text_sha256(full_text_value) != row["content_sha256"]: object_issues.append({"paper": key, "kind": "content_hash_mismatch"})
        if verify_hashes and row["status"] == "needs_visual_reading" and row["content_sha256"] != row["sha256"]: object_issues.append({"paper": key, "kind": "visual_content_identity_mismatch"})

        # 3.4 The stored manifest selects the same object paths and content hash
        manifest_path = Path(str(row["manifest_path"])) if row["manifest_path"] else None
        if manifest_path and manifest_path.is_file():
            try:
                selected = json.loads(manifest_path.read_text(encoding="utf-8")).get("selected") or {}
                recorded = {"artifact_path": str(artifact_path.resolve()) if artifact_path else None, "text_path": str(text_path.resolve()) if text_path else None, "content_sha256": row["content_sha256"]}
                if any(selected.get(name) != value for name, value in recorded.items()): object_issues.append({"paper": key, "kind": "manifest_selection_mismatch"})
            except (OSError, json.JSONDecodeError):
                object_issues.append({"paper": key, "kind": "invalid_stored_manifest"})

    # 4. Historical artifacts, and object directories that nothing references
    orphan_dirs = []
    for row in connection.execute("SELECT artifact_path, text_path, manifest_path, sha256, text_sha256 FROM artifacts"):
        for column in ("artifact_path", "text_path", "manifest_path"):
            if row[column]:
                path = Path(row[column])
                referenced_object_dirs.add(path.parent.resolve())
                if not path.is_file() or not path_is_within(path, library_dir / "objects"):
                    object_issues.append({"kind": "historical_artifact_missing_or_external", "path": str(path)})
                elif verify_hashes and column != "manifest_path":
                    expected = row["sha256"] if column == "artifact_path" else row["text_sha256"]
                    if expected and cached_sha256(hashes, path) != expected: object_issues.append({"kind": "historical_artifact_hash_mismatch", "path": str(path)})
    objects_dir = library_dir / "objects"
    if objects_dir.is_dir():
        for prefix in objects_dir.iterdir():
            if not prefix.is_dir(): continue
            for object_dir in prefix.iterdir():
                if not object_dir.is_dir() or object_dir.resolve() in referenced_object_dirs: continue
                files = [path for path in object_dir.rglob("*") if path.is_file()]
                if files: orphan_dirs.append({"path": str(object_dir.resolve()), "files": len(files), "bytes": sum(path.stat().st_size for path in files)})

    # 5. FTS5 index rows against the search documents
    fts_mismatches = []
    if fts5:
        fts_mismatches = [str(row[0]) for row in connection.execute("SELECT sd.version_id FROM search_documents sd WHERE sd.id NOT IN (SELECT id FROM search_fts_docsize) UNION SELECT 'index row ' || id FROM search_fts_docsize WHERE id NOT IN (SELECT id FROM search_documents)")]

    # 6. Report; errors make the library unhealthy, warnings call for attention
    if invalid_digests: errors.append({"kind": "invalid_digests", "items": invalid_digests})
    information["partial_readings"] = partial_readings
    if object_issues: errors.append({"kind": "object_integrity", "items": object_issues})
    if search_mismatches: warnings.append({"kind": "search_document_drift", "papers": search_mismatches})
    if fts_mismatches: errors.append({"kind": "fts_document_mismatch", "version_ids": fts_mismatches})
    if orphan_dirs: warnings.append({"kind": "orphan_object_directories", "items": orphan_dirs})
    missing_metadata_counts = {name: len(items) for name, items in metadata_missing.items()}
    if any(missing_metadata_counts.values()): warnings.append({"kind": "incomplete_metadata", "counts": missing_metadata_counts, "papers": metadata_missing})
    information["arxiv_records_awaiting_ads_bibcode"] = arxiv_awaiting_bibcode
    status = "unhealthy" if errors else "attention" if warnings else "healthy"

    return {
        "status"          : status,
        "checked_at"      : fulltext.utc_now(),
        "library_dir"     : str(library_dir),
        "database"        : {"integrity_check": integrity, "foreign_key_violations": len(foreign_keys), "relations": relation_results},
        "counts"          : library_stats(connection, fts5, library_dir)["counts"],
        "hashes_verified" : verify_hashes,
        "errors"          : errors,
        "warnings"        : warnings,
        "information"     : information,
    }


# Rebuild every search document and, with FTS5, the index over them in one transaction; returns the status, the number of
# documents, and whether FTS5 was rebuilt
def rebuild_index(connection, fts5):

    paper_ids = [row[0] for row in connection.execute("SELECT DISTINCT v.paper_id FROM versions v JOIN digests d ON d.version_id = v.id ORDER BY v.paper_id")]
    connection.execute("BEGIN IMMEDIATE")
    try:
        # Without the FTS5 table and its triggers the documents are written alone, and the index is built from them at the end
        if fts5:
            for name in FTS_TRIGGERS: connection.execute(f"DROP TRIGGER IF EXISTS {name}")
            connection.execute("DROP TABLE IF EXISTS search_fts")
        connection.execute("DELETE FROM search_documents")
        documents = sum(reindex_paper_documents(connection, paper_id) for paper_id in paper_ids)
        if fts5:
            create_search_index(connection)
            connection.execute("INSERT INTO search_fts(search_fts) VALUES('rebuild')")
        connection.commit()
    except Exception:
        connection.rollback()
        raise

    return {"status": "rebuilt", "documents": documents, "fts5": fts5}


# Rewrite the database file without the pages removed records left free; returns the sizes before and after and the integrity
def compact_library(connection, library_dir):

    database = library_dir / "literature.sqlite3"
    before   = database.stat().st_size
    connection.execute("VACUUM")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    after     = database.stat().st_size

    return {"status": "compacted", "database_path": str(database), "bytes_before": before, "bytes_after": after, "bytes_freed": before - after, "integrity": integrity}


# Copy of record without the drop fields and the fields that hold nothing
# The output views below shape what a command prints for an agent, dropping what it does not act on: internal ids and hashes,
# empty fields, and text another field of the same record carries; the Web library reads the untrimmed records
def trimmed(record, drop=()):

    return {key: value for key, value in record.items() if key not in drop and value not in (None, "", [], {})}


# Search or list result for output: one short row per paper without ROW_INTERNAL_FIELDS (and facet summaries, unless facets),
# authors reduced to first_author, and an identifier equal to the bibcode dropped
def paper_rows_output(result, *, facets):

    drop = ROW_INTERNAL_FIELDS if facets else {*ROW_INTERNAL_FIELDS, "facets"}
    rows = []
    for row in result["results"]:
        row     = trimmed(row, drop)
        authors = row.pop("authors", [])
        if authors: row["first_author"] = authors[0]
        if row.get("identifier") == row.get("bibcode"): row.pop("identifier", None)
        rows.append(row)

    return {**result, "results": rows}


# Lookup results for output without paper ids or version ids and hashes; a paper whose digest gives the overview omits its brief
def lookup_output(result):

    rows = []
    for row in result["results"]:
        row = trimmed(row, {"paper_id", "brief"} if "overview" in row else {"paper_id"})
        if "version" in row: row["version"] = trimmed(row["version"], {"id", "artifact_sha256", "content_sha256"})
        rows.append(row)

    return {"results": rows}


# Ingest report for output: what was stored, the findings whose quote matched the article text only in part, and what the
# paper still needs
def ingest_output(report):

    return trimmed(
        {
            "status"                : report["status"],
            "bibcode"               : report["bibcode"],
            "title"                 : report["title"],
            "reading_status"        : report["reading_status"],
            "unread_sections"       : report.get("unread_sections"),
            "manifest_path"         : report["object_paths"]["manifest"],
            "accepted_warnings"     : [item["message"] for item in report["warnings"]],
            "partial_quotes"        : report.get("anchors", {}).get("partial"),
            "classification_status" : report["classification_status"],
        }
    )


# Collection tree for output as a flat list of paths in tree order, each with its paper count and description
def collections_output(tree):

    paths   = []
    pending = list(reversed(tree["collections"]))
    while pending:
        node = pending.pop()
        paths.append(trimmed({"path": node["path"], "count": node["count"], "description": node["description"]}))
        pending.extend(reversed(node["children"]))

    return {"count": tree["count"], "collections": paths}


# Evidence table for JSON output: each paper's EVIDENCE_PAPER_FIELDS appear once under papers, keyed by citekey; a row keeps
# its citekey and the fields that hold a value (its finding_id starts with the facet key), and match only when there was a query
def evidence_output(table):

    papers = {}
    rows   = []
    for row in table["results"]:
        papers.setdefault(row["citekey"], trimmed({field: row[field] for field in EVIDENCE_PAPER_FIELDS}))
        row = trimmed(row, {*EVIDENCE_PAPER_FIELDS, "paper_id", "version_id", "facet", "facet_label"})
        if row["match"] == "all": del row["match"]
        rows.append(row)

    return {**trimmed(table, {"filters", "results"}), "filters": trimmed(table["filters"]), "papers": papers, "results": rows}


# Command-line interface; library_catalog.add_parser_commands adds the capture, organization, and citation commands
def build_parser():

    parser = argparse.ArgumentParser(description="Store, reuse, and search evidence-aware literature digests and their verified full text.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--library-dir", help="literature library root; overrides NASA_ADS_LITERATURE_DIR and the platform default")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Storage
    subparsers.add_parser("template", help="print the structured digest template")

    ingest = subparsers.add_parser("ingest", help="ingest one full-text manifest and structured digest")
    ingest.add_argument("--manifest", required=True, help="fulltext.py manifest JSON")
    ingest.add_argument("--digest", required=True, help="digest JSON path or - for stdin")
    ingest.add_argument("--identifier", help="select one input when --manifest contains a multi-result wrapper")
    ingest.add_argument("--accept-warnings", action="store_true", help="store the digest although the check reports warnings")
    update_mode = ingest.add_mutually_exclusive_group()
    update_mode.add_argument("--merge", action="store_true", help="merge the incoming evidence into the stored digest in place")
    update_mode.add_argument("--replace-digest", action="store_true", help="replace the stored digest in place with a complete full or whole-document visual digest")
    enrich = subparsers.add_parser("enrich", help="update metadata and identifiers for an existing paper")
    enrich.add_argument("--manifest", required=True, help="fulltext.py manifest JSON")
    enrich.add_argument("--identifier", help="select one input when --manifest contains a multi-result wrapper")

    # Reuse
    lookup = subparsers.add_parser("lookup", help="check whether papers and requested topics can be reused")
    lookup.add_argument("identifiers", nargs="+")
    lookup.add_argument("--topic", action="append", default=[])
    lookup.add_argument("--sha256", help="compare against a known artifact, extracted-text, or content SHA256")
    lookup.add_argument("--include-digest", action="store_true")

    passage = subparsers.add_parser("passage", help="return bounded passages of a stored article: a finding's paragraph, a section, or paragraphs matching terms")
    passage.add_argument("identifier")
    passage.add_argument("--finding", action="append", default=[], help="finding_id from findings or parameters rows; repeat for several")
    passage.add_argument("--section", action="append", default=[], help="section number or heading, such as 2.3 or Discussion; repeat for several")
    passage.add_argument("--grep", action="append", default=[], help="term that every returned paragraph contains; repeat to require several")
    passage.add_argument("--outline", action="store_true", help="list stored section headings with sizes and the digest's section summaries")
    passage.add_argument("--sha256", help="select a known artifact, extracted-text, or content SHA256")
    passage.add_argument("--context", type=int, default=0, choices=range(0, 6), metavar="0-5", help="neighboring paragraphs to include on each side (default: 0)")
    passage.add_argument("--max-chars", type=ads_api.nonnegative_int, default=PASSAGE_MAX_CHARS, help=f"maximum characters per passage; 0 returns complete passages (default: {PASSAGE_MAX_CHARS})")
    passage.add_argument("--limit", type=ads_api.positive_int, default=PASSAGE_GREP_LIMIT, help=f"maximum paragraphs returned for --grep (default: {PASSAGE_GREP_LIMIT})")

    show = subparsers.add_parser("show", help="show a stored paper and its evidence")
    show.add_argument("identifier")

    search = subparsers.add_parser("search", help="search metadata, layered digests, evidence, or full text")
    search.add_argument("query")
    search.add_argument("--scope", choices=tuple(SCOPE_COLUMNS), default="all")
    search.add_argument("--mode", choices=("terms", "phrase", "fts"), default="terms")
    search.add_argument("--topic", action="append", default=[])
    search.add_argument("--year-from", type=int)
    search.add_argument("--year-to", type=int)
    search.add_argument("--limit", type=ads_api.positive_int, default=20)

    list_command = subparsers.add_parser("list", help="list stored papers and their digest coverage")
    list_command.add_argument("--topic", action="append", default=[])
    list_command.add_argument("--year-from", type=int)
    list_command.add_argument("--year-to", type=int)
    list_command.add_argument("--limit", type=ads_api.positive_int, default=50)

    # Evidence tables; the two commands share their options and differ in what the query matches and what a status keeps
    findings   = subparsers.add_parser("findings", help="list citable findings (measurements, fits, inferences, predictions, constraints) from stored digests with locators and citation keys")
    parameters = subparsers.add_parser("parameters", help="list structured measured, fitted, and derived values from complete digests with their evidence locators")
    for command, matched_text, status_help in (
        (findings,   "finding statements, keywords, values, and attributions", "keep findings reporting a value with this status; repeat for several"),
        (parameters, "value names, symbols, models, conditions, and findings",  "keep only values with this status; repeat for several"),
    ):
        command.add_argument("query", nargs="?", default="", help=f"terms matched against {matched_text}")
        command.add_argument("--paper", action="append", default=[], help="restrict to one stored paper identifier; repeat for several")
        command.add_argument("--entity", help="restrict to papers whose digest names this object or alias")
        command.add_argument("--kind", action="append", choices=sorted(FINDING_KINDS), default=[], help="keep only findings of this kind; repeat for several")
        command.add_argument("--status", action="append", choices=sorted(VALUE_STATUSES), default=[], help=status_help)
        command.add_argument("--year-from", type=int)
        command.add_argument("--year-to", type=int)
        command.add_argument("--limit", type=ads_api.positive_int, default=EVIDENCE_LIMIT)
        command.add_argument("--format", choices=("json", "csv"), default="json")
        command.add_argument("--output", help="write the table to this file outside the managed library")
    for command in (search, list_command, findings, parameters):
        command.add_argument("--collection")
        command.add_argument("--role", choices=ads_api.WRITING_ROLES)
        command.add_argument("--tag")

    # Maintenance
    subparsers.add_parser("stats", help="show library and evidence coverage counts")
    audit = subparsers.add_parser("audit", help="run read-only integrity, object, index, and digest-quality checks")
    audit.add_argument("--skip-hashes", action="store_true", help="skip artifact, extracted-text, and canonical-content hash checks")
    backup = subparsers.add_parser("backup", help="create a consistent database and object-store backup")
    backup.add_argument("--destination", help="new backup directory; defaults to a timestamped sibling backup")
    subparsers.add_parser("reindex", help="rebuild the local search index")
    subparsers.add_parser("compact", help="return the space of removed records to the file system")
    restore = subparsers.add_parser("restore", help="restore a backup to a new library directory")
    restore.add_argument("backup")
    restore.add_argument("--destination", required=True)

    # Capture, organization, and citations
    library_catalog.add_parser_commands(subparsers)

    return parser


# Run one parsed command and write its output to stdout; returns the exit status, 1 when audit finds errors or check finds
# unfinished work
def execute(args, *, environ, stdin, stdout):

    # 1. Commands that manage their own library connection, or need none
    if args.command == "template":
        stdout.write(fulltext.pretty_json(digest_template()))
        return 0
    if args.command == "restore":
        stdout.write(ads_api.output_json(restore_library(Path(args.backup), Path(args.destination))))
        return 0
    library_dir = resolve_library_dir(args.library_dir, environ)

    # 2. Reading commands open the library read-only, and all but audit and backup treat a missing database as an empty library
    read_commands = {"lookup", "passage", "show", "search", "list", "findings", "parameters", "stats", "audit", "backup", "check", "runs"}
    if args.command == "collections" and not args.create: read_commands.add("collections")
    if args.command == "citations" and not args.fetch: read_commands.add("citations")
    if args.command in read_commands:
        connection, fts5 = connect_library_readonly(library_dir, allow_missing=args.command not in {"audit", "backup"})
    else:
        connection, fts5 = connect_library(library_dir)

    # 3. The command itself, printed as JSON unless it already produced text
    try:
        if args.command == "search" and not args.query.strip(): raise LiteratureError("Search query cannot be empty; list shows papers without a query.", 2)
        if args.command == "ingest":
            manifest = select_manifest_result(load_json(args.manifest, stdin), args.identifier)
            digest   = validate_digest(load_json(args.digest, stdin))
            require_authored_digest(digest)
            result = ingest_output(ingest_record(connection, library_dir, manifest, digest, merge=args.merge, replace_digest=args.replace_digest, accept_warnings=args.accept_warnings))
        elif args.command == "enrich":
            manifest = select_manifest_result(load_json(args.manifest, stdin), args.identifier)
            result   = enrich_paper_metadata(connection, manifest)
        elif args.command == "lookup":
            result = lookup_output({"results": [lookup_one(connection, identifier, topics=args.topic, artifact_hash=args.sha256, include_digest=args.include_digest) for identifier in args.identifiers]})
        elif args.command == "passage":
            if args.grep and not any(term.strip() for term in args.grep): raise LiteratureError(f"--grep requires a term that is not blank; received {args.grep}.", 2)
            result = article_passages(connection, args.identifier, findings=args.finding, sections=args.section, terms=args.grep, outline=args.outline, artifact_hash=args.sha256, context=args.context, max_chars=args.max_chars, limit=args.limit)
        elif args.command == "show":
            result = show_paper(connection, args.identifier)
        elif args.command in {"search", "list"} and (args.collection or args.role or args.tag):
            result = paper_rows_output(
                library_catalog.browse(connection, fts5, query=getattr(args, "query", ""), collection=args.collection, role=args.role, tag=args.tag, limit=args.limit, scope=getattr(args, "scope", "all"), mode=getattr(args, "mode", "terms"), topics=args.topic, year_from=args.year_from, year_to=args.year_to),
                facets=args.command == "list",
            )
        elif args.command == "search":
            result = paper_rows_output(search_library(connection, fts5, args.query, scope=args.scope, mode=args.mode, topics=args.topic, year_from=args.year_from, year_to=args.year_to, limit=args.limit), facets=False)
        elif args.command == "list":
            result = paper_rows_output(list_library(connection, topics=args.topic, year_from=args.year_from, year_to=args.year_to, limit=args.limit), facets=True)
        elif args.command in ("findings", "parameters"):
            table = evidence_table(
                connection, "findings" if args.command == "findings" else "values", query=args.query, identifiers=args.paper, entity=args.entity, kinds=args.kind, statuses=args.status, collection=args.collection, role=args.role, tag=args.tag, year_from=args.year_from, year_to=args.year_to, limit=args.limit
            )
            text = evidence_csv(table) if args.format == "csv" else ads_api.output_json(evidence_output(table))
            if args.output:
                output = Path(args.output).expanduser().resolve()
                if path_is_within(output, library_dir): raise LiteratureError("Evidence output must be outside the managed library.", 2)
                fulltext.atomic_write_text(output, ("\ufeff" + text) if args.format == "csv" else text)  # the byte-order mark lets spreadsheet programs read the CSV as UTF-8
                result = {"status": "exported", "format": args.format, "count": table["count"], "truncated": table["truncated"], "path": str(output)}
            else:
                result = text
        elif args.command == "stats":
            result = library_stats(connection, fts5, library_dir)
        elif args.command == "audit":
            result = audit_library(connection, fts5, library_dir, verify_hashes=not args.skip_hashes)
        elif args.command == "backup":
            result = create_library_backup(connection, fts5, library_dir, args.destination)
        elif args.command == "reindex":
            result = rebuild_index(connection, fts5)
        elif args.command == "compact":
            result = compact_library(connection, library_dir)
        else:
            result = library_catalog.execute_command(args, connection, library_dir, environ, stdin)
            if args.command == "collections": result = collections_output(result)
        stdout.write(result if isinstance(result, str) else ads_api.output_json(result))
        return 1 if (args.command == "audit" and result["errors"]) or (args.command == "check" and result["status"] != "complete") else 0
    finally:
        connection.close()


# Parse argv and execute the command; a known error is printed to stderr as "error: <message>" and returns its exit status
def run(argv=None, *, environ=None, stdin=None, stdout=None, stderr=None):

    parser = build_parser()
    args   = parser.parse_args(argv)
    try:
        return execute(args, environ=environ if environ is not None else os.environ, stdin=stdin or sys.stdin, stdout=stdout or sys.stdout)
    except (LiteratureError, fulltext.FullTextError, ads_api.CliError, sqlite3.Error, OSError, ValueError) as exc:
        (stderr or sys.stderr).write(f"error: {exc}\n")
        return exc.exit_code if isinstance(exc, LiteratureError) else 1


if __name__ == "__main__":

    ads_api.configure_stdio()
    raise SystemExit(run())

# fmt: on
