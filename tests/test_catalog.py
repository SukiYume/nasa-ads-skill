# fmt: off

# Tests of library_catalog.py, the search capture, completion, organization, and citation layer of the literature
# library, together with the library operations it drives in literature_db.py and the read-only Web server. The tests cover:
#   1. Search and fetch capture: owed readings per article version, identity merges of preprints and publications.
#   2. Completion reports, classification batches, browsing, and nested collections.
#   3. Citations: official SciX exports, generated BibTeX, and the cache invalidation after metadata refreshes.
#   4. Captured records through ingest, identity merges, audit, and backup and restore.
#   5. The Web API: search, detail, export, statistics, origin checks, and input bounds.
# Run: python -m unittest discover -s tests -p test_catalog.py (from the repository root)

import io, json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from support import PAPER, FakeResponse, LibraryTestCase, RecordingOpener, paper_metadata, sample_digest, sample_manifest, serve
import ads_api, fulltext, library_web
import literature_db as lib
import library_catalog as catalog


# SciX search record of the sample paper
def source_record(bibcode=PAPER["bibcode"], title=PAPER["title"]):

    return {
        "bibcode"    : bibcode,
        "title"      : [title],
        "author"     : list(PAPER["author"]),
        "abstract"   : PAPER["abstract"],
        "year"       : PAPER["year"],
        "pub"        : PAPER["pub"],
        "doctype"    : PAPER["doctype"],
        "doi"        : [PAPER["doi"]],
        "identifier" : [f"arXiv:{PAPER['arxiv_id']}"],
        "volume"     : PAPER["volume"],
        "page"       : [PAPER["page"]],
    }


# sample_manifest of an article fetched as the arXiv preprint of the sample paper
def preprint_manifest(root):

    manifest = sample_manifest(root)
    manifest.update(input=f"arXiv:{PAPER['arxiv_id']}", input_type="arxiv", normalized_identifier=PAPER["arxiv_id"], bibcode="2023arXiv230414665Z", doctype="eprint", pub="arXiv e-prints", doi=[PAPER["arxiv_doi"]])

    return manifest


# Id of the only paper in the library
def only_paper_id(connection):

    (paper_id,) = connection.execute("SELECT id FROM papers").fetchone()

    return paper_id


