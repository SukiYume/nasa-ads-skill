# fmt: off

# Fixtures shared by the test modules. This is not a test module: unittest discovery collects only test*.py.
#   1. SCRIPTS_DIR goes on sys.path, so the test modules import the bundled scripts by name.
#   2. PAPER, the sample paper of the suite, with its discovered metadata (paper_metadata), complete digest (sample_digest),
#      and fetch manifest (sample_manifest).
#   3. Network stand-ins: FakeResponse and RecordingOpener replace urllib, serve() runs a local HTTP server for one test.
#   4. LibraryTestCase gives each test a fresh library and the ingest and lookup steps on it.
# Used by: test_ads_api.py, test_adslib.py, test_catalog.py, test_fulltext.py, and test_literature_db.py, which import it
# before the scripts.

import io, sys, hashlib, tempfile, threading, unittest
from email.message import Message
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "plugins" / "nasa-ads" / "skills" / "nasa-ads" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import literature_db

# The sample paper of the suite as SciX describes it; source records, manifests, and discovery results derive from it
PAPER = {
    "bibcode"        : "2023ApJ...955..142Z",
    "title"          : "FAST Observations of FRB 20220912A",
    "author"         : ["Zhang, Y. K.", "Li, D."],
    "abstract"       : "FAST observations measure burst statistics and circular polarization.",
    "year"           : "2023",
    "pubdate"        : "2023-09-00",
    "pub"            : "The Astrophysical Journal",
    "doctype"        : "article",
    "volume"         : "955",
    "issue"          : "2",
    "page"           : "142",
    "doi"            : "10.3847/1538-4357/aced0b",   # DOI of the journal article
    "arxiv_id"       : "2304.14665",
    "arxiv_doi"      : "10.48550/arXiv.2304.14665",  # DOI that arXiv gives the preprint
    "property"       : ["REFEREED", "OPENACCESS"],
    "citation_count" : 122,
    "read_count"     : 266,
}

# Prepared text of the sample article that sample_manifest stores by default
MANIFEST_TEXT = "This full article contains a unique micropulse avalanche discussion.\nIt also reports waiting times, spectral bandwidth, and polarization."


