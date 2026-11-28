# fmt: off

# Tests of fulltext.py, the lawful full-text retrieval and text preparation tool. Downloads go through a patched fetch_external
# or a recording opener and external tools (pdftotext, pdftoppm) through patched calls, so no request leaves the machine. The tests cover:
#   1. Identifier classification and arXiv metadata.
#   2. Discovery: candidates from arXiv and SciX resolver links, pinned arXiv versions, and the bibliographic fields of search.
#   3. HTML extraction, inferred section outlines, rejection of preview and landing pages, and math markup.
#   4. PDF text extraction and page rendering with its cache.
#   5. External requests: no token sent, size bounds, private targets refused.
#   6. Fetch workflow: fallbacks, required formats, pinned versions, kept authority, and library capture.
#   7. Cache reuse: one cache for every spelling of an identifier, validated cached manifests, and local re-preparation.
#   8. Imports of user-supplied copies.
# Run: python -m unittest discover -s tests -p test_fulltext.py (from the repository root)

import io, json, tempfile, unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from support import PAPER, FakeResponse, RecordingOpener, paper_metadata
import fulltext

ABSTRACT_TEXT = " ".join(["The detectors observed a transient signal."] * 30)  # Abstract-sized prose, 180 words
BODY_TEXT     = " ".join(["The fitted model describes the data well."] * 60)   # Body prose long enough for an article, 420 words

# discover() result for the sample paper requested by bibcode, with its journal locators and no candidates
DISCOVERED = {
    **paper_metadata(),
    "uat"              : [],
    "has"              : [],
    "volume"           : PAPER["volume"],
    "issue"            : PAPER["issue"],
    "page"             : [PAPER["page"]],
    "eid"              : None,
    "pubdate"          : PAPER["pubdate"],
    "requested_format" : "auto",
    "candidates"       : [],
    "warnings"         : [],
}

# arXiv API answer for 2608.30943, whose latest version is v1
ARXIV_RESPONSE = fulltext.Downloaded(
    body         = b"""<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns='http://www.w3.org/2005/Atom' xmlns:arxiv='http://arxiv.org/schemas/atom'>
  <entry>
    <id>https://arxiv.org/abs/2608.30943v1</id>
    <title>The DSA Chronoscope survey</title>
    <summary>A complete survey forecast.</summary>
    <published>2026-08-31T00:00:00Z</published>
    <author><name>Liam Connor</name></author>
  </entry>
</feed>""",
    final_url    = "https://export.arxiv.org/api/query?id_list=2608.30943",
    content_type = "application/atom+xml",
)


# HTML article page with title, an abstract of ABSTRACT_TEXT, and an introduction of BODY_TEXT followed by extra
def article_html(title=PAPER["title"], extra=""):

    return f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1><h2>Abstract</h2><p>{ABSTRACT_TEXT}</p><h2>1 Introduction</h2><p>{BODY_TEXT} {extra}</p></article></body></html>"


# Selection fields of a cache manifest that name artifact and text with their current hashes; the content identity is the canonical text hash
def selected_files(artifact, text):

    return {
        "artifact_path"  : str(artifact),
        "text_path"      : str(text),
        "sha256"         : fulltext.sha256_file(artifact),
        "text_sha256"    : fulltext.sha256_file(text),
        "content_sha256" : fulltext.canonical_text_sha256(text.read_text(encoding="utf-8")),
    }


# discover() result for the arXiv preprint arxiv_id requested as identifier, offering candidates
def arxiv_discovery(identifier, arxiv_id, title, candidates):

    return {
        "input"                 : identifier,
        "input_type"            : "arxiv",
        "normalized_identifier" : arxiv_id,
        "bibcode"               : None,
        "title"                 : title,
        "abstract"              : "Abstract",
        "doi"                   : [],
        "arxiv_ids"             : [arxiv_id],
        "property"              : [],
        "doctype"               : None,
        "year"                  : None,
        "pub"                   : None,
        "candidates"            : candidates,
        "warnings"              : [],
    }


# Candidate of the arXiv HTML or PDF copy of arxiv_id, as discover() lists it
def arxiv_candidate(arxiv_id, output_format):

    return fulltext.Candidate(source="arxiv", version="preprint", format=output_format, url=f"https://arxiv.org/{output_format}/{arxiv_id}", priority=fulltext.ARXIV_PRIORITIES[output_format], link_type=f"DIRECT|ARXIV_{output_format.upper()}", access="open")


# Stand-in for subprocess.run of pdftotext: writes output, by default two lines of text, to the output path, the last argument
def fake_pdftotext(command, output="I. INTRODUCTION\nBody text.\n", **_kwargs):

    Path(command[-1]).write_text(output, encoding="utf-8")

    return fulltext.subprocess.CompletedProcess(command, 0, "", "")


# Stand-in for subprocess.run of pdftoppm: writes pages 1 and 2 as PNG files named after the output prefix, the last argument
def fake_pdftoppm(command, **_kwargs):

    prefix = Path(command[-1])
    for page in (1, 2): prefix.with_name(prefix.name + f"-{page}.png").write_bytes(b"PNG page")

    return fulltext.subprocess.CompletedProcess(command, 0, "", "")


