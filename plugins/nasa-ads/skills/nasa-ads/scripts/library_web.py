# fmt: off

# Read-only Web service for the personal literature library, listening on 127.0.0.1.
#   1. Reader: index.html, app.js, and style.css from the skill's assets directory.
#   2. JSON API: a page of papers, the collection tree, library statistics, and one paper's stored record.
#   3. Downloads: BibTeX of the selected or filtered papers, and a stored article file or its text after a hash check.
#   4. Service control: /api/service names the running instance; an authenticated POST to /api/service/stop shuts it down.
# A request must come from localhost and not from a page of another site; each API request opens the library read-only.
# Use: adslib.py calls make_server, sets control_token and control_instance on the server, and takes DEFAULT_PORT as the default --port.

import json, socket, sqlite3, secrets, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import fulltext, library_catalog, literature_db

DEFAULT_PORT      = 8765        # port of a new service unless --port names another
ASSETS            = Path(__file__).resolve().parent.parent / "assets"
ASSET_FILES       = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}  # URL path -> asset file and content type
QUERY_MAX_FIELDS  = 30          # query parameters one request may carry
QUERY_MAX_CHARS   = 1000        # characters of a search query
QUERY_INTEGER_MAX = 1000000000  # largest offset or record id
YEAR_MAX          = 9999        # largest year_from or year_to
PAGE_PAPERS       = 30          # papers on a page of /api/papers when the request names no limit
PAGE_MAX_PAPERS   = 100         # papers on a page of /api/papers at most
EXPORT_MAX_PAPERS = 2000        # papers one BibTeX export may select; app.js disables export above the same number
RESPONSE_HEADERS  = {
    "Cache-Control"                : "no-store",
    "X-Content-Type-Options"       : "nosniff",
    "Referrer-Policy"              : "no-referrer",
    "Cross-Origin-Resource-Policy" : "same-origin",
    "Content-Security-Policy"      : "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


# One value of a query parameter, or default when the request leaves it out; a repeated parameter is an error
def query_value(params, key, default=None):

    items = params.get(key, [default])
    if len(items) != 1: raise ValueError("Each parameter accepts one value.")

    return items[0]


# Integer query parameter between 0 and maximum, or default when the request leaves it out
def query_integer(params, key, default, maximum=QUERY_INTEGER_MAX):

    result = int(query_value(params, key, str(default)))
    if not 0 <= result <= maximum: raise ValueError("Parameter is outside its permitted range.")

    return result


# Search text, scope, and filters of a /api/papers or filtered /api/citations request, as library_catalog.browse_matches takes them
def browse_filters(params):

    query = query_value(params, "query", "")
    if len(query) > QUERY_MAX_CHARS: raise ValueError("Search query is too long.")
    scope = query_value(params, "scope", "all")
    if scope not in literature_db.SCOPE_COLUMNS: raise ValueError("Unknown search scope.")

    return {
        "query"         : query,
        "scope"         : scope,
        "collection"    : query_value(params, "collection"),
        "role"          : query_value(params, "role"),
        "tag"           : query_value(params, "tag"),
        "status"        : query_value(params, "status"),
        "year_from"     : query_integer(params, "year_from", 0, YEAR_MAX) or None,
        "year_to"       : query_integer(params, "year_to", 0, YEAR_MAX) or None,
        "uncategorized" : query_value(params, "uncategorized", "0") == "1",
    }


# Request handler of the library service; self.server is the LibraryHTTPServer it runs under
class LibraryRequestHandler(BaseHTTPRequestHandler):

    server_version = "NASA-ADS-Library"

    # Requests are not logged
    def log_message(self, _format, *_args):

        return

    # Send a response body with the service's security headers; a filename makes it a download
    def send_content(self, body, content_type, status=200, filename=None):

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in RESPONSE_HEADERS.items(): self.send_header(name, value)
        if filename: self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    # Send a JSON response
    def send_json(self, payload, status=200):

        self.send_content(json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    # Stop the service on an authenticated request; the service accepts no other POST, since it only reads the library
    def do_POST(self):

        if self.path != "/api/service/stop":
            self.send_json({"error": "Library writes are unavailable over HTTP."}, 501)
            return
        # Only the launcher holding the control token stops the service, sending to 127.0.0.1 directly rather than from a page
        token      = self.server.control_token
        direct     = self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}" and self.headers.get("Origin") is None and self.headers.get("Sec-Fetch-Site") is None
        authorized = bool(token) and secrets.compare_digest(self.headers.get("Authorization", "").encode("utf-8"), f"Bearer {token}".encode("utf-8"))
        if not (direct and authorized):
            self.send_json({"error": "Authenticated local service control required."}, 403)
            return
        self.send_json({"status": "stopping"})
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    # Serve the reader, the service identity, and the read-only API
    def do_GET(self):

        # 1. Localhost only, and no page of another origin or site
        port    = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "") not in allowed:
            self.send_json({"error": "Localhost access is required."}, 403)
            return
        origin = self.headers.get("Origin")
        if origin and origin not in {"http://" + value for value in allowed}:
            self.send_json({"error": "Cross-origin access is disabled."}, 403)
            return
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.send_json({"error": "Cross-site access is disabled."}, 403)
            return

        # 2. Service identity and reader assets
        url         = urlsplit(self.path)
        library_dir = self.server.library_dir
        if url.path == "/api/service":
            self.send_json({"instance": self.server.control_instance})
            return
        if url.path in ASSET_FILES:
            filename, content_type = ASSET_FILES[url.path]
            self.send_content((ASSETS / filename).read_bytes(), content_type + "; charset=utf-8")
            return

        # 3. API on a read-only connection; bad parameters answer 400 and an unreadable library 503
        connection = None
        try:
            params           = parse_qs(url.query, max_num_fields=QUERY_MAX_FIELDS)
            connection, fts5 = literature_db.connect_library_readonly(library_dir, allow_missing=True)
            if url.path == "/api/papers":
                result = library_catalog.browse(
                    connection,
                    fts5,
                    limit  = max(1, query_integer(params, "limit", PAGE_PAPERS, PAGE_MAX_PAPERS)),
                    offset = query_integer(params, "offset", 0),
                    sort   = query_value(params, "sort", "year-desc"),
                    **browse_filters(params),
                )
            elif url.path == "/api/collections":
                result = library_catalog.collection_tree(connection)
            elif url.path == "/api/stats":
                result                  = literature_db.library_stats(connection, fts5, library_dir)
                result["uncategorized"] = connection.execute("SELECT COUNT(*) FROM papers p WHERE NOT EXISTS (SELECT 1 FROM paper_collections c WHERE c.paper_id = p.id)").fetchone()[0]
                result["roles"]         = {row[0]: row[1] for row in connection.execute("SELECT role, COUNT(*) FROM paper_roles GROUP BY role")}
            elif url.path == "/api/paper":
                paper = connection.execute("SELECT * FROM papers WHERE id = ?", (query_integer(params, "id", 0),)).fetchone()
                if paper is None:
                    self.send_json({"error": "Paper not found."}, 404)
                    return
                result                         = literature_db.show_paper(connection, library_catalog.paper_identifier(paper))
                preferred                      = literature_db.preferred_version(connection, paper["id"])
                result["preferred_version_id"] = preferred["id"] if preferred else None
            elif url.path == "/api/citations":
                # The papers named by ids, else every paper of the filtered view
                raw_ids = query_value(params, "ids", "")
                if query_value(params, "view") == "filtered" and not raw_ids:
                    selected = library_catalog.browse_matches(connection, fts5, **browse_filters(params))
                    if not 1 <= len(selected) <= EXPORT_MAX_PAPERS: raise ValueError(f"Select between 1 and {EXPORT_MAX_PAPERS} papers for export.")
                    raw_ids = ",".join(str(item["paper_id"]) for item in selected)
                ids = raw_ids.split(",")
                if not 1 <= len(ids) <= EXPORT_MAX_PAPERS or not all(item.isdecimal() for item in ids): raise ValueError(f"Select 1-{EXPORT_MAX_PAPERS} paper IDs.")
                body = library_catalog.export_citations(connection, [int(item) for item in ids]).encode("utf-8")
                self.send_content(body, "text/plain; charset=utf-8", filename="literature.bib")
                return
            elif url.path == "/api/artifact":
                # A stored article file or its extracted text, inside the object store and matching its recorded hash
                version = connection.execute("SELECT * FROM versions WHERE id = ?", (query_integer(params, "version", 0),)).fetchone()
                kind    = query_value(params, "kind", "text")
                if version is None or kind not in {"text", "article"}: raise ValueError("Choose an existing article version and artifact kind.")
                path_value = version["text_path"] if kind == "text" else version["artifact_path"]
                path       = Path(path_value or "")
                if not path_value or not literature_db.path_is_within(path, library_dir / "objects") or not path.is_file(): raise ValueError("Stored artifact is unavailable.")
                expected = version["text_sha256"] if kind == "text" else version["sha256"]
                if fulltext.sha256_file(path) != expected: raise ValueError("Stored artifact failed integrity verification.")
                extension    = ".txt" if kind == "text" else path.suffix
                content_type = "application/pdf" if extension == ".pdf" else "text/plain; charset=utf-8"
                self.send_content(path.read_bytes(), content_type, filename=f"article-{version['id']}{extension}")
                return
            else:
                self.send_json({"error": "Page not found."}, 404)
                return
            self.send_json(result)
        except (ValueError, literature_db.LiteratureError, fulltext.FullTextError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except (sqlite3.Error, OSError):
            self.send_json({"error": "The local library is unavailable. Run the library audit for details."}, 503)
        finally:
            if connection is not None: connection.close()


# HTTP server of the library service; library_dir is the library it serves
class LibraryHTTPServer(ThreadingHTTPServer):

    # On Windows SO_REUSEADDR lets two servers bind one listening port; exclusive binding there makes launcher ownership
    # and port collisions reliable
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")
    control_token       = ""    # bearer token for /api/service/stop, set by adslib; empty refuses every stop request
    control_instance    = None  # instance id /api/service reports, set by adslib

    # Listen on 127.0.0.1:port for the library at library_dir
    def __init__(self, library_dir, port):

        self.library_dir = library_dir
        super().__init__(("127.0.0.1", port), LibraryRequestHandler)

    # Bind with SO_EXCLUSIVEADDRUSE where the platform offers it
    def server_bind(self):

        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"): self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


# Library service bound to 127.0.0.1:port, where port 0 picks a free port
# An existing library must open read-only first; a fresh install browses an empty library without creating a database
def make_server(library_dir, port):

    if not 0 <= port <= 65535: raise literature_db.LiteratureError("Port must be between 0 and 65535.", 2)
    connection, _fts = literature_db.connect_library_readonly(library_dir, allow_missing=True)
    connection.close()

    return LibraryHTTPServer(library_dir, port)

# fmt: on
