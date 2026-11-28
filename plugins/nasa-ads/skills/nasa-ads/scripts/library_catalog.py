# fmt: off

# Catalog layer of the literature library: personal organization, the closing check, search capture, browsing, and offline citations.
#   1. Organization: nested collections, tags, writing roles, and personal notes of a paper.
#   2. Closing check: the fetched or imported articles that still owe a digest of what was read, and the read papers that still owe a topic.
#   3. Capture: store each record of a SciX response or full-text manifest as retrieved, with a brief of its source metadata and abstract,
#      and report what the run still owes.
#   4. Browsing: the papers of a search or listing filtered by organization and reading status, sorted and paged, and the collection tree.
#   5. Citations: BibTeX built from stored metadata or cached from SciX, exported offline.
#   6. Commands: register and run the catalog subcommands of literature_db.py.
# A paper needs agent work only once its article has been fetched: a digest of what was read, and a topic.
# Use: literature_db.py creates the tables of SCHEMA_SQL, registers and runs the subcommands, and calls the organization, brief,
# version-label, closing-check, browsing, and citation functions; ads_api.py and fulltext.py call capture_in_library;
# library_web.py calls browse, browse_matches, collection_tree, export_citations, and paper_identifier.

import re, html, json, sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import ads_api, fulltext, literature_db