class IdentifierTests(unittest.TestCase):

    def test_identifiers_and_urls_are_classified_and_normalized(self):

        self.assertEqual(fulltext.classify_identifier("arXiv:1901.04502v2"), ("arxiv", "1901.04502v2"))
        self.assertEqual(fulltext.classify_identifier("arXiv:1901.04502V2"), ("arxiv", "1901.04502v2"))
        self.assertEqual(fulltext.classify_identifier("https://arxiv.org/pdf/astro-ph/0601001.pdf"), ("arxiv", "astro-ph/0601001"))
        self.assertEqual(fulltext.classify_identifier("https://doi.org/10.1093/mnras/stz1521"), ("doi", "10.1093/mnras/stz1521"))
        self.assertEqual(fulltext.classify_identifier("2019MNRAS.489..176M"), ("bibcode", "2019MNRAS.489..176M"))

    def test_arxiv_atom_metadata_fills_fresh_records(self):

        with patch.object(fulltext, "fetch_external", return_value=ARXIV_RESPONSE):
            record = fulltext.arxiv_metadata_record("2608.30943", timeout=10, max_bytes=1024 * 1024)
        self.assertIsNotNone(record)
        self.assertEqual(record["title"], ["The DSA Chronoscope survey"])
        self.assertEqual(record["author"], ["Liam Connor"])
        self.assertEqual(record["year"], "2026")


class DiscoveryTests(unittest.TestCase):

    def test_direct_arxiv_discovery_does_not_require_ads_credentials(self):

        with patch.object(fulltext, "fetch_external", return_value=ARXIV_RESPONSE):
            result = fulltext.discover("arXiv:2608.30943", source="auto", use_unpaywall=False, timeout=10, max_bytes=1024 * 1024, environ={})
        self.assertIsNone(result["bibcode"])
        self.assertEqual(result["title"], "The DSA Chronoscope survey")
        # arXiv answers with the latest version, v1, which the requested ID already names: one HTML and one PDF candidate
        self.assertEqual(result["arxiv_ids"], ["2608.30943"])
        self.assertEqual([candidate.url for candidate in result["candidates"]], ["https://arxiv.org/html/2608.30943", "https://arxiv.org/pdf/2608.30943"])

    def test_resolver_links_become_ranked_candidates(self):

        record = {"bibcode": PAPER["bibcode"], "title": [PAPER["title"]], "identifier": [], "property": ["PUB_OPENACCESS"]}
        links  = [{"link_type": "ESOURCE|PUB_PDF", "url": "http://publisher.example/paper.pdf"}, {"link_type": "ESOURCE|EPRINT_HTML", "url": "https://arxiv.org/abs/2304.14665"}, {"link_type": "ESOURCE|PUB_HTML", "url": "https://doi.org/10.48550/arXiv.2304.14665"}]
        with patch.object(fulltext, "ads_search_record", return_value=record), patch.object(fulltext, "ads_resolver_records", return_value=links):
            result = fulltext.discover(PAPER["bibcode"], source="auto", use_unpaywall=False, timeout=5, max_bytes=10000, environ={"ADS_API_TOKEN": "token"})
        self.assertEqual(result["arxiv_ids"], ["2304.14665"])
        # The open publisher PDF, moved to HTTPS, comes before the preprint that the resolver's arXiv link names; the arXiv DOI,
        # which opens the abstract page, adds no publisher candidate
        self.assertEqual([(candidate.url, candidate.access) for candidate in result["candidates"]], [("https://publisher.example/paper.pdf", "open"), ("https://arxiv.org/html/2304.14665", "open"), ("https://arxiv.org/pdf/2304.14665", "open")])

    def test_pinned_arxiv_discovery_excludes_other_versions_and_publisher(self):

        record = {"bibcode": "2023ApJ...955..142Z", "title": ["Title"], "identifier": ["arXiv:2304.14665"], "property": []}
        with (
            patch.object(fulltext, "ads_search_record", return_value=record),
            patch.object(fulltext, "arxiv_metadata_record", return_value=None),
            patch.object(fulltext, "ads_resolver_records", return_value=[{"link_type": "ESOURCE|PUB_PDF", "url": "https://example.org/published.pdf"}]),
        ):
            result = fulltext.discover("arXiv:2304.14665v2", source="auto", use_unpaywall=False, timeout=5, max_bytes=10000, environ={"ADS_API_TOKEN": "token"})
        self.assertIsNone(result["abstract"])
        self.assertEqual(len(result["candidates"]), 2)
        self.assertTrue(all(candidate.url.endswith("2304.14665v2") for candidate in result["candidates"]))

    def test_full_text_metadata_carries_the_bibliographic_fields_of_search(self):

        locators = {"volume": PAPER["volume"], "issue": PAPER["issue"], "page": [PAPER["page"]], "eid": PAPER["page"], "pubdate": PAPER["pubdate"]}
        body     = {"response": {"docs": [{"bibcode": PAPER["bibcode"], "title": [PAPER["title"]], **locators}]}}
        response = fulltext.ads_api.ApiResponse(json.dumps(body).encode(), {})
        with patch.object(fulltext.ads_api, "request_api", return_value=response) as request:
            discovered = fulltext.discover(PAPER["bibcode"], source="auto", use_unpaywall=False, timeout=5, max_bytes=1_000_000, environ={"ADS_API_TOKEN": "test-token"}, find_candidates=False)
        self.assertEqual(dict(request.call_args.kwargs["query"])["fl"], fulltext.ads_api.DEFAULT_FIELDS)
        self.assertEqual(request.call_count, 1)
        self.assertEqual({field: discovered[field] for field in locators}, locators)
        self.assertEqual(discovered["candidates"], [])


