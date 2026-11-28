# fmt: off

# Tests of ads_api.py, the SciX API command line client. Commands run through ads_api.run() with a recording opener
# in place of the network, so no request leaves the machine. The tests cover:
#   1. Token handling.
#   2. The request each command sends: search, big query, export, metrics, citation helper, resolver, reference, objects, journals.
#   3. Failures: application errors, refused redirects, and HTTP errors with the token redacted.
#   4. Highlights, facets and statistics, CSL and custom exports, networks, word clouds, trimmed summaries.
# Run: python -m unittest discover -s tests -p test_ads_api.py (from the repository root)

import io, json, unittest
from contextlib import redirect_stderr
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from support import FakeResponse, RecordingOpener, serve
import ads_api


# Redirect target that records the Authorization header of each GET in server.authorizations
class TargetHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        self.server.authorizations.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, _format, *_args):

        return None


# Answers each GET with a 302 redirect to server.location
class RedirectHandler(BaseHTTPRequestHandler):

    def do_GET(self):

        self.send_response(302)
        self.send_header("Location", self.server.location)
        self.end_headers()

    def log_message(self, _format, *_args):

        return None


# Run the command line with --no-store against a RecordingOpener of responses; the token is test-secret unless environ is given
#   return : exit code, stdout text, stderr text, and the opener holding the recorded requests
def run_cli(args, *responses, environ=None, stdin_text=""):

    stdout = io.StringIO()
    stderr = io.StringIO()
    opener = RecordingOpener(*responses)
    code   = ads_api.run(["--no-store", *args], environ={"ADS_API_TOKEN": "test-secret"} if environ is None else environ, stdin=io.StringIO(stdin_text), stdout=stdout, stderr=stderr, opener=opener)

    return code, stdout.getvalue(), stderr.getvalue(), opener


class TokenTests(unittest.TestCase):

    def test_stripped_token_travels_only_in_the_authorization_header(self):

        response           = FakeResponse(b'{"response":{"numFound":0,"docs":[]}}')
        code, _, _, opener = run_cli(["search", "--query", "stars"], response, environ={"ADS_API_TOKEN": " test-secret "})
        self.assertEqual(code, 0)
        self.assertEqual(opener.requests[0].get_header("Authorization"), "Bearer test-secret")
        self.assertNotIn("test-secret", opener.requests[0].full_url)

    def test_missing_token_returns_exit_two_without_request(self):

        code, stdout, stderr, opener = run_cli(["search", "--query", "stars"], environ={})
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(opener.requests, [])
        self.assertIn("ADS_API_TOKEN", stderr)