# Complete schema 4 reading of the sample paper with two facets
#   facets : facets in place of the default activity and polarization facets
#   return : the digest; facet methods missing from digest.methods are added there and values get status measured,
#            because validation requires both
def sample_digest(*, facets=None):

    default_facets = [
        {
            "key"      : "activity-event-rate",
            "label"    : "活跃性与事件率",
            "aliases"  : ["activity", "burst rate", "event rate", "事件率"],
            "summary"  : "The source was highly active during the observing campaign.",
            "keywords" : ["repeater", "rate"],
            "findings" : [
                {
                    "statement"  : "The campaign detected 1076 bursts and reached 390 per hour.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.1", "figure": "1"},
                    "quote"      : "we detected 1076 bursts in total",
                    "values"     : [{"name": "burst count", "value": 1076, "unit": "bursts"}, {"name": "maximum rate", "value": 390, "unit": "hr^-1"}],
                    "keywords"   : ["burst count", "maximum event rate"],
                },
                {
                    "statement"  : "The activity varied strongly between sessions.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.1", "table": "1"},
                    "quote"      : "the burst rate varied strongly between sessions",
                    "values"     : [],
                    "keywords"   : ["session variability"],
                },
            ],
            "methods": ["burst search"],
        },
        {
            "key"      : "circular-polarization",
            "label"    : "圆偏振属性",
            "aliases"  : ["circular polarization", "Stokes V", "圆偏振"],
            "summary"  : "Many bursts showed strong and morphologically complex circular polarization.",
            "keywords" : ["polarimetry", "radiation mechanism"],
            "findings" : [
                {
                    "statement"  : "Circular polarization can reverse sign across time or frequency.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.3", "figure": "9"},
                    "quote"      : "circular polarization reverses sign",
                    "values"     : [],
                    "keywords"   : ["sign reversal", "time-frequency morphology"],
                },
                {
                    "statement"  : "The high-quality RM sample remained near zero.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.3", "figure": "1"},
                    "quote"      : "the rotation measure stays close to zero",
                    "values"     : [{"name": "mean RM", "value": -0.08, "unit": "rad m^-2"}],
                    "keywords"   : ["rotation measure"],
                },
            ],
            "methods": ["RM synthesis"],
        },
    ]
    chosen_facets = facets if facets is not None else default_facets
    gists         = {
        "1"   : "Repeater activity and polarization constrain emission models.",
        "2"   : "FAST L-band observing setup and the burst search.",
        "3.1" : "Burst detections and the event rate across sessions.",
        "3.2" : "Waiting times and spectral bandwidths of the bursts.",
        "3.3" : "Polarization measurements and rotation measures.",
        "4"   : "Implications for the emission mechanism and the local environment.",
        "5"   : "Summary of the campaign and its main results.",
    }
    digest = {
        "schema_version"     : literature_db.DIGEST_SCHEMA_VERSION,
        "language"           : "zh-CN",
        "overview"           : {
            "tldr"        : "FAST measured the activity and polarization of FRB 20220912A.",
            "summary"     : "FAST measured burst statistics and polarization for FRB 20220912A.",
            "questions"   : ["What controls repeater activity?", "What do the polarization measurements imply?"],
            "study_types" : ["observational"],
        },
        "keywords"           : ["fast radio burst", "FAST", "FRB 20220912A"],
        "entities"           : [{"name": "FRB 20220912A", "type": "source", "description": "An active localized repeater.", "aliases": ["FRB20220912A"]}],
        "datasets"           : [
            {
                "name"        : "FAST 2022 campaign",
                "type"        : "observation",
                "description" : "Seventeen FAST L-band observations at 1-1.5 GHz in 2022 October-December, yielding 1076 bursts.",
                "identifiers" : ["ScienceDB 10.57760/sciencedb.08058"],
            }
        ],
        "methods"            : [
            {"name": "burst search", "description": "A classifier cross-checked with PRESTO detects bursts."},
            {"name": "RM synthesis", "description": "Faraday rotation fitting of calibrated spectra."},
        ],
        "facets"             : chosen_facets,
        "global_limitations" : ["The observations cover only the FAST L band."],
        "assessment"         : [],
        "data_products"      : [{"name": "Burst property table", "type": "table", "url": "https://doi.org/10.57760/sciencedb.08058", "availability": "Machine-readable table", "locator": "Table 1"}],
        "reading"            : {"status": "full", "sections": [{"heading": heading, "gist": gist} for heading, gist in gists.items()], "notes": "Publisher HTML was read in full."},
    }
    known_methods = {method["name"].casefold() for method in digest["methods"]}
    for facet in digest["facets"]:
        for name in facet.get("methods", []):
            if name.casefold() not in known_methods:
                digest["methods"].append({"name": name})
                known_methods.add(name.casefold())
        for finding in facet["findings"]:
            for value in finding.get("values", []): value.setdefault("status", "measured")

    return digest


# Bibliographic fields of the sample paper as fulltext.py discover() reports them for a bibcode request;
# SciX lists the DOIs of both the article and the preprint
def paper_metadata():

    return {
        "input"                 : PAPER["bibcode"],
        "input_type"            : "bibcode",
        "normalized_identifier" : PAPER["bibcode"],
        "bibcode"               : PAPER["bibcode"],
        "title"                 : PAPER["title"],
        "author"                : list(PAPER["author"]),
        "abstract"              : PAPER["abstract"],
        "doi"                   : [PAPER["doi"], PAPER["arxiv_doi"]],
        "arxiv_ids"             : [PAPER["arxiv_id"]],
        "property"              : list(PAPER["property"]),
        "doctype"               : PAPER["doctype"],
        "year"                  : PAPER["year"],
        "pub"                   : PAPER["pub"],
        "citation_count"        : PAPER["citation_count"],
        "read_count"            : PAPER["read_count"],
    }