class HtmlExtractionTests(unittest.TestCase):

    def test_article_html_is_extracted_with_headings(self):

        paragraphs = " ".join(["measurement result evidence method"] * 100)
        body       = (
            '<html><head><meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"><title>A stellar measurement</title></head><body>'
            "<nav>menu words</nav><article><h1>A stellar measurement</h1>"
            f"<h2>Methods</h2><p>{paragraphs}</p>"
            "<annotation>duplicate hidden formula tokens</annotation>"
            "<h2>Results</h2><p>The result is significant at 5 Å.</p>"
            "<h2>References</h2><p>A. Example, 2026.</p>"
            "<h2>Instructions for reporting errors</h2>"
            "<h2>Appendix A Additional checks</h2>"
            "</article></body></html>"
        ).encode("iso-8859-1")
        text, statistics = fulltext.extract_html(body, "A stellar measurement")
        self.assertIn("Methods", text)
        self.assertIn("significant at 5 Å.", text)  # decoded in the charset the page declares
        self.assertNotIn("menu words", text)
        self.assertNotIn("duplicate hidden", text)
        self.assertTrue(statistics["focused_article"])
        self.assertGreaterEqual(statistics["headings"], 3)
        self.assertIn("Methods", statistics["outline"])
        self.assertIn("Results", statistics["outline"])
        self.assertNotIn("Instructions for reporting errors", statistics["outline"])
        self.assertIn("Appendix A Additional checks", statistics["outline"])

    def test_prepared_text_outline_extracts_numbered_and_named_sections(self):

        article = """Abstract
1 Introduction
1.1 Survey design
1.8 Jy
1 ms
30 January 2017
I employ parallaxes from Gaia.
1 mas yr-1, respectively. I only consider the clean sample
6.3370 ± 0.0460
§ 2. I describe the data used in this paper
§ 2 Definitions
Figure 1: simulated sky
3 Methods
4 Results
References
I. Example Author
Appendix A Additional checks
A.1 Robustness tests
"""
        self.assertEqual(fulltext.infer_text_outline(article), ["Abstract", "1 Introduction", "1.1 Survey design", "§ 2 Definitions", "3 Methods", "4 Results", "References", "Appendix A Additional checks", "A.1 Robustness tests"])

    def test_outline_cli_uses_html_headings_from_a_manifest(self):

        article = "Page chrome\nModelling spectra\nWe fit.\nCase studies\nTwo bursts.\n"
        with tempfile.TemporaryDirectory() as temporary:
            text_path = Path(temporary) / "article.txt"
            text_path.write_text(article, encoding="utf-8")
            manifest_path = Path(temporary) / "manifest.json"
            manifest_path.write_text(json.dumps({"selected": {"text_path": str(text_path), "statistics": {"outline": ["Modelling spectra", "Case studies"]}}}), encoding="utf-8")
            output = io.StringIO()
            code   = fulltext.run(["outline", str(manifest_path)], stdout=output)
        self.assertEqual(code, 0)
        self.assertEqual([item["heading"] for item in json.loads(output.getvalue())["sections"]], ["Front matter", "Modelling spectra", "Case studies"])

    def test_outline_cli_reports_section_lines_for_partial_reading(self):

        article = "Title of the article\nAuthor list\n1 Introduction\nContext.\n\n2 Methods\nWe fit a model.\nIt converges.\n\nReferences\nAuthor, A. 2020, ApJ, 1, 1\n"
        with tempfile.TemporaryDirectory() as temporary:
            text_path = Path(temporary) / "article.txt"
            text_path.write_text(article, encoding="utf-8")
            output = io.StringIO()
            code   = fulltext.run(["outline", str(text_path)], stdout=output)
        self.assertEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["lines"], article.count("\n") + 1)
        self.assertEqual([(item["heading"], item["line"], item["lines"]) for item in result["sections"]], [("Front matter", 1, 2), ("1 Introduction", 3, 3), ("2 Methods", 6, 4), ("References", 10, 3)])
        self.assertEqual(result["sections"][2]["words"], 8)

    def test_subscription_preview_with_long_references_is_rejected(self):

        references = "".join(f"<li>Author {index}, A study of bursts. Journal {index}, 1-10 (2015)</li>" for index in range(300))
        body       = (
            "<html><head><title>A repeating burst | Journal</title></head><body>"
            "<article><h1>A repeating burst</h1><h2>Abstract</h2><p>" + "abstract words " * 120 + "</p><p>This is a preview of subscription content, access via your "
            "institution</p><h2>Access options</h2><p>Buy this article</p>"
            f"<h2>References</h2><ol>{references}</ol></article></body></html>"
        ).encode()
        with self.assertRaisesRegex(fulltext.FullTextError, "subscription preview"):
            fulltext.extract_html(body, "A repeating burst")

    def test_landing_page_with_long_author_list_is_rejected(self):

        # Publisher abstract pages of large collaborations pass a word count through their author and affiliation lists while the body loads later
        authors      = ", ".join(f"A. Author{index}{index % 9}" for index in range(1000))
        affiliations = "".join(f"<p>{index}Institute {index}, City {index}, Country</p>" for index in range(120))
        references   = "".join(f"<li>B. Cited{index}, Phys. Rev. Lett. {index}, 1 (2010).</li>" for index in range(118))
        body         = (
            "<html><head><title>Observation of a merger</title></head><body><main><h1>Observation of a merger</h1>"
            f"<p>{authors}</p>{affiliations}<h2>Abstract</h2><p>{ABSTRACT_TEXT}</p><p>View figure in article</p>"
            f"<h2>Article Text</h2><h2>References (118)</h2><ol>{references}</ol></main></body></html>"
        ).encode()
        with self.assertRaisesRegex(fulltext.FullTextError, "landing page"):
            fulltext.extract_html(body, "Observation of a merger")