class RequestTests(unittest.TestCase):

    def test_search_encodes_query_filters_and_pagination(self):

        args = [
            "search",
            "--query", 'title:"A&B waves"',
            "--fields", "bibcode,title",
            "--rows", "25",
            "--start", "10",
            "--sort", "date desc",
            "--fq", "property:refereed",
            "--fq", "database:astronomy",
        ]
        code, stdout, stderr, opener = run_cli(args, FakeResponse(b'{"response":{"numFound":0,"docs":[]}}'))
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout)["response"]["numFound"], 0)
        request = opener.requests[0]
        parsed  = urlsplit(request.full_url)
        query   = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "api.scixplorer.org")
        self.assertEqual(parsed.path, "/v1/search/query")
        self.assertEqual(query["q"], ['title:"A&B waves"'])
        self.assertEqual(query["fq"], ["property:refereed", "database:astronomy"])
        self.assertEqual(query["rows"], ["25"])
        self.assertEqual(query["start"], ["10"])

    def test_bigquery_builds_csv_body_and_bitset_filter(self):

        response           = FakeResponse(b'{"response":{"numFound":2,"docs":[]}}')
        code, _, _, opener = run_cli(["bigquery", "2016PhRvL.116f1102A", "2017ApJ...848L..12A", "--fq", "property:refereed"], response)
        self.assertEqual(code, 0)
        request = opener.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("Content-type"), "big-query/csv")
        self.assertEqual(request.data, b"bibcode\n2016PhRvL.116f1102A\n2017ApJ...848L..12A\n")
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["fq"], ["{!bitset}", "property:refereed"])

    def test_single_export_uses_encoded_get_and_plain_output(self):

        response                = FakeResponse(b"@article{example}\n")
        code, stdout, _, opener = run_cli(["export", "2012A&A...542A..16R"], response)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "@article{example}\n")
        request = opener.requests[0]
        self.assertEqual(request.method, "GET")
        self.assertTrue(request.full_url.endswith("/v1/export/bibtex/2012A%26A...542A..16R"))

    def test_metrics_uses_defaults_and_histogram_validation(self):

        response           = FakeResponse(b'{"basic stats":{"number of papers":1}}')
        code, _, _, opener = run_cli(["metrics", "2016PhRvL.116f1102A"], response)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(opener.requests[0].data), {"bibcodes": ["2016PhRvL.116f1102A"], "types": ["basic", "citations", "indicators"]})

        code, _, stderr, opener = run_cli(["metrics", "2016PhRvL.116f1102A", "--histogram", "citations"], response)
        self.assertEqual(code, 2)
        self.assertIn("--histogram", stderr)
        self.assertEqual(opener.requests, [])

    def test_suggest_posts_bibcodes(self):

        response                = FakeResponse(b"[]")
        code, stdout, _, opener = run_cli(["suggest", "2016PhRvL.116f1102A", "2017ApJ...848L..12A"], response)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), [])
        self.assertEqual(json.loads(opener.requests[0].data), {"bibcodes": ["2016PhRvL.116f1102A", "2017ApJ...848L..12A"]})

    def test_resolver_encodes_bibcode_and_link_type(self):

        response           = FakeResponse(b"[]")
        code, _, _, opener = run_cli(["resolve", "2012A&A...542A..16R", "--link-type", "doi:10.1051/example/path"], response)
        self.assertEqual(code, 0)
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/resolver/2012A%26A...542A..16R/doi:10.1051%2Fexample%2Fpath"))

    def test_reference_resolution_batches_and_nulls_unresolved_bibcodes(self):

        references = [f"Author, A. 20{index:02d}, ApJ, {index}, 1" for index in range(17)]
        bodies     = []
        for batch in (references[:16], references[16:]):
            bodies.append([{"refstring": value, "score": "1.0", "bibcode": f"2000ApJ.....{i}...1A"} for i, value in enumerate(batch)])
        bodies[1][0].update(score="0.0", bibcode="...................")  # SciX marks an unresolved reference with score 0 and 19 dots
        responses               = [FakeResponse(json.dumps({"resolved": entries}).encode()) for entries in bodies]
        code, stdout, _, opener = run_cli(["reference", "--references-file", "-"], *responses, stdin_text="\n".join(references) + "\n")
        self.assertEqual(code, 0)
        self.assertEqual([len(json.loads(request.data)["reference"]) for request in opener.requests], [16, 1])
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/reference/text"))
        self.assertEqual(opener.requests[0].get_header("Accept"), "application/json")
        self.assertEqual(opener.timeouts, [120.0, 120.0])
        payload = json.loads(stdout)
        self.assertEqual((payload["count"], payload["resolved_count"]), (17, 16))
        self.assertIsNone(payload["resolved"][16]["bibcode"])

    def test_objects_resolve_names_or_translate_queries(self):

        response           = FakeResponse(b"{}")
        code, _, _, opener = run_cli(["objects", "M31", "Crab Nebula"], response)
        self.assertEqual(code, 0)
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/objects"))
        self.assertEqual(json.loads(opener.requests[0].data), {"identifiers": ["M31", "Crab Nebula"]})
        self.assertEqual(opener.timeouts, [30.0])
        code, _, _, opener = run_cli(["objects", "--query", "object:M31"], response)
        self.assertEqual(code, 0)
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/objects/query"))
        self.assertEqual(json.loads(opener.requests[0].data), {"query": ["object:M31"]})
        code, _, _, opener = run_cli(["objects", "M31", "--query", "object:M31"], response)
        self.assertEqual(code, 2)
        self.assertEqual(opener.requests, [])

    def test_rate_limit_headers_are_optional_stderr_metadata(self):

        headers            = {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4999", "x-ratelimit-reset": "1234567890"}
        response           = FakeResponse(b'{"response":{"numFound":0,"docs":[]}}', headers)
        code, _, stderr, _ = run_cli(["--show-rate-limit", "search", "-q", "stars"], response)
        self.assertEqual(code, 0)
        self.assertIn("X-RateLimit-Remaining=4999", stderr)


class ErrorTests(unittest.TestCase):

    def test_application_error_returns_nonzero(self):

        response                = FakeResponse(b'{"Error":"Unable to get results!","Error Info":"No data available to generate metrics"}')
        code, stdout, stderr, _ = run_cli(["metrics", "2016PhRvL.116f1102A", "--type", "timeseries"], response)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("No data available to generate metrics", stderr)

    def test_redirect_is_rejected_before_token_reaches_target(self):

        target                = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target.authorizations = []
        redirect              = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect.location     = f"http://127.0.0.1:{target.server_port}/unexpected-destination"
        for server in (target, redirect): serve(self, server)
        with patch.object(ads_api, "API_BASE_URL", f"http://127.0.0.1:{redirect.server_port}"), self.assertRaises(ads_api.CliError) as context:
            ads_api.request_api("GET", "/start", "test-secret", timeout=5)
        self.assertIn("redirect", str(context.exception))
        self.assertEqual(target.authorizations, [])

    def test_http_error_is_concise_and_redacts_token(self):

        headers                          = Message()
        headers["X-RateLimit-Remaining"] = "0"
        error                            = HTTPError("https://api.scixplorer.org/v1/search/query", 429, "Too Many Requests", headers, io.BytesIO(b'{"error":"test-secret exhausted"}'))
        code, stdout, stderr, opener     = run_cli(["search", "-q", "stars"], error)
        self.assertEqual(code, 1)
        self.assertEqual(opener.timeouts, [30.0])
        self.assertEqual(stdout, "")
        self.assertIn("HTTP 429", stderr)
        self.assertIn("[redacted] exhausted", stderr)
        self.assertIn("X-RateLimit-Remaining=0", stderr)
        self.assertNotIn("test-secret", stderr)


class LiteratureServiceTests(unittest.TestCase):

    def test_search_highlights_use_quoted_phrases_and_map_ids_to_bibcodes(self):

        docs                    = [{"id": "11", "bibcode": "2017ApJ...834..199L"}, {"id": "12", "bibcode": "2018ApJ...111..222X"}]
        highlighting            = {"11": {"body": ["the <em>Schwinger mechanism</em> powers"]}, "12": {}}
        response                = FakeResponse(json.dumps({"response": {"numFound": 2, "docs": docs}, "highlighting": highlighting}).encode())
        code, stdout, _, opener = run_cli(["search", "--query", 'full:"Schwinger mechanism" year:2017', "--fields", "bibcode", "--highlight", "body", "--param", "hl.fragsize=300"], response)
        self.assertEqual(code, 0)
        query = parse_qs(urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["fl"], ["bibcode,id"])
        self.assertEqual(query["hl"], ["true"])
        self.assertEqual(query["hl.fl"], ["body"])
        self.assertEqual(query["hl.q"], ['"Schwinger mechanism"'])
        self.assertEqual(query["hl.snippets"], ["3"])
        self.assertEqual(query["hl.fragsize"], ["300"])
        self.assertEqual(json.loads(stdout)["highlights"], [{"bibcode": "2017ApJ...834..199L", "id": "11", "fields": {"body": ["the <em>Schwinger mechanism</em> powers"]}}])

    def test_each_facet_and_statistics_field_gets_its_own_request(self):

        # The SciX gateway keeps one value per facet or statistics field.
        facets   = {"facet_fields": {"year": ["2025", 672], "bibstem_facet": ["ApJ", 474]}}
        stats    = {"stats_fields": {"citation_count": {"max": 1268.0}, "read_count": {"max": 900.0}}}
        response = FakeResponse(json.dumps({"response": {"numFound": 5031, "docs": []}, "facet_counts": facets, "stats": stats}).encode())
        args     = [
            "search",
            "--query", 'abs:"fast radio burst"',
            "--rows", "0",
            "--fq", "year:2020",
            "--facet", "year",
            "--facet", "bibstem_facet",
            "--facet-limit", "5",
            "--stats", "citation_count",
            "--stats", "read_count",
            "--param", "facet.mincount=2",
        ]
        code, stdout, _, opener = run_cli(args, response)
        self.assertEqual(code, 0)
        queries = [parse_qs(urlsplit(request.full_url).query) for request in opener.requests]
        self.assertEqual(len(queries), 3)
        self.assertEqual(queries[0]["rows"], ["0"])
        self.assertEqual(queries[0]["facet.field"], ["year"])
        self.assertEqual(queries[0]["stats.field"], ["citation_count"])
        self.assertEqual(queries[0]["facet.mincount"], ["2"])
        self.assertEqual(queries[1]["facet.field"], ["bibstem_facet"])
        self.assertEqual(queries[1]["facet.limit"], ["5"])
        self.assertEqual(queries[1]["facet.mincount"], ["2"])
        self.assertEqual(queries[1]["fq"], ["year:2020"])
        self.assertEqual(queries[1]["rows"], ["0"])
        self.assertEqual(queries[2]["stats.field"], ["read_count"])
        self.assertNotIn("facet", queries[2])
        merged = json.loads(stdout)
        self.assertEqual(sorted(merged["facet_counts"]["facet_fields"]), ["bibstem_facet", "year"])
        self.assertEqual(sorted(merged["stats"]["stats_fields"]), ["citation_count", "read_count"])

    def test_csl_and_custom_exports_post_their_formats(self):

        response                = FakeResponse(b'{"msg":"ok","export":"Abbott, B. P. 2016, PhRvL"}')
        code, stdout, _, opener = run_cli(["export", "2016PhRvL.116f1102A", "--format", "csl", "--style", "aastex", "--csl-format", "latex", "--journal-format", "full"], response)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "Abbott, B. P. 2016, PhRvL\n")
        request = opener.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertTrue(request.full_url.endswith("/v1/export/csl"))
        self.assertEqual(json.loads(request.data), {"bibcode": ["2016PhRvL.116f1102A"], "style": "aastex", "format": 3, "journalformat": 3})
        code, _, _, opener = run_cli(["export", "2016PhRvL.116f1102A", "--format", "custom", "--custom-format", "%R"], response)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(opener.requests[0].data), {"bibcode": ["2016PhRvL.116f1102A"], "format": "%R"})

    def test_network_and_word_cloud_requests(self):

        graph                   = FakeResponse(b'{"msg":{"numFound":2},"data":{"summaryGraph":{"nodes":[]},"fullGraph":{"nodes":[1,2]}}}')
        code, stdout, _, opener = run_cli(["network", "paper", "2016PhRvL.116f1102A", "2017ApJ...848L..12A"], graph)
        self.assertEqual(code, 0)
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/vis/paper-network"))
        self.assertEqual(opener.timeouts, [120.0])
        self.assertEqual(json.loads(opener.requests[0].data), {"bibcodes": ["2016PhRvL.116f1102A", "2017ApJ...848L..12A"]})
        trimmed = json.loads(stdout)
        self.assertNotIn("fullGraph", trimmed["data"])
        self.assertEqual(trimmed["omitted"], ["data.fullGraph"])
        code, stdout, _, _ = run_cli(["network", "paper", "2016PhRvL.116f1102A", "--full"], graph)
        self.assertIn("fullGraph", json.loads(stdout)["data"])
        ungrouped          = FakeResponse(b'{"msg":{"numFound":2},"data":{"fullGraph":{"nodes":[1]}}}')
        code, stdout, _, _ = run_cli(["network", "paper", "2016PhRvL.116f1102A", "2017ApJ...848L..12A"], ungrouped)
        self.assertIn("fullGraph", json.loads(stdout)["data"])
        code, _, _, opener = run_cli(["network", "author", "2016PhRvL.116f1102A"], graph)
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/vis/author-network"))
        cloud              = FakeResponse(b'{"magnetar":{"idf":2.1,"record_count":4}}')
        code, _, _, opener = run_cli(["wordcloud", "--query", "abs:magnetar", "--rows", "50", "--sort", "date desc"], cloud)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(opener.requests[0].data), {"q": ["abs:magnetar"], "rows": [50], "sort": ["date desc"]})
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ads_api.build_parser().parse_args(["wordcloud", "-q", "x", "--rows", "501"])

    def test_journal_summary_omits_completeness_unless_requested(self):

        summary            = {"summary": {"master": {"bibstem": "MNRAS", "completeness_details": [{"volume": 1}]}, "idents": []}}
        response           = FakeResponse(json.dumps(summary).encode())
        code, stdout, _, _ = run_cli(["journals", "MNRAS", "--summary"], response)
        self.assertEqual(code, 0)
        trimmed = json.loads(stdout)
        self.assertEqual(trimmed["summary"]["master"], {"bibstem": "MNRAS"})
        self.assertEqual(trimmed["omitted"], ["summary.master.completeness_details"])
        code, stdout, _, _ = run_cli(["journals", "MNRAS", "--summary", "--completeness"], response)
        self.assertIn("completeness_details", json.loads(stdout)["summary"]["master"])


if __name__ == "__main__": unittest.main()

# fmt: on