# Capture, organization, and citation tables; the summary and keywords_json columns of briefs belong to the stored schema, and no code reads or writes them
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS briefs (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    source_hash TEXT NOT NULL,
    source_json TEXT NOT NULL,
    evidence_level TEXT NOT NULL CHECK(evidence_level IN ('abstract','metadata')),
    summary TEXT NOT NULL DEFAULT '',
    keywords_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(paper_id, source_hash)
);
CREATE INDEX IF NOT EXISTS briefs_paper_idx ON briefs(paper_id, id);
CREATE TABLE IF NOT EXISTS search_runs (
    id INTEGER PRIMARY KEY,
    query TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    num_found INTEGER NOT NULL,
    returned_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS search_hits (
    run_id INTEGER NOT NULL REFERENCES search_runs(id) ON DELETE CASCADE,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    brief_id INTEGER NOT NULL REFERENCES briefs(id),
    position INTEGER NOT NULL,
    PRIMARY KEY(run_id, paper_id)
);
CREATE TABLE IF NOT EXISTS collections (
    path TEXT PRIMARY KEY,
    parent TEXT REFERENCES collections(path),
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS paper_collections (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    collection_path TEXT NOT NULL REFERENCES collections(path),
    PRIMARY KEY(paper_id, collection_path)
);
CREATE TABLE IF NOT EXISTS paper_tags (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY(paper_id, tag)
);
CREATE TABLE IF NOT EXISTS paper_roles (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    PRIMARY KEY(paper_id, role)
);
CREATE TABLE IF NOT EXISTS paper_notes (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(paper_id, text)
);
CREATE TABLE IF NOT EXISTS citations (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    citekey TEXT NOT NULL UNIQUE,
    bibtex TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS version_labels (
    version_id INTEGER NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    arxiv_id TEXT NOT NULL,
    PRIMARY KEY(version_id, arxiv_id)
);
"""

READABLE_ARTICLE_STATUSES = ("fulltext", "needs_visual_reading")                                    # fetch and import statuses of an article an agent reads and digests
BIBCODE_PATTERN           = re.compile(r"\d{4}[A-Za-z&.][^\s]{14}")                                 # 19-character bibcode among a record's identifiers
COLLECTION_MAX_LEVELS     = 12                                                                      # levels of a collection path
COLLECTION_MAX_NAME       = 100                                                                     # characters of one level's name
BRIEF_SNIPPET_CHARS       = 400                                                                     # characters of an abstract shown as the snippet of an unread paper
BIBTEX_MAX_AUTHORS        = 10                                                                      # authors listed before "others", as SciX exports do
BIBTEX_ENTRY_PATTERN      = re.compile(r"(?m)^\s*@\w+\s*\{\s*([^,\s]+)\s*,")                        # start of a BibTeX entry; group 1 is its key
BIBTEX_LOCATOR_FIELDS     = {"volume": "volume", "issue": "number", "page": "pages", "eid": "eid"}  # manifest field -> BibTeX field
SNAPSHOT_FIELDS           = ("bibcode", "title", "author", "abstract", "year", "pub", "doctype", "doi", "arxiv_ids", "volume", "issue", "page", "eid", "pubdate")  # manifest fields a brief stores as its source
CITATION_UPSERT_SQL       = "INSERT INTO citations VALUES (?, ?, ?, ?, ?) ON CONFLICT(paper_id) DO UPDATE SET citekey=excluded.citekey, bibtex=excluded.bibtex, source=excluded.source, fetched_at=excluded.fetched_at"
SCIX_TAG_PATTERN          = re.compile(r"(</?[A-Za-z][^<>]*>)")                                     # HTML tag in SciX text, captured for re.split; a < before a space, digit, or sign is text
BIBTEX_ESCAPES            = str.maketrans({                                                         # characters special to BibTeX and LaTeX -> their escapes
    "\\" : r"\textbackslash{}",
    "{"  : r"\{",
    "}"  : r"\}",
    "&"  : r"\&",
    "%"  : r"\%",
    "#"  : r"\#",
    "_"  : r"\_",
    "$"  : r"\$",
    "~"  : r"\textasciitilde{}",
    "^"  : r"\textasciicircum{}",
    "<"  : r"\textless{}",
    ">"  : r"\textgreater{}",
})


# Identifier shown for a paper row: its bibcode, else the value of its canonical key
def paper_identifier(paper):

    return paper["bibcode"] or paper["canonical_key"].split(":", 1)[1]


# Normalized collection path: levels separated by /, each stripped, named, and free of control characters and backslashes
def collection_path(value):

    parts = [part.strip() for part in value.strip().split("/")]
    valid = len(parts) <= COLLECTION_MAX_LEVELS and all(part and part not in {".", ".."} and len(part) <= COLLECTION_MAX_NAME and not re.search(r"[\x00-\x1f\\]", part) for part in parts)
    if not valid: raise literature_db.LiteratureError(f"Collection paths require 1-{COLLECTION_MAX_LEVELS} named levels separated by /.", 2)

    return "/".join(parts)


# Create a collection and its missing ancestors, and set its description when one is given
def add_collection(connection, path, description=""):

    path  = collection_path(path)
    parts = path.split("/")
    for index in range(1, len(parts) + 1):
        prefix = "/".join(parts[:index])
        parent = "/".join(parts[: index - 1]) or None
        connection.execute("INSERT OR IGNORE INTO collections(path, parent) VALUES (?, ?)", (prefix, parent))
    if description: connection.execute("UPDATE collections SET description = ? WHERE path = ?", (description, path))


# Add collection memberships, tags, writing roles, and a personal note to a paper, keeping its earlier annotations;
# every value is checked before the first write
def annotate_paper(connection, paper_id, *, collections=(), tags=(), roles=(), note=""):

    if any(role not in ads_api.WRITING_ROLES for role in roles): raise literature_db.LiteratureError("Writing role must be review, intro, methods, discussion, or comparison.", 2)
    paths = [collection_path(value) for value in literature_db.string_list(list(collections), "collections")]
    if not isinstance(note, str): raise literature_db.LiteratureError("A personal note must be text.", 2)
    tags = literature_db.string_list(list(tags), "tags")
    note = note.strip()
    for path in paths:
        add_collection(connection, path)
        connection.execute("INSERT OR IGNORE INTO paper_collections VALUES (?, ?)", (paper_id, path))
    for tag in tags: connection.execute("INSERT OR IGNORE INTO paper_tags VALUES (?, ?)", (paper_id, tag))
    for role in roles: connection.execute("INSERT OR IGNORE INTO paper_roles VALUES (?, ?)", (paper_id, role))
    if note: connection.execute("INSERT OR IGNORE INTO paper_notes(paper_id, text, created_at) VALUES (?, ?, ?)", (paper_id, note, fulltext.utc_now()))


# Collections, tags, writing roles, and notes of a paper, each sorted
def paper_organization(connection, paper_id):

    return {
        "collections" : [row[0] for row in connection.execute("SELECT collection_path FROM paper_collections WHERE paper_id = ? ORDER BY collection_path", (paper_id,))],
        "tags"        : [row[0] for row in connection.execute("SELECT tag FROM paper_tags WHERE paper_id = ? ORDER BY tag", (paper_id,))],
        "roles"       : [row[0] for row in connection.execute("SELECT role FROM paper_roles WHERE paper_id = ? ORDER BY role", (paper_id,))],
        "notes"       : [dict(row) for row in connection.execute("SELECT id, text, created_at FROM paper_notes WHERE paper_id = ? ORDER BY id", (paper_id,))],
    }


# Apply a reviewed batch of topic classifications in one transaction, keeping earlier annotations
#   raw    : list of annotations, or an object whose annotations field is that list; each names a paper and at least one collection
#   return : status and number of annotations applied
def organize_batch(connection, raw):

    records = raw.get("annotations") if isinstance(raw, dict) else raw
    if not isinstance(records, list) or not records: raise literature_db.LiteratureError("Supply a nonempty annotations array.", 2)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for record in records:
            record = literature_db.require_mapping(record, "annotation")
            literature_db.reject_unknown_fields(record, "annotation", {"identifier", "collections", "tags", "roles", "note"})
            identifier = literature_db.require_string(record.get("identifier"), "annotation.identifier")
            paper      = literature_db.find_paper_by_identifier(connection, identifier)
            if paper is None: raise literature_db.LiteratureError(f"Unknown paper: {identifier}", 2)
            paths = literature_db.string_list(record.get("collections"), "annotation.collections")
            if not paths: raise literature_db.LiteratureError("Every organized paper requires a topic collection.", 2)
            tags  = literature_db.string_list(record.get("tags", []), "annotation.tags")
            roles = literature_db.string_list(record.get("roles", []), "annotation.roles")
            annotate_paper(connection, paper["id"], collections=paths, tags=tags, roles=roles, note=record.get("note", ""))

    return {"status": "organized", "count": len(records)}


# Latest brief row of a paper, or None
def latest_brief(connection, paper_id):

    return connection.execute("SELECT * FROM briefs WHERE paper_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1", (paper_id,)).fetchone()


# Brief row as command output, with its source decoded; None stays None
def brief_value(row):

    if row is None: return None

    return {
        "id"             : row["id"],
        "source_hash"    : row["source_hash"],
        "evidence_level" : row["evidence_level"],
        "source"         : json.loads(row["source_json"]),
        "updated_at"     : row["updated_at"],
    }


# Record the explicit arXiv version labels (such as 2304.14665v2) of a stored article version; read_versions reads them
def record_version_label(connection, version_id, manifest):

    for arxiv_id in fulltext.arxiv_version_labels(manifest): connection.execute("INSERT OR IGNORE INTO version_labels VALUES (?, ?)", (version_id, arxiv_id))


# Digested versions of a paper, each with its version kind, the hashes it is known by, and its explicit arXiv version labels
def read_versions(connection, paper_id):

    versions = []
    for row in connection.execute("SELECT v.id, v.version_kind, v.sha256, v.content_sha256 FROM versions v JOIN digests d ON d.version_id = v.id WHERE v.paper_id = ?", (paper_id,)):
        hashes = {row["sha256"], row["content_sha256"]}
        hashes.update(item[0] for item in connection.execute("SELECT sha256 FROM artifacts WHERE version_id = ?", (row["id"],)))
        labels = {item[0] for item in connection.execute("SELECT arxiv_id FROM version_labels WHERE version_id = ?", (row["id"],))}
        versions.append({"version_kind": row["version_kind"], "hashes": hashes, "labels": labels})

    return versions


# Whether a digested version (from read_versions) stands for the article a run prepared (the run's parameters):
# it holds that article, is the more authoritative text, or has the same authority and is not another explicit arXiv version
def reading_settles(version, article):

    prepared = {article.get("artifact_sha256"), article.get("content_sha256")}
    if (prepared - {None}) & version["hashes"]: return True
    read   = fulltext.version_authority(version["version_kind"])
    wanted = fulltext.version_authority(article.get("version_kind"))
    if read != wanted: return read < wanted
    labels = set(article.get("arxiv_versions", []))

    return not (labels and version["labels"] and labels.isdisjoint(version["labels"]))


# What one run, the runs of the last recent_hours hours, or the whole library still owes
# A fetched or imported article owes a digest of what was read, and a paper with a digest owes a topic; records known only
# from a search owe nothing
#   return : status (complete or incomplete), number of papers in scope, needs_reading, and needs_classification
def completion_report(connection, *, run_id=None, recent_hours=None):

    # Scope: an SQL condition on h.run_id for one run, the runs captured since a time, or every run (empty), with its parameters
    if run_id is not None:
        if not connection.execute("SELECT 1 FROM search_runs WHERE id = ?", (run_id,)).fetchone(): raise literature_db.LiteratureError("Unknown search run.", 2)
        condition, params = "h.run_id = ?", [run_id]
    elif recent_hours is not None:
        since             = (datetime.now(timezone.utc) - timedelta(hours=recent_hours)).isoformat().replace("+00:00", "Z")
        condition, params = "h.run_id IN (SELECT id FROM search_runs WHERE created_at >= ?)", [since]
    else:
        condition, params = "", []

    # Article versions that fetch or import runs in scope prepared and no digest settles; each prepared version of a paper
    # (paper, version kind, arXiv labels) is owed on its own, and repeated fetches of one version report its latest run
    scope_sql = f"AND {condition}" if condition else ""
    hits      = connection.execute(
        f"""
        SELECT r.id AS run_id, r.parameters_json, p.id, p.bibcode, p.canonical_key, p.title
        FROM search_runs r JOIN search_hits h ON h.run_id = r.id JOIN papers p ON p.id = h.paper_id
        WHERE r.parameters_json LIKE '%"article_status"%' {scope_sql}
        ORDER BY r.id
        """,
        params,
    ).fetchall()
    unread = {}
    read   = {}  # paper id -> its digested versions, loaded once per paper
    for row in hits:
        article = json.loads(row["parameters_json"])
        if article.get("article_status") not in READABLE_ARTICLE_STATUSES: continue
        if row["id"] not in read: read[row["id"]] = read_versions(connection, row["id"])
        if any(reading_settles(version, article) for version in read[row["id"]]): continue
        kind   = article.get("version_kind", "unknown")
        labels = sorted(article.get("arxiv_versions", []))
        unread[(row["id"], kind, *labels)] = {
            "paper_id"       : row["id"],
            "identifier"     : paper_identifier(row),
            "title"          : row["title"],
            "run_id"         : row["run_id"],
            "article_status" : article["article_status"],
            "version_kind"   : kind,
            **({"arxiv_versions": labels} if labels else {}),
            "manifest_path"  : article.get("manifest_path"),
        }

    # Papers in scope that have a digest and no topic
    in_scope = f"EXISTS (SELECT 1 FROM search_hits h WHERE h.paper_id = p.id AND {condition})" if condition else "1"
    papers   = connection.execute(f"SELECT COUNT(*) FROM papers p WHERE {in_scope}", params).fetchone()[0]
    rows     = connection.execute(
        f"""
        SELECT p.id, p.bibcode, p.canonical_key, p.title FROM papers p
        WHERE {in_scope}
          AND EXISTS (SELECT 1 FROM versions v JOIN digests d ON d.version_id = v.id WHERE v.paper_id = p.id)
          AND NOT EXISTS (SELECT 1 FROM paper_collections c WHERE c.paper_id = p.id)
        ORDER BY p.id
        """,
        params,
    )
    unclassified = [{"paper_id": p["id"], "identifier": paper_identifier(p), "title": p["title"]} for p in rows]

    return {"status": "incomplete" if unclassified or unread else "complete", "papers": papers, "needs_reading": list(unread.values()), "needs_classification": unclassified}


# Store the records of a SciX response as one search run, with a brief of each record's source metadata and abstract
#   payload          : SciX response with response.numFound and response.docs; a full-text manifest comes as a one-record response
#   query            : query text recorded for the run
#   parameters       : request parameters recorded for the run; a fetch or import adds fulltext.prepared_article of its manifest
#   collections      : collection paths every captured paper joins
#   roles            : writing roles every captured paper receives
#   refresh_metadata : whether the record's metadata replaces a stored paper's
#   return           : run id, number of distinct papers, identifiers of those already read, and what the run still owes
def store_search_run(connection, payload, *, query, parameters, collections=(), roles=(), refresh_metadata=True):

    # Check the response and every record before the first write; each record becomes a manifest with its first title, and
    # with the arXiv IDs and alternate bibcodes that its identifier list adds
    response = literature_db.require_mapping(payload, "SciX search response").get("response")
    if not isinstance(response, dict) or not isinstance(response.get("docs"), list): raise literature_db.LiteratureError("SciX search response requires response.docs.", 2)
    count = response.get("numFound")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0: raise literature_db.LiteratureError("SciX search response requires a nonnegative numFound.", 2)
    prepared = []  # (manifest, aliases) of each record
    for record in response["docs"]:
        manifest                      = literature_db.require_mapping(record, "SciX record")
        identifiers                   = fulltext.list_value(manifest.get("identifier"))
        manifest["title"]             = fulltext.first_value(manifest.get("title"))
        manifest["arxiv_ids"]         = fulltext.arxiv_ids_in(identifiers) + fulltext.list_value(manifest.get("arxiv_ids"))
        manifest["alternate_bibcode"] = fulltext.list_value(manifest.get("alternate_bibcode")) + [item for item in identifiers if BIBCODE_PATTERN.fullmatch(item)]
        prepared.append((manifest, literature_db.validate_paper_metadata(manifest)))
    now      = fulltext.utc_now()
    captured = []

    # Store the run and its records within the caller's transaction
    run_id = connection.execute("INSERT INTO search_runs(query, parameters_json, num_found, returned_count, created_at) VALUES (?, ?, ?, ?, ?)", (query, literature_db.json_text(parameters), count, len(prepared), now)).lastrowid
    for position, (manifest, aliases) in enumerate(prepared):
        paper_id    = literature_db.upsert_paper(connection, manifest, aliases, refresh_metadata=refresh_metadata)
        snapshot    = {key: manifest.get(key) for key in SNAPSHOT_FIELDS}
        source_hash = literature_db.stable_digest(snapshot)
        level       = "abstract" if str(snapshot.get("abstract") or "").strip() else "metadata"
        connection.execute("INSERT INTO briefs(paper_id, source_hash, source_json, evidence_level, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(paper_id, source_hash) DO UPDATE SET updated_at = excluded.updated_at", (paper_id, source_hash, literature_db.json_text(snapshot), level, now, now))
        brief_id = connection.execute("SELECT id FROM briefs WHERE paper_id = ? AND source_hash = ?", (paper_id, source_hash)).fetchone()[0]
        connection.execute("INSERT OR IGNORE INTO search_hits VALUES (?, ?, ?, ?)", (run_id, paper_id, brief_id, position))
        annotate_paper(connection, paper_id, collections=collections, roles=roles)
        captured.append({"paper_id": paper_id, "identifier": manifest.get("bibcode") or aliases[0][1]})
        literature_db.reindex_paper_documents(connection, paper_id)

    # Report the papers already read and the digests and topics the run owes
    unique       = list({item["paper_id"]: item for item in captured}.values())
    already_read = [item["identifier"] for item in unique if connection.execute("SELECT 1 FROM versions v JOIN digests d ON d.version_id = v.id WHERE v.paper_id = ?", (item["paper_id"],)).fetchone()]
    report       = completion_report(connection, run_id=run_id)
    owed         = [f"Record what you read of the {article['version_kind']} version of {article['identifier']}: ingest --manifest \"{article['manifest_path']}\" --digest <digest.json>." for article in report["needs_reading"]]
    owed        += [f"Assign a topic to {paper['identifier']}: annotate --collection <topic path>." for paper in report["needs_classification"]]

    return {"status": "captured", "run_id": run_id, "captured": len(unique), "already_read": already_read, "owed": owed}


# Capture one search response as an atomic run; options are the arguments of store_search_run.
def capture_search(connection, payload, **options):

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        return store_search_run(connection, payload, **options)


# Capture what a search, fetch, or import retrieved in the library that --library-dir names, else the default library
#   capture : keyword arguments of capture_search
#   return  : the capture_search report, or {"status": "failed", "error": message} when the library cannot store the records
def capture_in_library(library_dir_value, environ, payload, **capture):

    library_dir = literature_db.resolve_library_dir(library_dir_value, environ)
    try:
        connection, _fts5 = literature_db.connect_library(library_dir)
        with closing(connection):
            return capture_search(connection, payload, **capture)
    except (literature_db.LiteratureError, sqlite3.Error, OSError, ValueError) as exc:
        return {"status": "failed", "error": str(exc)}


# SQL condition on collection_path for a collection and its descendants, with its parameters
# substr rather than LIKE, so that _ and % in a collection name match only themselves
def collection_condition(path):

    return "(collection_path = ? OR substr(collection_path, 1, ?) = ?)", (path, len(path) + 1, path + "/")


# Nested collection tree; each node counts the distinct papers in it and its descendants
def collection_tree(connection):

    nodes = {}
    roots = []
    for row in connection.execute("SELECT * FROM collections ORDER BY path"):
        condition, params = collection_condition(row["path"])
        node              = dict(row)
        count             = connection.execute(f"SELECT COUNT(DISTINCT paper_id) FROM paper_collections WHERE {condition}", params).fetchone()[0]
        node.update(name=row["path"].rsplit("/", 1)[-1], count=count, children=[])
        nodes[node["path"]] = node
    for node in nodes.values():
        if node["parent"] in nodes:
            nodes[node["parent"]]["children"].append(node)
        else:
            roots.append(node)

    return {"count": len(nodes), "collections": roots}


# Whether a paper is in the collection or one of its descendants, has the writing role, and has the tag; an empty filter passes
def matches_organization(connection, paper_id, *, collection=None, role=None, tag=None):

    if collection:
        condition, params = collection_condition(collection)
        if not connection.execute(f"SELECT 1 FROM paper_collections WHERE paper_id = ? AND {condition}", (paper_id, *params)).fetchone(): return False
    for value, table, column in ((role, "paper_roles", "role"), (tag, "paper_tags", "tag")):
        if value and not connection.execute(f"SELECT 1 FROM {table} WHERE paper_id = ? AND {column} = ?", (paper_id, value)).fetchone(): return False

    return True


# Search rows from stored metadata: every paper whose metadata matches all query terms as literature_db.term_pattern does
# search_library appends them after its digest matches; the summary and fulltext scopes, which only a digest covers,
# fts searches, and topic filters return []
def brief_search_results(connection, query, *, scope="all", mode="terms", topics=(), year_from=None, year_to=None):

    if scope in {"summary", "fulltext"} or mode == "fts" or topics: return []
    patterns               = [literature_db.term_pattern(term) for term in literature_db.query_terms(query, mode)]
    conditions, parameters = literature_db.year_conditions(year_from, year_to)
    where_sql              = "" if not conditions else "WHERE " + " AND ".join(conditions)
    results                = []
    for paper in connection.execute(f"SELECT * FROM papers p {where_sql} ORDER BY year DESC, title", parameters):
        metadata = "\n".join(str(paper[field] or "") for field in ("title", "authors_json", "abstract", "bibcode", "metadata_json"))
        if not all(pattern.search(metadata) for pattern in patterns): continue
        brief = latest_brief(connection, paper["id"])
        results.append(
            {
                "paper_id"       : paper["id"],
                "bibcode"        : paper["bibcode"],
                "title"          : paper["title"],
                "year"           : paper["year"],
                "pub"            : paper["pub"],
                "version_id"     : None,
                "version_kind"   : None,
                "reading_status" : brief["evidence_level"] if brief else "metadata",
                "snippet"        : str(paper["abstract"] or "")[:BRIEF_SNIPPET_CHARS],
                "facets"         : [],
                "matched_facets" : [],
                "matched_topics" : [],
                "score"          : 0.0,
            }
        )

    return results


# Papers of a search or listing that pass the organization and reading-status filters, sorted; browse pages them, and the
# filtered export of library_web takes their ids
#   query         : search text for literature_db.search_library; empty lists every paper with literature_db.list_library
#   collection    : keep papers in this collection or its descendants
#   role, tag     : keep papers with this writing role or tag
#   status        : keep papers with this reading_status
#   sort          : year-desc, year-asc, title, recent (latest added first), or relevance (search order)
#   uncategorized : keep only papers in no collection
#   return        : the result rows of the search or the listing that pass, in the sort order
# scope, mode, topics, year_from, and year_to pass to the search or the listing
def browse_matches(connection, fts5, *, query="", collection=None, role=None, tag=None, status=None, scope="all", mode="terms", topics=(), year_from=None, year_to=None, sort="year-desc", uncategorized=False):

    # Candidates: every paper the search or the listing returns
    if sort not in {"year-desc", "year-asc", "title", "recent", "relevance"}: raise literature_db.LiteratureError("Unknown sort order.", 2)
    total_papers = connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    filters      = {"topics": topics, "year_from": year_from, "year_to": year_to, "limit": max(1, total_papers)}
    if query.strip():
        candidates = literature_db.search_library(connection, fts5, query, scope=scope, mode=mode, **filters)["results"]
    else:
        candidates = literature_db.list_library(connection, **filters)["results"]

    # Filter by organization and reading status
    matches = []
    for item in candidates:
        paper_id = item["paper_id"]
        if not matches_organization(connection, paper_id, collection=collection, role=role, tag=tag): continue
        if status and item.get("reading_status") != status: continue
        if uncategorized and connection.execute("SELECT 1 FROM paper_collections WHERE paper_id = ?", (paper_id,)).fetchone(): continue
        matches.append(item)

    # Sort; relevance keeps the search order
    if sort == "title":
        matches.sort(key=lambda item: (item["title"].casefold(), item["paper_id"]))
    elif sort == "recent":
        added = dict(connection.execute("SELECT id, created_at FROM papers").fetchall())  # paper id -> time it was added
        matches.sort(key=lambda item: (added[item["paper_id"]], item["paper_id"]), reverse=True)
    elif sort in {"year-desc", "year-asc"}:
        sign = -1 if sort == "year-desc" else 1
        matches.sort(key=lambda item: (item["year"] is None, sign * (item["year"] or 0), item["title"].casefold()))

    return matches


# Browse the library: one page of browse_matches, each row with its authors, brief, snippet, and organization
#   filters : keyword arguments of browse_matches
#   return  : number of matching papers, offset, limit, and the rows offset:offset + limit
def browse(connection, fts5, *, limit=30, offset=0, **filters):

    matches = browse_matches(connection, fts5, **filters)
    results = []
    for item in matches[offset : offset + limit]:
        paper          = connection.execute("SELECT bibcode, canonical_key, authors_json, abstract, created_at FROM papers WHERE id = ?", (item["paper_id"],)).fetchone()
        preferred      = literature_db.preferred_version(connection, item["paper_id"])
        digest_summary = json.loads(preferred["digest_json"])["overview"].get("summary", "") if preferred and preferred["digest_json"] else ""
        results.append(
            {
                **item,
                "authors"    : json.loads(paper["authors_json"]),
                "identifier" : paper_identifier(paper),
                "brief"      : brief_value(latest_brief(connection, item["paper_id"])),
                "snippet"    : item.get("snippet") or digest_summary or str(paper["abstract"] or "")[:BRIEF_SNIPPET_CHARS],
                "added_at"   : paper["created_at"],
                **paper_organization(connection, item["paper_id"]),
            }
        )

    return {"count": len(matches), "offset": offset, "limit": limit, "results": results}


# Value as BibTeX text: whitespace collapsed and the characters special to BibTeX and LaTeX escaped
def bibtex_escape(value):

    return " ".join(str(value).split()).translate(BIBTEX_ESCAPES)


# SciX text (a title, journal, or author name with HTML tags and character references) as escaped BibTeX text: <sup> and <sub>
# become \textsuperscript and \textsubscript, <p> and <br> a space, other tags are dropped, and character references are decoded
def bibtex_markup(value):

    parts = []
    depth = 0  # \textsuperscript and \textsubscript groups still open
    for index, piece in enumerate(SCIX_TAG_PATTERN.split(value)):
        # Text and tags alternate, text first
        if index % 2 == 0:
            parts.append(html.unescape(piece).translate(BIBTEX_ESCAPES))
            continue
        tag = re.match(r"<(/?)(sup|sub|p|br)\b", piece, re.IGNORECASE)
        if not tag: continue
        name = tag[2].lower()
        if name in {"p", "br"}:
            parts.append(" ")
        elif not tag[1]:
            parts.append(r"\textsuperscript{" if name == "sup" else r"\textsubscript{")
            depth += 1
        elif depth:
            parts.append("}")
            depth -= 1

    return " ".join(("".join(parts) + "}" * depth).split())


# BibTeX text of one field value, escaped; the SciX text of author, title, and journal is converted by bibtex_markup
#   author : list of names in SciX style, the first BIBTEX_MAX_AUTHORS and then others (et al.); a collaboration or other name
#            without a "Last, First" comma is braced so BibTeX keeps it whole even when it contains "and"
#   title  : braced again to keep its case
def bibtex_value(name, value):

    if name == "title": return "{" + bibtex_markup(value) + "}"
    if name == "journal": return bibtex_markup(value)
    if name != "author": return bibtex_escape(value)
    names = [bibtex_markup(item) if "," in item else "{" + bibtex_markup(item) + "}" for item in value[:BIBTEX_MAX_AUTHORS]]
    if len(value) > BIBTEX_MAX_AUTHORS: names.append("others")

    return " and ".join(names)


# BibTeX entry of a paper: the cached SciX entry while its key is the paper's current bibcode, else one built from stored metadata
#   return : paper_id, citekey, bibtex, source (ads or stored-metadata), and fetched_at
def citation_for_paper(connection, paper_id):

    # Cached SciX entry
    paper = connection.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
    if paper is None: raise literature_db.LiteratureError("Unknown paper.", 2)
    cached = connection.execute("SELECT * FROM citations WHERE paper_id = ?", (paper_id,)).fetchone()
    if cached and cached["citekey"] == paper["bibcode"]: return dict(cached)

    # Key: the bibcode, else the arXiv ID, else the publisher DOI
    brief    = latest_brief(connection, paper_id)
    snapshot = json.loads(brief["source_json"]) if brief else {}
    metadata = json.loads(paper["metadata_json"])
    aliases  = literature_db.paper_aliases(connection, paper_id)
    bibcode  = paper["bibcode"]
    doi      = next((item["value"] for item in aliases if item["kind"] == "doi" and not item["value"].lower().startswith(fulltext.ARXIV_DOI_PREFIX)), None)
    arxiv_id = next((item["value"] for item in aliases if item["kind"] == "arxiv"), None)
    if not (bibcode or doi or arxiv_id):
        # A paper known only by bibcodes that are not its current one (a capture of records without a bibcode field) or by an
        # arXiv DOI whose suffix is not an arXiv ID cites that identifier; aliases sort by kind, so a bibcode comes first
        if aliases[0]["kind"] == "bibcode":
            bibcode = aliases[0]["value"]
        else:
            doi = aliases[0]["value"]
    key = re.sub(r"[\s,{}\\]", "-", bibcode or (f"arxiv:{arxiv_id}" if arxiv_id else f"doi:{doi}"))

    # Fields from the stored paper; locators from its metadata, else from its latest brief's source; the link goes to the SciX
    # abstract page, else to the DOI, else to the arXiv abstract
    authors = [" ".join(str(name).split()) for name in json.loads(paper["authors_json"]) if str(name).strip()]
    fields  = {"title": paper["title"], "author": authors or None, "year": paper["year"], "journal": paper["pub"], "doi": doi}
    for field, name in BIBTEX_LOCATOR_FIELDS.items():
        value        = metadata.get(field) or snapshot.get(field)
        fields[name] = ", ".join(fulltext.list_value(value)) if isinstance(value, list) else value
    if arxiv_id: fields.update(eprint=arxiv_id, archivePrefix="arXiv")
    if bibcode: fields["url"] = "https://scixplorer.org/abs/" + quote(bibcode, safe="") + "/abstract"
    elif doi: fields["url"] = "https://doi.org/" + quote(doi, safe="/")
    else: fields["url"] = "https://arxiv.org/abs/" + quote(arxiv_id, safe="/")
    entry_type = "article" if paper["pub"] and paper["doctype"] != "eprint" else "misc"
    body       = ",\n".join(f"  {name} = {{{bibtex_value(name, value)}}}" for name, value in fields.items() if value is not None and value != "")

    return {"paper_id": paper_id, "citekey": key, "source": "stored-metadata", "bibtex": f"% Generated from stored metadata; verify journal details for submission.\n@{entry_type}{{{key},\n{body}\n}}\n", "fetched_at": None}


# Fetch and cache the official SciX BibTeX entry of a paper, which must carry the paper's bibcode as its key
# A paper without a bibcode, or with a cached official entry under its current bibcode, is left as it is
def cache_ads_citation(connection, paper_id, token):

    bibcode = connection.execute("SELECT bibcode FROM papers WHERE id = ?", (paper_id,)).fetchone()["bibcode"]
    if not bibcode or connection.execute("SELECT 1 FROM citations WHERE paper_id = ? AND source = 'ads' AND citekey = ?", (paper_id, bibcode)).fetchone(): return
    # A GET of one bibcode answers with plain BibTeX text
    text    = ads_api.request_api("GET", "/export/bibtex/" + quote(bibcode, safe=""), token).body.decode("utf-8")
    matches = BIBTEX_ENTRY_PATTERN.findall(text)
    if len(matches) != 1 or matches[0] != bibcode: raise literature_db.LiteratureError("SciX citation response does not identify the requested bibcode.", 2)
    with connection:
        connection.execute(CITATION_UPSERT_SQL, (paper_id, matches[0], text, "ads", fulltext.utc_now()))


# BibTeX text of the selected papers, each once in the order given; refuses two entries with one key
def export_citations(connection, paper_ids):

    entries = [citation_for_paper(connection, paper_id) for paper_id in dict.fromkeys(paper_ids)]
    if len({entry["citekey"] for entry in entries}) != len(entries): raise literature_db.LiteratureError("Selected citations contain duplicate keys. Refresh their SciX citations.", 2)

    return "\n".join(entry["bibtex"].strip() for entry in entries) + ("\n" if entries else "")


# Cache the entries of an unedited SciX BibTeX export in one transaction
# Every entry key must be the current bibcode of one library paper, appear once, and open a complete entry with balanced
# braces; otherwise nothing is stored
def import_ads_citations(connection, text):

    matches = list(BIBTEX_ENTRY_PATTERN.finditer(text))
    if not matches: raise literature_db.LiteratureError("The SciX export contains no BibTeX entries.", 2)
    ends     = [match.start() for match in matches[1:]] + [len(text)]  # each entry runs to the start of the next
    now      = fulltext.utc_now()
    prepared = []
    seen     = set()
    for match, end in zip(matches, ends):
        key   = match.group(1)
        paper = literature_db.find_paper_by_identifier(connection, key)
        if paper is None or paper["bibcode"] != key or key in seen: raise literature_db.LiteratureError(f"SciX citation does not match one current library bibcode: {key}", 2)
        seen.add(key)
        entry = text[match.start() : end].strip()
        if not entry.endswith("}"): raise literature_db.LiteratureError(f"Incomplete BibTeX entry: {key}", 2)

        # Braces balance, skipping escaped characters
        depth   = 0
        escaped = False
        for char in entry:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth < 0: break
        if depth != 0: raise literature_db.LiteratureError(f"Unbalanced BibTeX entry: {key}", 2)
        prepared.append((paper["id"], key, entry + "\n", "ads", now))
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(CITATION_UPSERT_SQL, prepared)

    return {"status": "cached", "count": len(prepared), "source": "ads"}


# Register the catalog subcommands on literature_db.py's subparsers
def add_parser_commands(subparsers):

    capture = subparsers.add_parser("capture", help="store the records of a saved SciX response or full-text manifest")
    capture.add_argument("--results", required=True)
    capture.add_argument("--query")
    capture.add_argument("--collection", action="append", default=[])
    capture.add_argument("--role", choices=ads_api.WRITING_ROLES, action="append", default=[])
    check       = subparsers.add_parser("check", help="list the digests and topics that fetched articles still owe")
    check_scope = check.add_mutually_exclusive_group()
    check_scope.add_argument("--run-id", type=ads_api.positive_int)
    check_scope.add_argument("--recent", type=ads_api.positive_int, metavar="HOURS", help="cover every search and fetch captured in the last HOURS hours")
    organize = subparsers.add_parser("organize", help="apply a reviewed batch of topic classifications and tags")
    organize.add_argument("--annotations", required=True)
    import_cites = subparsers.add_parser("import-citations", help="cache an unedited SciX BibTeX export for existing papers")
    import_cites.add_argument("--bibtex", required=True)
    annotate = subparsers.add_parser("annotate", help="add collection memberships, tags, writing roles, and personal notes")
    annotate.add_argument("identifier")
    annotate.add_argument("--collection", action="append", default=[])
    annotate.add_argument("--tag", action="append", default=[])
    annotate.add_argument("--role", action="append", choices=ads_api.WRITING_ROLES, default=[])
    annotate.add_argument("--note", default="")
    collections = subparsers.add_parser("collections", help="show the nested personal collection tree")
    collections.add_argument("--create")
    collections.add_argument("--description", default="")
    runs = subparsers.add_parser("runs", help="show the query, counts, and time of each stored search or fetch")
    runs.add_argument("--limit", type=ads_api.positive_int, default=20)
    cites = subparsers.add_parser("citations", help="export cached BibTeX or fetch official SciX entries")
    cites.add_argument("identifiers", nargs="*")
    cites.add_argument("--collection")
    cites.add_argument("--all", action="store_true")
    cites.add_argument("--fetch", action="store_true")
    cites.add_argument("--output")


# Run a catalog subcommand on an open library connection
#   return : the command's result object, or the BibTeX text of citations without --output
def execute_command(args, connection, library_dir, environ, stdin):

    if args.command == "capture":
        payload = literature_db.load_json(args.results, stdin)
        query   = args.query or "imported search results"
        if not isinstance(payload, dict) or "response" in payload: return capture_search(connection, payload, query=query, parameters={"source": "import"}, collections=args.collection, roles=args.role)
        # The saved output of a fetch or import, or one of its manifests, is stored as the fetch stores it: one run per article,
        # with the article version it prepared, and nothing for an article it could not prepare (status error). A printed
        # result is a summary, so it is stored from the manifest its manifest_path names, which must still describe the copy
        # the result names; a manifest is stored as it is. Load the files before taking the write lock
        manifests = []
        for record in payload["results"] if isinstance(payload.get("results"), list) else [payload]:
            manifest = literature_db.require_mapping(record, "full-text result")
            if manifest.get("status") == "error": continue
            if "selected" not in manifest and manifest.get("manifest_path"):
                path, saved = Path(str(manifest["manifest_path"])), manifest.get("artifact_path")
                if not path.is_file(): raise literature_db.LiteratureError(f"The manifest {path} of a saved result no longer exists; fetch the article again.", 2)
                manifest = json.loads(path.read_text(encoding="utf-8"))
                current  = (manifest.get("selected") or {}).get("artifact_path")
                if current != saved: raise literature_db.LiteratureError(f"The manifest at {path} now describes another copy than the saved result, {current} in place of {saved}; fetch the article again.", 2)
            manifests.append(manifest)
        # A run records --query when it is given, else the identifier its article was fetched for
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            reports = [store_search_run(connection, {"response": {"numFound": 1, "docs": [manifest]}}, query=args.query or str(manifest.get("input") or query), parameters={"source": "import", **fulltext.prepared_article(manifest)}, collections=args.collection, roles=args.role, refresh_metadata=False) for manifest in manifests]
        return reports[0] if len(reports) == 1 else {"status": "captured", "runs": reports}
    if args.command == "check": return completion_report(connection, run_id=args.run_id, recent_hours=args.recent)
    if args.command == "organize": return organize_batch(connection, literature_db.load_json(args.annotations, stdin))
    if args.command == "import-citations": return import_ads_citations(connection, Path(args.bibtex).read_text(encoding="utf-8-sig"))
    if args.command == "annotate":
        paper = literature_db.find_paper_by_identifier(connection, args.identifier)
        if paper is None: raise literature_db.LiteratureError("Capture this paper before adding annotations.", 2)
        with connection:
            annotate_paper(connection, paper["id"], collections=args.collection, tags=args.tag, roles=args.role, note=args.note)
        return {"status": "annotated", "paper_id": paper["id"], **paper_organization(connection, paper["id"])}
    if args.command == "collections":
        if args.create:
            with connection:
                add_collection(connection, args.create, args.description)
        return collection_tree(connection)
    if args.command == "runs":
        rows = connection.execute("SELECT r.*, COUNT(h.paper_id) AS captured FROM search_runs r LEFT JOIN search_hits h ON h.run_id = r.id GROUP BY r.id ORDER BY r.id DESC LIMIT ?", (args.limit,))
        return {"results": [dict(row) for row in rows]}
    if args.command == "citations":
        if sum((bool(args.identifiers), bool(args.collection), args.all)) != 1: raise literature_db.LiteratureError("Select identifiers, --collection, or --all for citation export.", 2)
        if args.identifiers:
            papers = [literature_db.find_paper_by_identifier(connection, value) for value in args.identifiers]
            if any(paper is None for paper in papers): raise literature_db.LiteratureError("Every selected paper must exist in the local library.", 2)
            paper_ids = [paper["id"] for paper in papers]
        else:
            paper_ids = [row[0] for row in connection.execute("SELECT id FROM papers ORDER BY id") if matches_organization(connection, row[0], collection=args.collection)]
        if args.fetch:
            token = ads_api.resolve_token(environ)
            for paper_id in dict.fromkeys(paper_ids): cache_ads_citation(connection, paper_id, token)
        text = export_citations(connection, paper_ids)
        if args.output:
            output = Path(args.output).expanduser().resolve()
            if literature_db.path_is_within(output, library_dir): raise literature_db.LiteratureError("Citation output must be outside the managed library.", 2)
            fulltext.atomic_write_text(output, text)
            return {"status": "exported", "count": len(set(paper_ids)), "path": str(output)}
        return text

# fmt: on