class MathMarkupTests(unittest.TestCase):

    # Prepared text of the sample article page whose introduction ends with html
    def text_of(self, html):

        text, _statistics = fulltext.extract_html(article_html(extra=html).encode(), PAPER["title"])

        return text

    def test_mathml_contributes_its_tex(self):

        html = (
            r'<p>The luminosity is <math alttext="L=3.2\times 10^{42}" display="inline">'
            r"<semantics><mrow><mi>L</mi><mo>=</mo><mn>3.2</mn></mrow>"
            r'<annotation encoding="application/x-tex">L=3.2\times 10^{42}</annotation>'
            r"</semantics></math> erg.</p>"
        )
        self.assertIn(r"The luminosity is $L=3.2\times 10^{42}$ erg.", self.text_of(html))
        annotated = "<p>Density <math><semantics><msup><mn>10</mn><mn>5</mn></msup><annotation encoding=\"application/x-tex\">10^{5}</annotation></semantics></math>.</p>"
        self.assertIn("Density $10^{5}$.", self.text_of(annotated))

    def test_mathml_without_tex_keeps_scripts_fractions_and_roots(self):

        html = "<p>A <math><msup><mn>10</mn><mn>42</mn></msup></math> and <math><mfrac><mi>a</mi><mi>b</mi></mfrac></math> and <math><msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup></math> and <math><msqrt><mi>y</mi></msqrt></math>.</p>"
        self.assertIn("A 10^{42} and (a)/(b) and x_{i}^{2} and sqrt(y).", self.text_of(html))

    def test_tex_scripts_replace_formula_images(self):

        html = (
            r'<p>dispersion of <span><img alt="$-5\sim -3$" role="math"></span>'
            r'<script type="math/tex">-5\sim -3</script> km s<sup>−1</sup>.</p>'
            r'<img alt="Equation (1)">'
            r'<script type="math/tex; mode=display">\frac{d\rho}{dt}=0</script>'
            "<script>var tracker = 1;</script>"
        )
        text = self.text_of(html)
        self.assertIn("dispersion of $-5\\sim -3$ km s^{−1}.\n\n$$\\frac{d\\rho}{dt}=0$$", text)
        self.assertNotIn("tracker", text)


class PdfTests(unittest.TestCase):

    def test_pdftotext_timeout_becomes_a_structured_extraction_failure(self):

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf  = root / "paper.pdf"
            text = root / "paper.txt"
            pdf.write_bytes(b"%PDF-1.7\n")
            with patch.object(fulltext, "find_executable", return_value="pdftotext"), patch.object(fulltext.subprocess, "run", side_effect=fulltext.subprocess.TimeoutExpired("pdftotext", 180)):
                extracted, extractor, error = fulltext.extract_pdf_text(pdf, text, {})
        self.assertIsNone(extracted)
        self.assertEqual(extractor, "pdftotext")
        self.assertIn("failed", error)

    def test_pdftotext_keeps_reading_order_for_two_column_pages(self):

        # Physical-layout mode puts both columns on one line, and whitespace normalization would interleave them
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf  = root / "paper.pdf"
            text = root / "paper.txt"
            pdf.write_bytes(b"%PDF-1.7\n")
            with patch.object(fulltext, "find_executable", return_value="pdftotext"), patch.object(fulltext.subprocess, "run", side_effect=fake_pdftotext) as run:
                extracted, _extractor, error = fulltext.extract_pdf_text(pdf, text, {})
        self.assertIsNone(error)
        self.assertEqual(extracted, "I. INTRODUCTION\nBody text.")
        self.assertNotIn("-layout", run.call_args.args[0])

    def test_renderer_timeout_becomes_a_fulltext_error(self):

        with tempfile.TemporaryDirectory() as temporary:
            pdf = Path(temporary) / "paper.pdf"
            pdf.write_bytes(b"%PDF-1.7\n")
            with (
                patch.object(fulltext, "pdf_page_count", return_value=(1, "test")),
                patch.object(fulltext, "find_executable", return_value="pdftoppm"),
                patch.object(fulltext.subprocess, "run", side_effect=fulltext.subprocess.TimeoutExpired("pdftoppm", 10)),
                self.assertRaises(fulltext.FullTextError),
            ):
                fulltext.render_pdf(pdf, pages="1", output_dir=None, dpi=150, refresh=False, timeout=10, environ={})

    def test_render_cache_is_bound_to_pdf_hash_dpi_and_complete_page_set(self):

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf  = root / "article.pdf"
            pdf.write_bytes(b"%PDF-1.7 first edition")
            render = partial(fulltext.render_pdf, pdf, pages="1-2", output_dir=root / "pages", refresh=False, timeout=5, environ={})
            with (
                patch.object(fulltext, "pdf_page_count", return_value=(2, "test")),
                patch.object(fulltext, "find_executable", return_value="pdftoppm"),
                patch.object(fulltext.subprocess, "run", side_effect=fake_pdftoppm) as renderer,
            ):
                first = render(dpi=150)
                self.assertEqual(render(dpi=150)["status"], "cached")
                Path(first["images"][0]).unlink()
                self.assertEqual(render(dpi=150)["status"], "rendered")
                self.assertEqual(render(dpi=200)["status"], "rendered")
                pdf.write_bytes(b"%PDF-1.7 revised edition")
                self.assertEqual(render(dpi=150)["status"], "rendered")
            self.assertEqual(renderer.call_count, 4)