class CatalogTests(LibraryTestCase):

    # Capture records (default: one source_record) as a SciX search for "FRB polarization" that found 50 papers; kwargs go to capture_search
    def capture(self, records=None, **kwargs):

        records = [source_record()] if records is None else records
        payload = {"response": {"numFound": 50, "docs": records}}

        return catalog.capture_search(self.connection, payload, query="FRB polarization", parameters={"rows": len(records), "start": 0}, **kwargs)

    # Manifest of an article that fetch prepared in its own cache directory self.root/name
    #   version : candidate version kind (published, preprint, ...)
    #   url     : candidate and final URL; the sample URL when None
    def prepared(self, name, *, version, url=None):

        directory = self.root / name
        directory.mkdir()
        manifest                                     = sample_manifest(directory, body=f"<html>{name}</html>".encode(), text_body=f"The {name} text of the article.")
        manifest["manifest_path"]                    = str(directory / "manifest.json")
        manifest["selected"]["candidate"]["version"] = version
        if url:
            manifest["selected"]["candidate"]["url"] = url
            manifest["selected"]["final_url"]        = url

        return manifest

    # Record a fetch of a prepared article in collection FRB/Polarization, as fulltext.py fetch does, and return the capture result
    def fetch_run(self, manifest):

        payload    = {"response": {"numFound": 1, "docs": [manifest]}}
        parameters = {"command": "fulltext", **fulltext.prepared_article(manifest)}

        return catalog.capture_search(self.connection, payload, query=manifest["input"], parameters=parameters, collections=["FRB/Polarization"], refresh_metadata=False)

    # (version kind, manifest path) of each reading the completion report still owes; scope is run_id or recent_hours
    def owed_readings(self, **scope):

        report = catalog.completion_report(self.connection, **scope)

        return [(item["version_kind"], item["manifest_path"]) for item in report["needs_reading"]]

    # Store the read preprint (noted, in FRB/Polarization) and the publication (in FRB/Statistics) as two papers,
    # as before SciX links them
    def separate_preprint_and_publication(self):

        self.ingest(preprint_manifest(self.source))
        preprint_id = self.lookup("arXiv:2304.14665")["paper_id"]
        with self.connection:
            catalog.annotate_paper(self.connection, preprint_id, collections=["FRB/Polarization"], note="Read before publication.")
        self.capture([{**source_record(), "identifier": []}], collections=["FRB/Statistics"])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0], 2)

    # Check that separate_preprint_and_publication now forms one reusable publication with both collections, the note, and a clean audit
    def assert_merged_publication(self):

        papers = self.connection.execute("SELECT * FROM papers").fetchall()
        self.assertEqual(len(papers), 1)
        self.assertEqual(papers[0]["bibcode"], "2023ApJ...955..142Z")
        self.assertEqual(papers[0]["doctype"], "article")
        paper_id     = papers[0]["id"]
        organization = catalog.paper_organization(self.connection, paper_id)
        self.assertEqual(organization["collections"], ["FRB/Polarization", "FRB/Statistics"])
        self.assertEqual([note["text"] for note in organization["notes"]], ["Read before publication."])
        self.assertEqual(self.lookup("arXiv:2304.14665")["paper_id"], paper_id)
        self.assertEqual(self.lookup()["reuse_status"], "reusable")
        audit = lib.audit_library(self.connection, self.fts5, self.library, verify_hashes=True)
        self.assertEqual(audit["errors"], [])
        self.assertNotIn("search_document_drift", [item["kind"] for item in audit["warnings"]])

    # Ingest one article text as two papers: the arXiv v1 preprint and a DOI-only v2 record in another HTML wrapper
    #   conflicting : add a finding to the preprint digest so the two stored digests differ
    #   return      : the ingest results of the preprint and of the DOI-only record
    def separate_duplicate_readings(self, *, conflicting=False):

        preprint                                     = preprint_manifest(self.source)
        preprint["selected"]["candidate"]["version"] = "preprint"
        preprint["selected"]["final_url"]            = "https://arxiv.org/html/2304.14665v1"
        digest                                       = sample_digest()
        if conflicting:
            finding              = dict(digest["facets"][0]["findings"][0])
            finding["statement"] = "Independent evidence from the preprint reading."
            digest["facets"][0]["findings"].append(finding)
        first              = self.ingest(preprint, digest)
        publication_source = self.root / "publication-source"
        publication_source.mkdir()
        publication = sample_manifest(publication_source, body=b"<html>another wrapper for the same text</html>")
        publication.update(arxiv_ids=[], doi=["10.3847/1538-4357/aced0b"])
        publication["selected"]["candidate"]["version"] = "preprint"
        publication["selected"]["final_url"]            = "https://arxiv.org/html/2304.14665v2"
        second                                          = self.ingest(publication)
        self.assertNotEqual(first["paper_id"], second["paper_id"])
        self.assertEqual(first["content_sha256"], second["content_sha256"])

        return first, second

    def test_fetched_article_stays_owed_until_its_digest_is_ingested(self):

        manifest      = self.prepared("published", version="published")
        abstract_only = self.fetch_run({**manifest, "status": "abstract_only", "selected": None})
        self.assertEqual(abstract_only["owed"], [])

        fetched = self.fetch_run(manifest)
        self.assertEqual(len(fetched["owed"]), 1)
        self.assertIn(f'ingest --manifest "{manifest["manifest_path"]}"', fetched["owed"][0])
        report = catalog.completion_report(self.connection, run_id=fetched["run_id"])
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual([item["identifier"] for item in report["needs_reading"]], ["2023ApJ...955..142Z"])
        earlier = catalog.completion_report(self.connection, run_id=abstract_only["run_id"])
        self.assertEqual(earlier["needs_reading"], [])
        self.assertEqual(len(self.owed_readings(recent_hours=1)), 1)
        self.assertEqual(len(self.owed_readings()), 1)
        output = io.StringIO()
        self.assertEqual(lib.run(["--library-dir", str(self.library), "check", "--recent", "1"], stdout=output), 1)
        self.assertEqual(len(json.loads(output.getvalue())["needs_reading"]), 1)

        self.ingest(manifest)
        report = catalog.completion_report(self.connection, run_id=fetched["run_id"])
        self.assertEqual((report["status"], report["needs_reading"]), ("complete", []))
        self.assertEqual(self.fetch_run(manifest)["already_read"], ["2023ApJ...955..142Z"])

    def test_published_version_stays_owed_after_its_preprint_was_read(self):

        preprint  = self.prepared("preprint", version="preprint")
        published = self.prepared("published", version="published")
        self.ingest(preprint)
        fetched = self.fetch_run(published)
        self.assertEqual(len(fetched["owed"]), 1)
        self.assertIn(published["manifest_path"], fetched["owed"][0])
        self.assertEqual(self.owed_readings(run_id=fetched["run_id"]), [("published", published["manifest_path"])])
        self.ingest(published)
        self.assertEqual(self.owed_readings(), [])

    def test_explicit_arxiv_versions_are_owed_separately(self):

        first       = self.prepared("v1", version="preprint", url="https://arxiv.org/html/2304.14665v1")
        second      = self.prepared("v2", version="preprint", url="https://arxiv.org/html/2304.14665v2")
        unversioned = self.prepared("latest", version="preprint")
        self.fetch_run(first)
        self.fetch_run(second)
        self.assertEqual(self.owed_readings(), [("preprint", first["manifest_path"]), ("preprint", second["manifest_path"])])
        self.ingest(first)
        self.assertEqual(self.owed_readings(), [("preprint", second["manifest_path"])])
        self.assertEqual(self.fetch_run(unversioned)["owed"], [])
        self.ingest(second)
        self.assertEqual(self.owed_readings(), [])

    def test_recent_check_covers_only_runs_inside_the_window(self):

        result = self.fetch_run(self.prepared("published", version="published"))
        self.connection.execute("UPDATE search_runs SET created_at = '2020-01-01T00:00:00Z' WHERE id = ?", (result["run_id"],))
        self.connection.commit()
        recent = catalog.completion_report(self.connection, recent_hours=24)
        self.assertEqual((recent["status"], recent["papers"], recent["needs_reading"]), ("complete", 0, []))
        self.assertEqual(len(self.owed_readings()), 1)

    def test_completion_requires_a_topic_once_a_paper_has_a_digest(self):

        result = self.capture()
        self.assertEqual(result["owed"], [])
        self.assertEqual(catalog.completion_report(self.connection, run_id=result["run_id"])["status"], "complete")
        self.ingest()
        report = catalog.completion_report(self.connection, run_id=result["run_id"])
        self.assertEqual((report["status"], len(report["needs_classification"])), ("incomplete", 1))
        output = io.StringIO()
        self.assertEqual(lib.run(["--library-dir", str(self.library), "check", "--run-id", str(result["run_id"])], stdout=output), 1)
        batch = [{"identifier": "2023ApJ...955..142Z", "collections": ["FRB/Polarization"], "tags": ["FAST"], "roles": ["discussion"]}]
        catalog.organize_batch(self.connection, batch)
        tags = self.connection.execute("SELECT COUNT(*) FROM paper_tags").fetchone()[0]
        catalog.organize_batch(self.connection, batch)
        self.assertEqual(catalog.completion_report(self.connection)["status"], "complete")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM paper_tags").fetchone()[0], tags)

    def test_full_digest_has_list_summary_without_search_brief(self):

        self.ingest()
        item = catalog.browse(self.connection, self.fts5)["results"][0]
        self.assertEqual(item["snippet"], sample_digest()["overview"]["summary"])

    def test_official_export_import_preserves_tex_and_rejects_unknown_record_atomically(self):

        self.capture()
        entry = "@ARTICLE{2023ApJ...955..142Z, title={{FRB} and {\\alpha}}, author={{Zhang}, Y.}}\n"
        with self.assertRaises(lib.LiteratureError):
            catalog.import_ads_citations(self.connection, entry + "@article{2016PhRvL.116f1102A, title={Other}}")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM citations").fetchone()[0], 0)
        catalog.import_ads_citations(self.connection, entry)
        self.assertEqual(catalog.citation_for_paper(self.connection, 1)["bibtex"], entry)

    def test_metadata_refresh_invalidates_only_changed_bibliography_cache(self):

        record = source_record()
        self.capture([record])
        entry = "@article{2023ApJ...955..142Z, title={Original}, year={2023}}\n"
        catalog.import_ads_citations(self.connection, entry)
        self.capture([{**record, "abstract": "Revised source abstract."}])
        self.assertEqual(catalog.citation_for_paper(self.connection, 1)["source"], "ads")
        self.capture([{**record, "year": "2024"}])
        citation = catalog.citation_for_paper(self.connection, 1)
        self.assertEqual(citation["source"], "stored-metadata")
        self.assertIn("year = {2024}", citation["bibtex"])

    def test_capture_merges_preprint_once_scix_links_publication(self):

        self.separate_preprint_and_publication()
        result = self.capture([{**source_record(), "identifier": ["arXiv:2304.14665"]}])
        self.assertEqual(result["captured"], 1)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM search_hits").fetchone()[0], 2)
        self.assert_merged_publication()

    def test_duplicate_reading_conflict_preserves_both_records(self):

        self.separate_duplicate_readings(conflicting=True)
        before  = tuple(self.connection.iterdump())
        actions = {
            "capture" : self.capture,
            "ingest"  : self.ingest,
            "enrich"  : lambda: lib.enrich_paper_metadata(self.connection, paper_metadata()),
        }
        for name, action in actions.items():
            with self.subTest(operation=name):
                with self.assertRaises(lib.LiteratureError):
                    action()
                self.assertFalse(self.connection.in_transaction)
                self.assertEqual(tuple(self.connection.iterdump()), before)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM digests").fetchone()[0], 2)

        # A first, valid run and a second identity conflict form one batch, on the first attempt and on retry.
        args    = lib.build_parser().parse_args(["capture", "--results", "-"])
        payload = {"results": [{"title": "Other paper", "doi": ["10.1000/independent"]}, paper_metadata()]}
        for _attempt in range(2):
            with self.assertRaises(lib.LiteratureError):
                catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps(payload)))
            self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_duplicate_versions_preserve_artifacts_and_arxiv_labels(self):

        first, second = self.separate_duplicate_readings()
        self.capture()
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 1)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM digests").fetchone()[0], 1)
        for label, original in (("v1", first), ("v2", second)):
            with self.subTest(label=label):
                result = self.lookup("arXiv:2304.14665" + label, artifact_hash=original["artifact_sha256"])
                self.assertEqual(result["reuse_status"], "reusable")
                self.assertEqual(result["version"]["id"], second["version_id"])
        self.assertEqual({row[0] for row in self.connection.execute("SELECT sha256 FROM artifacts")}, {first["artifact_sha256"], second["artifact_sha256"]})
        audit = lib.audit_library(self.connection, self.fts5, self.library, verify_hashes=True)
        self.assertEqual(audit["errors"], [])
        self.assertNotIn("search_document_drift", [item["kind"] for item in audit["warnings"]])

    def test_ingest_write_failure_rolls_back_identity_merge(self):

        self.separate_preprint_and_publication()
        before = tuple(self.connection.iterdump())
        for step in ("store_objects", "insert_digest"):
            with self.subTest(step=step):
                with patch.object(lib, step, side_effect=RuntimeError("write failed")):
                    with self.assertRaisesRegex(RuntimeError, "write failed"):
                        self.ingest()
                self.assertFalse(self.connection.in_transaction)
                self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_capture_cli_distinguishes_search_results_from_recovered_manifests(self):

        original = source_record()
        self.capture([original])
        updated  = {**original, "title": ["Revised title"], "abstract": "Revised source abstract."}
        args     = lib.build_parser().parse_args(["capture", "--results", "-"])
        payloads = ({"response": {"numFound": 1, "docs": [updated]}}, paper_metadata(), {"results": [paper_metadata()]})
        for payload in payloads:
            catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps(payload)))
            paper = self.connection.execute("SELECT * FROM papers").fetchone()
            self.assertEqual(paper["title"], "Revised title")
            self.assertEqual(paper["abstract"], updated["abstract"])
        with self.assertRaises(lib.LiteratureError):
            catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps([updated])))

        # The saved output of a fetch is stored from the manifest its result names, under the --query given, and the article
        # stays owed until it is read; the result of an article the fetch could not prepare is passed over
        manifest = self.prepared("recovered", version="published")
        saved    = fulltext.result_summary(manifest)
        failed   = {"input": "10.1000/unreachable", "status": "error", "error": "No source returned the article."}
        Path(manifest["manifest_path"]).write_text(json.dumps(manifest), encoding="utf-8")
        queried  = lib.build_parser().parse_args(["capture", "--results", "-", "--query", "FRB 20220912A polarization"])
        report   = catalog.execute_command(queried, self.connection, self.library, {}, io.StringIO(json.dumps({"results": [saved, failed]})))
        self.assertEqual(self.owed_readings(run_id=report["run_id"]), [("published", manifest["manifest_path"])])
        runs = catalog.execute_command(lib.build_parser().parse_args(["runs"]), self.connection, self.library, {}, io.StringIO())["results"]
        self.assertEqual((runs[0]["id"], runs[0]["query"]), (report["run_id"], "FRB 20220912A polarization"))

        # A saved result is refused while its manifest is gone or a later fetch has rewritten it for another copy, and a batch
        # holding such a result stores none of its results
        before    = tuple(self.connection.iterdump())
        lost      = fulltext.result_summary(self.prepared("lost", version="published"))  # its manifest was never written
        refreshed = {**self.prepared("refreshed", version="published"), "manifest_path": manifest["manifest_path"]}
        for results in ([lost], [saved, lost]):
            with self.subTest(results=len(results)), self.assertRaises(lib.LiteratureError):
                catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps({"results": results})))
        Path(manifest["manifest_path"]).write_text(json.dumps(refreshed), encoding="utf-8")
        with self.assertRaises(lib.LiteratureError):
            catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps({"results": [saved]})))
        self.assertEqual(tuple(self.connection.iterdump()), before)

        # A manifest is stored as it is, whatever the file it names holds by then
        report = catalog.execute_command(args, self.connection, self.library, {}, io.StringIO(json.dumps(manifest)))
        self.assertEqual(self.owed_readings(run_id=report["run_id"]), [("published", manifest["manifest_path"])])

    def test_preprint_upgrades_to_doi_only_publication_before_journal_indexing(self):

        preprint = {**source_record(bibcode="2023arXiv230414665Z"), "doctype": "eprint", "pub": "arXiv e-prints", "property": ["NOT REFEREED"]}
        self.capture([preprint])
        catalog.import_ads_citations(self.connection, "@misc{2023arXiv230414665Z, title={Preprint}, year={2023}}\n")
        publication = {**source_record(), "bibcode": None, "title": ["Published title"], "abstract": "Published source abstract.", "property": ["REFEREED"]}
        self.capture([publication])
        for _ in range(2):
            self.capture([preprint])
            paper = self.connection.execute("SELECT * FROM papers").fetchone()
            self.assertIsNone(paper["bibcode"])
            self.assertEqual(paper["doctype"], "article")
            self.assertEqual(paper["pub"], publication["pub"])
            self.assertEqual(paper["title"], publication["title"][0])
            self.assertEqual(paper["abstract"], publication["abstract"])
            self.assertEqual(json.loads(paper["metadata_json"])["property"], ["REFEREED"])
            citation = catalog.citation_for_paper(self.connection, paper["id"])
            self.assertEqual(citation["source"], "stored-metadata")
            self.assertIn("journal = {The Astrophysical Journal}", citation["bibtex"])
        self.capture([{**publication, "bibcode": source_record()["bibcode"]}])
        paper = self.connection.execute("SELECT * FROM papers").fetchone()
        self.assertEqual(paper["bibcode"], source_record()["bibcode"])
        self.assertEqual(lib.find_paper_by_identifier(self.connection, preprint["bibcode"])["id"], paper["id"])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0], 1)

    def test_audit_covers_metadata_only_records_and_source_snapshot_integrity(self):

        record = source_record()
        record.update(author=[], abstract="")
        self.capture([record])
        audit    = lib.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        warnings = {item["kind"]: item for item in audit["warnings"]}
        self.assertEqual(warnings["incomplete_metadata"]["counts"]["authors"], 1)
        self.assertEqual(warnings["incomplete_metadata"]["counts"]["abstract"], 1)
        self.assertNotIn("catalog_completion", warnings)
        self.assertEqual(len(audit["information"]["missing_cached_citations"]), 1)
        with self.connection:
            self.connection.execute("UPDATE briefs SET source_hash = 'changed'")
        audit = lib.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        self.assertIn("invalid_source_snapshots", {item["kind"] for item in audit["errors"]})

    def test_audit_reports_malformed_source_without_crashing(self):

        self.capture()
        with self.connection:
            self.connection.execute("UPDATE briefs SET source_json = '{'")
        audit  = lib.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        errors = {item["kind"]: item for item in audit["errors"]}
        self.assertEqual(errors["invalid_source_snapshots"]["brief_ids"], [1])

    def test_nested_collections_count_distinct_papers_and_preserve_notes(self):

        self.capture(collections=["FRB/Polarization/Circular", "FRB/Polarization"], roles=["methods"])
        paper_id = only_paper_id(self.connection)
        with self.connection:
            catalog.annotate_paper(self.connection, paper_id, tags=["FAST"], note="My method comparison.")
            catalog.annotate_paper(self.connection, paper_id, note="My second reading.")
        tree = catalog.collection_tree(self.connection)
        self.assertEqual(tree["collections"][0]["count"], 1)
        self.assertEqual(tree["collections"][0]["children"][0]["count"], 1)
        found = catalog.browse(self.connection, self.fts5, collection="FRB", role="methods", tag="FAST")
        self.assertEqual(found["count"], 1)
        self.assertEqual(len(found["results"][0]["notes"]), 2)
        self.assertEqual(catalog.browse(self.connection, self.fts5, collection="FR")["count"], 0)

    def test_bibtex_offline_metadata_is_escaped_and_identified(self):

        self.capture([source_record(title="A & B {sample} 50% of H<sub>2</sub>O <i>in</i> &lt;1<sup>3</sup>")])
        citation = catalog.citation_for_paper(self.connection, only_paper_id(self.connection))
        self.assertEqual(citation["source"], "stored-metadata")
        self.assertIn(r"title = {{A \& B \{sample\} 50\% of H\textsubscript{2}O in \textless{}1\textsuperscript{3}}}", citation["bibtex"])
        self.assertIn("volume = {955}", citation["bibtex"])
        self.assertIn("pages = {142}", citation["bibtex"])
        self.assertIn("doi = {10.3847/1538-4357/aced0b}", citation["bibtex"])

        # A paper known only by a bibcode of its identifier list, or by an arXiv DOI that names no arXiv ID, cites that identifier
        self.capture([{"title": ["Listed bibcode"], "identifier": ["2016PhRvL.116f1102A"]}, {"title": ["arXiv DOI"], "doi": ["10.48550/arXiv.unknown"]}])
        expected = {
            "Listed bibcode" : ("2016PhRvL.116f1102A", "https://scixplorer.org/abs/2016PhRvL.116f1102A/abstract"),
            "arXiv DOI"      : ("doi:10.48550/arXiv.unknown", "https://doi.org/10.48550/arXiv.unknown"),
        }
        for title, (key, url) in expected.items():
            paper_id = self.connection.execute("SELECT id FROM papers WHERE title = ?", (title,)).fetchone()[0]
            citation = catalog.citation_for_paper(self.connection, paper_id)
            self.assertEqual(citation["citekey"], key)
            self.assertIn(f"url = {{{url}}}", citation["bibtex"])

    def test_official_citation_is_fetched_once_and_survives_offline_export(self):

        self.capture()
        body    = b"@ARTICLE{2023ApJ...955..142Z,\n title={Verified ADS entry}\n}\n"
        command = ["--library-dir", str(self.library), "citations"]
        with patch.object(ads_api, "request_api", return_value=ads_api.ApiResponse(body, {})) as request:
            for _ in range(2): self.assertEqual(lib.run([*command, "--all", "--fetch"], environ={"ADS_API_TOKEN": "test-token"}, stdout=io.StringIO()), 0)
        self.assertEqual(request.call_count, 1)
        output = io.StringIO()
        with patch.object(ads_api, "request_api", side_effect=AssertionError("Offline export made a network call")):
            self.assertEqual(lib.run([*command, PAPER["bibcode"], PAPER["bibcode"]], stdout=output), 0)
        self.assertEqual(output.getvalue(), body.decode())

    def test_capture_then_complete_ingest_keeps_one_paper_and_organization(self):

        self.capture(collections=["FRB/Methods"])
        paper_id = only_paper_id(self.connection)
        ingested = self.ingest()
        self.assertEqual(ingested["paper_id"], paper_id)
        self.assertEqual(self.lookup()["reuse_status"], "reusable")
        self.assertIn("FRB/Methods", self.lookup()["collections"])
        self.assertEqual(lib.list_library(self.connection, topics=[], year_from=None, year_to=None, limit=10)["count"], 1)

    def test_backup_and_restore_work_without_original_library(self):

        self.capture(collections=["FRB/Methods"])
        self.ingest()
        backup = self.root / "backup"
        lib.create_library_backup(self.connection, self.fts5, self.library, str(backup))
        self.connection.close()
        self.library.rename(self.root / "unavailable-original")
        restored = self.root / "restored"
        lib.restore_library(backup, restored)
        self.connection, self.fts5 = lib.connect_library_readonly(restored)
        lookup                     = self.lookup()
        self.assertEqual(lookup["reuse_status"], "reusable")
        self.assertTrue(Path(lookup["version"]["text_path"]).is_relative_to(restored))
        self.assertEqual(lib.audit_library(self.connection, self.fts5, restored, verify_hashes=True)["errors"], [])
        self.assertEqual(catalog.collection_tree(self.connection)["count"], 2)

    def test_default_api_search_captures_in_requested_library(self):

        payload  = {"response": {"numFound": 1, "docs": [source_record()]}}
        out, err = io.StringIO(), io.StringIO()
        code     = ads_api.run(
            ["--library-dir", str(self.library), "search", "-q", "FRB", "--collection", "FRB"],
            environ = {"ADS_API_TOKEN": "test-secret"},
            stdout  = out,
            stderr  = err,
            opener  = RecordingOpener(FakeResponse(json.dumps(payload).encode())),
        )
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["literature"]["captured"], 1)
        self.assertEqual(self.lookup()["brief"]["evidence_level"], "abstract")
        self.assertNotIn("test-secret", out.getvalue())

    def test_failed_capture_preserves_ads_response_and_failure_status(self):

        payload  = {"response": {"numFound": 1, "docs": [{"bibcode": "bad"}]}}
        out, err = io.StringIO(), io.StringIO()
        code     = ads_api.run(
            ["--library-dir", str(self.library), "search", "-q", "FRB"],
            environ = {"ADS_API_TOKEN": "token"},
            stdout  = out,
            stderr  = err,
            opener  = RecordingOpener(FakeResponse(json.dumps(payload).encode())),
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["response"], payload["response"])
        self.assertEqual(json.loads(out.getvalue())["literature"]["status"], "failed")