# Write publisher.html (body) and publisher.txt (text_body) into root and return the manifest of a fetch of the sample paper
# that selects them as its published HTML
def sample_manifest(root, *, body=b"<html>article one</html>", text_body=MANIFEST_TEXT):

    artifact = root / "publisher.html"
    text     = root / "publisher.txt"
    artifact.write_bytes(body)
    text.write_text(text_body, encoding="utf-8")
    artifact_hash = hashlib.sha256(body).hexdigest()

    return {
        "tool_version"          : "1.12.0",
        "status"                : "fulltext",
        "created_at"            : "2026-08-25T00:00:00Z",
        **paper_metadata(),
        "selected"              : {
            "candidate"     : {"source": "publisher", "version": "published", "format": "html"},
            "actual_format" : "html",
            "final_url"     : "https://example.org/article",
            "artifact_path" : str(artifact),
            "text_path"     : str(text),
            "sha256"        : artifact_hash,
            "retrieved_at"  : "2026-08-25T00:00:00Z",
            "status"        : "fulltext",
            "statistics"    : {"words": 7000, "pages": None},
        },
        "warnings": [],
    }


# Stand-in for a urllib response: each opening reads body from the start, read(size) serves it in chunks,
# geturl() reports url as the final URL, and headers is an email Message built from the headers dict
class FakeResponse:

    def __init__(self, body, headers=None, url="https://example.org/paper"):

        self.body    = io.BytesIO(body)
        self.url     = url
        self.headers = Message()
        for name, value in (headers or {}).items(): self.headers[name] = value

    def read(self, size=-1):

        return self.body.read(size)

    def geturl(self):

        return self.url

    def __enter__(self):

        self.body.seek(0)  # An opener may answer several requests with this one response

        return self

    def __exit__(self, *_args):

        return None


# Stand-in for the urllib opener: records each request and its timeout and answers with the given responses in turn,
# repeating the last one; a response that is an exception is raised instead of returned
class RecordingOpener:

    def __init__(self, *responses):

        self.responses = responses
        self.requests  = []
        self.timeouts  = []

    def __call__(self, request, timeout):

        self.requests.append(request)
        self.timeouts.append(timeout)
        response = self.responses[min(len(self.requests), len(self.responses)) - 1]
        if isinstance(response, Exception): raise response

        return response


# Serve server from a daemon thread until test ends; return server
def serve(test, server):

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(thread.join, 5)
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)

    return server


# Test case with a fresh library under a temporary root: self.library opened as self.connection (FTS5 available when self.fts5),
# and self.source for the files of a fetch
class LibraryTestCase(unittest.TestCase):

    def setUp(self):

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root    = Path(temporary.name)
        self.library = self.root / "library"
        self.source  = self.root / "source"
        self.source.mkdir()
        self.connection, self.fts5 = literature_db.connect_library(self.library)
        self.addCleanup(lambda: self.connection.close())  # A test may reopen the library as self.connection

    # Ingest manifest and digest (defaults: sample_manifest in self.source and sample_digest), accepting digest warnings
    def ingest(self, manifest=None, digest=None, *, merge=False, replace_digest=False):

        return literature_db.ingest_record(self.connection, self.library, manifest or sample_manifest(self.source), literature_db.validate_digest(digest or sample_digest()), merge=merge, replace_digest=replace_digest, accept_warnings=True)

    # Look up identifier (default: the sample paper)
    #   topics         : topics the stored reading must cover
    #   artifact_hash  : hash of the artifact the caller holds, compared with the stored version
    #   include_digest : add the stored digest to the result
    def lookup(self, identifier=PAPER["bibcode"], *, topics=(), artifact_hash=None, include_digest=False):

        return literature_db.lookup_one(self.connection, identifier, topics=list(topics), artifact_hash=artifact_hash, include_digest=include_digest)

# fmt: on