class ExternalRequestTests(unittest.TestCase):

    def test_external_request_never_receives_ads_token(self):

        response   = FakeResponse(b"%PDF-1.7\n", headers={"content-type": "application/pdf"})
        opener     = RecordingOpener(response)
        downloaded = fulltext.fetch_external("https://example.org/paper.pdf", timeout=10, max_bytes=1024, opener=opener)
        self.assertEqual(downloaded.content_type, "application/pdf")
        request = opener.requests[0]
        self.assertIsNone(request.get_header("Authorization"))
        self.assertNotIn("ADS", " ".join(f"{name}: {value}" for name, value in request.header_items()))

    def test_external_response_is_size_bounded(self):

        response = FakeResponse(b"x" * 20)
        opener   = RecordingOpener(response)
        with self.assertRaises(fulltext.FullTextError):
            fulltext.fetch_external("https://example.org/large", timeout=10, max_bytes=10, opener=opener)

    def test_private_targets_are_rejected(self):

        for url in ("http://example.org/paper", "https://localhost/paper", "https://127.0.0.1/paper", "https://10.0.0.2/paper"):
            opener = RecordingOpener(FakeResponse(b"%PDF-1.7\n"))
            with self.subTest(url=url):
                with self.assertRaises(fulltext.FullTextError):
                    fulltext.fetch_external(url, timeout=10, max_bytes=1024, opener=opener)
                self.assertEqual(opener.requests, [])