class WebTests(unittest.TestCase):

    def setUp(self):

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)  # Registered first, so it runs after the server has stopped
        self.library     = Path(temporary.name) / "library"
        connection, _fts = lib.connect_library(self.library)
        payload          = {"response": {"numFound": 1, "docs": [source_record(title="<script>alert(1)</script> Polarization")]}}
        catalog.capture_search(connection, payload, query="polarization", parameters={}, collections=["FRB/Polarization"])
        self.paper_id = only_paper_id(connection)
        connection.close()
        server    = serve(self, library_web.make_server(self.library, 0))
        self.base = f"http://127.0.0.1:{server.server_port}"

    # Open path on the test server with the given request headers
    def get(self, path, headers=None):

        return urlopen(Request(self.base + path, headers=headers or {}), timeout=5)

    def test_search_detail_hierarchy_and_citation_export(self):

        with self.get("/api/papers?query=Polarization&collection=FRB") as response:
            data = json.load(response)
        self.assertEqual(data["count"], 1)
        with self.get("/api/paper?id=" + str(self.paper_id)) as response:
            paper = json.load(response)
        self.assertIn("<script>", paper["paper"]["title"])
        with self.get("/api/citations?ids=" + str(self.paper_id)) as response:
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertIn("@article", response.read().decode())
        with self.get("/api/collections") as response:
            self.assertEqual(json.load(response)["collections"][0]["children"][0]["name"], "Polarization")

    def test_filtered_export_and_live_library_stats(self):

        with self.get("/api/citations?view=filtered&collection=FRB&year_from=2020") as response:
            self.assertIn("2023ApJ...955..142Z", response.read().decode())
        with self.get("/api/stats") as response:
            stats = json.load(response)
        self.assertEqual(stats["library_dir"], str(self.library))
        self.assertEqual(stats["uncategorized"], 0)
        with self.assertRaises(HTTPError) as context:
            self.get("/api/citations?view=filtered&year_from=2025")
        self.assertEqual(context.exception.code, 400)

    def test_cross_origin_and_dns_rebinding_hosts_are_blocked(self):

        for headers in ({"Origin": "https://evil.example"}, {"Host": "evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(headers=headers), self.assertRaises(HTTPError) as context:
                self.get("/api/papers", headers)
            self.assertEqual(context.exception.code, 403)

    def test_static_assets_and_input_bounds(self):

        for path in ("/", "/app.js", "/style.css"):
            with self.get(path) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])
        for path in ("/api/papers?limit=10001", "/api/papers?scope=sql", "/api/citations?ids=1;DROP", "/api/artifact?version=1&kind=../secrets"):
            with self.subTest(path=path), self.assertRaises(HTTPError) as context:
                self.get(path)
            self.assertEqual(context.exception.code, 400)

    def test_http_writes_are_unavailable(self):

        with self.assertRaises(HTTPError) as context:
            urlopen(Request(self.base + "/api/papers", data=b"{}", method="POST"), timeout=5)
        self.assertEqual(context.exception.code, 501)


if __name__ == "__main__": unittest.main()

# fmt: on