class FetchTests(unittest.TestCase):

    def test_refresh_does_not_downgrade_a_cached_published_version(self):

        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            record_dir = cache_root / fulltext.cache_key("example")
            artifact   = record_dir / "published.html"
            text_path  = record_dir / "published.txt"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("published", encoding="utf-8")
            text_path.write_text("published text", encoding="utf-8")
            selected = {"candidate": {"version": "published", "source": "publisher"}, **selected_files(artifact, text_path)}
            (record_dir / "manifest-auto-resolver.json").write_text(json.dumps({"status": "fulltext", "selected": selected}), encoding="utf-8")
            preprint   = arxiv_candidate("1234.56789", "html")
            discovery  = arxiv_discovery("example", "1234.56789", PAPER["title"], [preprint])
            downloaded = fulltext.Downloaded(body=article_html().encode(), final_url=preprint.url, content_type="text/html")
            with patch.object(fulltext, "discover", return_value=discovery), patch.object(fulltext, "fetch_external", return_value=downloaded):
                result = fulltext.fetch_one("example", source="auto", cache_root=cache_root, refresh=True, use_unpaywall=False, timeout=10, max_bytes=1000, environ={})
        self.assertEqual(result["selected"]["candidate"]["version"], "published")
        self.assertEqual(result["refresh"]["status"], "fulltext")
        self.assertTrue(result["refresh"]["kept_cached_authority"])

    def test_html_failure_falls_back_to_pdf(self):

        candidates = [arxiv_candidate("1602.03837", "html"), arxiv_candidate("1602.03837", "pdf")]
        discovery  = arxiv_discovery("1602.03837", "1602.03837", "Target title", candidates)
        pdf        = fulltext.Downloaded(body=b"%PDF-1.7 article", final_url=candidates[1].url, content_type="application/pdf")
        text       = "Target title\n" + "The residuals constrain the binary orbit well. " * 100
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(fulltext, "discover", return_value=discovery),
            patch.object(fulltext, "fetch_external", side_effect=[fulltext.FullTextError("External source returned HTTP 404 Not Found."), pdf]),
            patch.object(fulltext, "pdf_page_count", return_value=(10, "pdfinfo")),
            patch.object(fulltext, "extract_pdf_text", return_value=(text, "pdftotext", None)),
        ):
            manifest = fulltext.fetch_one("1602.03837", source="arxiv", cache_root=Path(temporary), refresh=True, use_unpaywall=False, timeout=10, max_bytes=1000, environ={})
        self.assertEqual((manifest["status"], manifest["selected"]["actual_format"]), ("fulltext", "pdf"))
        self.assertEqual([attempt["status"] for attempt in manifest["attempts"]], ["failed", "fulltext"])

    def test_required_pdf_rejects_html_response(self):

        candidate  = fulltext.Candidate(source="publisher", version="published", format="pdf", url="https://example.org/article.pdf", priority=15, link_type="ESOURCE|PUB_PDF", license=None, access="open")
        discovery  = {**DISCOVERED, "requested_format": "pdf", "candidates": [candidate], "warnings": []}
        downloaded = fulltext.Downloaded(body=article_html().encode(), final_url=candidate.url, content_type="text/html")
        with tempfile.TemporaryDirectory() as temporary, patch.object(fulltext, "discover", return_value=discovery), patch.object(fulltext, "fetch_external", return_value=downloaded):
            cache_root = Path(temporary)
            manifest   = fulltext.fetch_one(PAPER["bibcode"], source="auto", cache_root=cache_root, refresh=False, use_unpaywall=False, timeout=10, max_bytes=10000, environ={}, output_format="pdf")
            self.assertIn("pdf was required", manifest["attempts"][0]["error"])
            # The rejected page is not stored; only the manifest of the request is
            self.assertEqual([path.name for path in cache_root.rglob("*") if path.is_file()], ["manifest-auto-pdf-resolver.json"])

    def test_pinned_arxiv_download_rejects_version_redirect(self):

        candidate  = arxiv_candidate("2304.14665v2", "pdf")
        discovery  = arxiv_discovery("arXiv:2304.14665v2", "2304.14665v2", "Title", [candidate])
        downloaded = fulltext.Downloaded(body=b"%PDF-1.7", final_url="https://arxiv.org/pdf/2304.14665v3", content_type="application/pdf")
        with tempfile.TemporaryDirectory() as temporary, patch.object(fulltext, "discover", return_value=discovery), patch.object(fulltext, "fetch_external", return_value=downloaded):
            manifest = fulltext.fetch_one("arXiv:2304.14665v2", source="auto", cache_root=Path(temporary), refresh=False, use_unpaywall=False, timeout=5, max_bytes=10000, environ={})
        self.assertEqual(manifest["status"], "abstract_only")
        self.assertIn("requested version", manifest["attempts"][0]["error"])

    def test_fetch_captures_abstract_only_metadata_by_default(self):

        with tempfile.TemporaryDirectory() as temporary:
            output = io.StringIO()
            result = {"status": "abstract_only", "bibcode": "2023ApJ...955..142Z", "title": "FAST Observations", "abstract": "Reported circular polarization."}
            with patch.object(fulltext, "fetch_one", return_value=result):
                code = fulltext.run(["fetch", "2023ApJ...955..142Z", "--library-dir", temporary], stdout=output, environ={})
            payload = json.loads(output.getvalue())["results"][0]
            self.assertEqual(code, 0)
            self.assertEqual(payload["literature"]["captured"], 1)
            self.assertTrue((Path(temporary) / "literature.sqlite3").exists())


class CachedPreparationTests(unittest.TestCase):

    identifier = "arXiv:2401.00001"

    # Cache an arXiv preprint selection of body as an artifact of type suffix, with text from an earlier extraction
    # that flattened its superscripts; statistics and title go into the manifest
    #   return : the earlier text path
    def cached_selection(self, cache_root, body, suffix, statistics, title):

        record_dir = cache_root / fulltext.cache_key(self.identifier)
        artifact   = record_dir / "artifacts" / f"arxiv-preprint-{suffix}-0000.{suffix}"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(body)
        earlier_text = artifact.with_suffix(".txt")
        earlier_text.write_text("flattened 2 × 1016 G", encoding="utf-8")
        selected = {
            "candidate"     : {"source": "arxiv", "version": "preprint", "format": suffix, "url": f"https://arxiv.org/{suffix}/2401.00001", "priority": 10},
            "actual_format" : suffix,
            "final_url"     : f"https://arxiv.org/{suffix}/2401.00001",
            **selected_files(artifact, earlier_text),
            "statistics"    : statistics,
            "retrieved_at"  : "2026-01-01T00:00:00Z",
        }
        manifest = {
            "status"                : "fulltext",
            "input"                 : self.identifier,
            "normalized_identifier" : "2401.00001",
            "title"                 : title,
            "warnings"              : ["selected_fulltext_is_preprint"],
            "selected"              : selected,
        }
        (record_dir / "manifest-auto-resolver.json").write_text(json.dumps(manifest), encoding="utf-8")

        return earlier_text

    # Cache artifact_body as artifact_name and text_body as its text in a manifest of status; selected overrides fields of the selection
    #   return : the text path
    def cached_files(self, cache_root, status, artifact_name, artifact_body, text_body, **selected):

        record_dir = cache_root / fulltext.cache_key(self.identifier)
        artifact   = record_dir / artifact_name
        text       = record_dir / "article.txt"
        record_dir.mkdir()
        artifact.write_bytes(artifact_body)
        text.write_text(text_body, encoding="utf-8")
        (record_dir / "manifest-auto-resolver.json").write_text(json.dumps({"status": status, "selected": {**selected_files(artifact, text), **selected}}), encoding="utf-8")

        return text

    # Fetch identifier (default: the cached one) from cache_root without refresh; discovery fails, so any network step raises AssertionError
    def fetch(self, cache_root, identifier=None):

        with patch.object(fulltext, "discover", side_effect=AssertionError("network request")):
            return fulltext.fetch_one(identifier or self.identifier, source="auto", cache_root=cache_root, refresh=False, use_unpaywall=False, timeout=5, max_bytes=10_000_000, environ={})

    def test_cached_manifest_is_reused_until_its_text_changes(self):

        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            text       = self.cached_files(cache_root, "fulltext", "article.html", b"original artifact", "original full text")
            # Every spelling of the identifier reads the one cached manifest and reports its own spelling
            for spelling in (self.identifier, "2401.00001", "https://arxiv.org/abs/2401.00001"):
                with self.subTest(spelling=spelling):
                    self.assertEqual(self.fetch(cache_root, spelling)["input"], spelling)
            text.write_text("modified full text", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "network request"):
                self.fetch(cache_root)

    def test_cached_scan_keeps_the_artifact_as_content_identity(self):

        body = b"%PDF-1.7 scanned pages"
        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            self.cached_files(cache_root, "needs_visual_reading", "article.pdf", body, "page 1", content_sha256=fulltext.sha256_bytes(body))
            self.assertEqual(self.fetch(cache_root)["status"], "needs_visual_reading")

    def test_cached_html_from_an_earlier_extraction_is_prepared_again_locally(self):

        html = article_html(extra="The field exceeds 2 × 10<sup>16</sup> G.")
        with tempfile.TemporaryDirectory() as temporary:
            cache_root   = Path(temporary)
            earlier_text = self.cached_selection(cache_root, html.encode(), "html", {"words": 10}, PAPER["title"])
            result       = self.fetch(cache_root)
            selected     = result["selected"]
            self.assertEqual(selected["statistics"]["text_mode"], fulltext.HTML_TEXT_MODE)
            self.assertIn("10^{16}", Path(selected["text_path"]).read_text(encoding="utf-8"))
            self.assertEqual(selected["retrieved_at"], "2026-01-01T00:00:00Z")
            self.assertIn("text_prepared_again_from_cached_artifact", result["warnings"])
            self.assertIn("selected_fulltext_is_preprint", result["warnings"])
            # Earlier text stays in place for manifests that still name it, and the manifest written back is reused as it is
            self.assertEqual(earlier_text.read_text(encoding="utf-8"), "flattened 2 × 1016 G")
            with patch.object(fulltext, "prepare_artifact", side_effect=AssertionError("prepared again")):
                self.assertEqual(self.fetch(cache_root)["selected"], selected)

    def test_cached_pdf_from_layout_extraction_is_prepared_again_locally(self):

        text = "Pulsar timing " + "residuals constrain the binary orbit well " * 60
        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            self.cached_selection(cache_root, b"%PDF-1.4 cached article", "pdf", {"extractor": "pdftotext", "pages": 10}, "Pulsar timing")
            with patch.object(fulltext, "pdf_page_count", return_value=(10, "pdfinfo")), patch.object(fulltext, "extract_pdf_text", return_value=(text, "pdftotext", None)) as extract:
                result = self.fetch(cache_root)
            extract.assert_called_once()
            self.assertEqual(result["status"], "fulltext")
            self.assertEqual(result["selected"]["statistics"]["text_mode"], fulltext.PDF_TEXT_MODE)

    def test_cached_artifact_that_no_longer_validates_is_retrieved_again(self):

        landing = f"<html><head><title>{PAPER['title']}</title></head><body><article><h1>{PAPER['title']}</h1><h2>Abstract</h2><p>{ABSTRACT_TEXT}</p><h2>References</h2></article></body></html>"
        with tempfile.TemporaryDirectory() as temporary:
            cache_root = Path(temporary)
            self.cached_selection(cache_root, landing.encode(), "html", {}, PAPER["title"])
            with self.assertRaisesRegex(AssertionError, "network request"):
                self.fetch(cache_root)


class ImportTests(unittest.TestCase):

    # Import the local copy at path as the published version of the DISCOVERED paper, requested as identifier, into root/cache;
    # return the manifest and the patched discover
    def import_file(self, path, root, source_url=None, identifier=PAPER["bibcode"]):

        with patch.object(fulltext, "discover", return_value=dict(DISCOVERED)) as discover:
            manifest = fulltext.import_local(path, identifier, version="published", source_url=source_url, cache_root=root / "cache", timeout=5, max_bytes=10_000_000, environ={})

        return manifest, discover

    def test_user_supplied_html_becomes_a_full_text_manifest(self):

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "Zhang 2023.html"
            path.write_text(article_html(), encoding="utf-8")
            manifest, discover = self.import_file(path, root, source_url=f"https://doi.org/{PAPER['doi']}")
            self.assertFalse(discover.call_args.kwargs["find_candidates"])
            selected = manifest["selected"]
            self.assertEqual(manifest["status"], "fulltext")
            self.assertEqual((selected["candidate"]["source"], selected["candidate"]["version"]), ("user", "published"))
            self.assertEqual(selected["final_url"], f"https://doi.org/{PAPER['doi']}")
            self.assertEqual(manifest["volume"], PAPER["volume"])
            self.assertIn("user_supplied_artifact", manifest["warnings"])
            self.assertTrue(Path(manifest["manifest_path"]).is_file())
            self.assertTrue(Path(selected["text_path"]).is_file())
            # The local source path stays out of the manifest.
            self.assertNotIn(json.dumps(str(path))[1:-1], json.dumps(manifest))

    def test_pdf_without_a_usable_text_layer_is_kept_for_visual_reading(self):

        body = b"%PDF-1.7\nscan"
        for extracted, warning in ((("page 1", "pdftotext", None), "pdf_text_layer_sparse_or_missing"), ((None, None, "No PDF text extractor is installed."), "pdf_text_extractor_unavailable")):
            with self.subTest(warning=warning), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / "scan.pdf"
                path.write_bytes(body)
                with patch.object(fulltext, "pdf_page_count", return_value=(12, "pdfinfo")), patch.object(fulltext, "extract_pdf_text", return_value=extracted):
                    manifest, _discover = self.import_file(path, root)
                self.assertEqual(manifest["status"], "needs_visual_reading")
                self.assertEqual(manifest["selected"]["content_sha256"], fulltext.sha256_bytes(body))
                self.assertIn(warning, manifest["warnings"])
                self.assertIn("pdf_identity_requires_visual_check", manifest["warnings"])

    def test_import_checks_the_article_identity_and_provenance(self):

        with tempfile.TemporaryDirectory() as temporary:
            root  = Path(temporary)
            other = root / "other.html"
            other.write_text(article_html(title="Solar wind turbulence"), encoding="utf-8")
            fake = root / "fake.pdf"
            fake.write_bytes(b"Access denied")
            other_pdf = root / "other.pdf"
            other_pdf.write_bytes(b"%PDF-1.7\nother article")
            other_text = "Solar wind turbulence\n" + "The residuals constrain the binary orbit well. " * 30
            with self.assertRaisesRegex(fulltext.FullTextError, "title"):
                self.import_file(other, root)
            with (
                patch.object(fulltext, "pdf_page_count", return_value=(1, "pdfinfo")),
                patch.object(fulltext, "find_executable", return_value="pdftotext"),
                patch.object(fulltext.subprocess, "run", side_effect=partial(fake_pdftotext, output=other_text)),
                self.assertRaisesRegex(fulltext.FullTextError, "title"),
            ):
                self.import_file(other_pdf, root)
            with self.assertRaisesRegex(fulltext.FullTextError, "PDF file signature"):
                self.import_file(fake, root)
            with self.assertRaisesRegex(fulltext.FullTextError, "HTTPS"):
                self.import_file(other, root, source_url="http://example.org/paper")
            with self.assertRaisesRegex(fulltext.FullTextError, "2304.14665v1.*2304.14665v2"):
                self.import_file(other, root, source_url="https://arxiv.org/abs/2304.14665v2", identifier="arXiv:2304.14665v1")
            with self.assertRaisesRegex(fulltext.FullTextError, "does not exist"):
                self.import_file(root / "missing.pdf", root)
            # A rejected copy leaves no file in the cache, though a PDF is stored to extract its text
            self.assertEqual([path for path in (root / "cache").rglob("*") if path.is_file()], [])

    def test_import_command_captures_metadata(self):

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "article.html"
            path.write_text(article_html(), encoding="utf-8")
            output = io.StringIO()
            args   = ["import", str(path), "--identifier", PAPER["bibcode"], "--version", "accepted", "--cache-dir", str(root / "cache"), "--library-dir", str(root / "library")]
            with patch.object(fulltext, "discover", return_value=dict(DISCOVERED)):
                code = fulltext.run(args, environ={}, stdout=output)
            self.assertEqual(code, 0)
            summary = json.loads(output.getvalue())["results"][0]
            self.assertEqual((summary["version"], summary["source"]), ("accepted", "user"))
            self.assertTrue(summary["sections"])
            self.assertNotIn("selected", summary)
            self.assertEqual(summary["literature"]["status"], "captured")
            (step,) = summary["literature"]["owed"]
            self.assertIn("the accepted version", step)
            self.assertIn(summary["manifest_path"], step)
            result   = json.loads(Path(summary["manifest_path"]).read_text(encoding="utf-8"))
            prepared = {
                "article_status"  : "fulltext",
                "manifest_path"   : result["manifest_path"],
                "version_kind"    : "accepted",
                "artifact_sha256" : result["selected"]["sha256"],
                "content_sha256"  : result["selected"]["content_sha256"],
                "arxiv_versions"  : [],
            }
            self.assertEqual(fulltext.prepared_article(result), prepared)
            self.assertEqual(fulltext.prepared_article({"status": "abstract_only", "selected": None}), {"article_status": "abstract_only", "manifest_path": None})
            versioned = {"selected": {"final_url": "https://arxiv.org/html/2304.14665v2", "candidate": {"url": "https://arxiv.org/html/2304.14665V2"}}}
            self.assertEqual(fulltext.arxiv_version_labels(versioned), ["2304.14665v2"])
            with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
                fulltext.build_parser().parse_args(["import", str(path), "--identifier", PAPER["bibcode"]])


if __name__ == "__main__": unittest.main()

# fmt: on
