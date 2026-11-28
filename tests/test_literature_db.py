# fmt: off

# Tests of literature_db.py, the version-aware personal literature library. The tests cover:
#   1. Digest validation: rejected digests, value ranges, attribution, and blank optional fields.
#   2. Ingest and lookup: object copies, aliases, versions and wrappers, merges and replacements, enrichment, audit,
#      tampered or missing objects, restore, and the refusal of another database schema.
#   3. Reading coverage: section summaries, quote anchors, section labels, and stored passages.
#   4. Search, list, findings, and parameters, and the audit and rebuild of the FTS5 index.
#   5. The command line interface: template, ingest, compact, audit, lookup, and evidence tables.
# Run: python -m unittest discover -s tests -p test_literature_db.py (from the repository root)

import io, json, hashlib, tempfile, unittest
from pathlib import Path

from support import LibraryTestCase, sample_digest, sample_manifest
import literature_db

# Prepared text of the sample article with the sections, quotes, and table and figure references the passage tests look up
ARTICLE_TEXT = """FAST Observations of FRB 20220912A
Y. K. Zhang and D. Li

Abstract
We report FAST observations of the repeating FRB 20220912A.

1 Introduction
Repeating fast radio bursts probe magnetized environments.

3.1 Burst detections
Across seventeen sessions we detected 1076 bursts in total, and the peak
rate reached 390 bursts per hour.

The burst rate varied strongly be-
tween sessions, as Table 1 lists.

3.3 Polarization
In many bursts the circular polarization reverses sign across time or frequency.

The rotation measure stays close to zero for the high-quality sample (Figure 1).

4 Discussion
The measured rate depends on the observing cadence, which limits comparisons.

References
Hilmarsson, G. et al. 2021, ApJL, 908, L10
"""


# Text marked as Chinese prose, which the ingest command requires of digests
def mark_chinese(text):

    return "中文：" + text


# Mark every prose field of the digest as Chinese and set its language to zh-CN; changes digest in place and returns it
def in_chinese(digest):

    digest["language"] = "zh-CN"
    overview           = digest["overview"]
    for field in ("tldr", "summary"): overview[field] = mark_chinese(overview[field])
    overview["questions"] = [mark_chinese(item) for item in overview["questions"]]
    for layer in ("datasets", "methods"):
        for record in digest[layer]:
            if record.get("description"): record["description"] = mark_chinese(record["description"])
    for facet in digest["facets"]:
        facet["summary"] = mark_chinese(facet["summary"])
        for finding in facet["findings"]: finding["statement"] = mark_chinese(finding["statement"])
    for section in digest["reading"]["sections"]:
        if section.get("gist"): section["gist"] = mark_chinese(section["gist"])
    for field in ("global_limitations", "assessment"): digest[field] = [mark_chinese(item) for item in digest[field]]

    return digest


# sample_digest with an assessment, value statuses measured, measured, derived, and a limitation finding on observing cadence
def current_digest():

    digest               = sample_digest()
    digest["assessment"] = ["The RM sample is restricted to high signal-to-noise bursts."]
    statuses             = iter(["measured", "measured", "derived"])
    for facet in digest["facets"]:
        for finding in facet["findings"]:
            for value in finding["values"]: value["status"] = next(statuses)
    digest["facets"][0]["findings"].append(
        {
            "statement"  : "The measured rate depends on observing cadence.",
            "kind"       : "limitation",
            "confidence" : "high",
            "locator"    : {"section": "4"},
            "quote"      : "the measured rate depends on the observing cadence",
            "values"     : [],
            "keywords"   : ["cadence"],
        }
    )

    return digest


# Smallest complete schema 4 digest of the sample paper: only the required layers, one facet with one quoted finding
def minimal_digest():

    finding = {
        "statement"  : "The campaign detected 1076 bursts.",
        "kind"       : "measurement",
        "confidence" : "high",
        "locator"    : {"section": "3.1"},
        "quote"      : "we detected 1076 bursts in total",
        "values"     : [{"name": "burst count", "value": 1076, "status": "measured"}],
    }

    return {
        "schema_version" : literature_db.DIGEST_SCHEMA_VERSION,
        "language"       : "en",
        "overview"       : {
            "tldr"        : "FAST detected 1076 bursts from FRB 20220912A.",
            "summary"     : "A FAST campaign measured the burst count of FRB 20220912A.",
            "questions"   : ["How active is FRB 20220912A?"],
            "study_types" : ["observational"],
        },
        "facets"         : [{"key": "activity", "label": "Activity", "summary": "The source was highly active.", "findings": [finding]}],
        "reading"        : {"status": "full", "sections": ["3.1 Burst detections"]},
    }


# Section coverage of digest over page, whose sections come from headings as the manifest's HTML outline when given and
# from the text otherwise; kwargs go to section_coverage
def page_coverage(digest, page, headings=None, **kwargs):

    manifest  = {"selected": {"statistics": {"outline": headings}}} if headings else None
    validated = literature_db.validate_digest(json.loads(json.dumps(digest)))

    return literature_db.section_coverage(validated, page, literature_db.article_sections(page, manifest, validated), **kwargs)


class DigestValidationTests(unittest.TestCase):

    def test_invalid_digests_are_rejected(self):

        cases = [
            (lambda d: d.update(schema_version=1), "schema_version"),
            (lambda d: d["overview"].pop("tldr"), "overview.tldr"),
            (lambda d: d["overview"].pop("study_types"), "study_types"),
            (lambda d: d["overview"].update(study_types=["opinion"]), "study_types"),
            (lambda d: d["overview"].update(questions=[]), "question"),
            (lambda d: d["reading"].update(unread_sections=["Appendix A"]), "unread"),
            (lambda d: d["facets"][0].update(sumary="misspelled summary"), "sumary"),
            (lambda d: d["facets"][0].update(findings=[]), "findings"),
            (lambda d: d["facets"][0]["findings"][0].update(locator={}), "locator"),
            (lambda d: d["entities"][0].update(type="repeating FRB"), r"entities\[0\]\.type"),
            (lambda d: d["datasets"][0].pop("type"), r"datasets\[0\]\.type"),
            (lambda d: d["facets"][1].update(methods=["polarization calibration"]), "digest.methods"),
            (lambda d: d["facets"][0]["findings"][0]["values"][0].pop("status"), "status"),
            (lambda d: d["facets"][0]["findings"][0]["values"][0].update(status="guessed"), "status"),
            (lambda d: d["facets"][0]["findings"][0]["values"][0].update(value=float("nan")), "finite"),
            (lambda d: d["facets"][0]["findings"][0]["values"][0].update(dataset="GBT archive"), "digest.datasets"),
        ]
        for index, (change, keyword) in enumerate(cases):
            with self.subTest(case=index, keyword=keyword):
                digest = current_digest()
                change(digest)
                with self.assertRaisesRegex(literature_db.LiteratureError, keyword):
                    literature_db.validate_digest(digest)

    def test_values_accept_ranges_and_resolve_references(self):

        digest = current_digest()
        values = digest["facets"][0]["findings"][0]["values"]
        values.append({"name": "dispersion measure span", "value": "", "range": [100, 400], "unit": "pc cm^-3", "status": "measured", "dataset": "fast 2022 campaign", "method": "Burst Search"})
        added = literature_db.validate_digest(digest)["facets"][0]["findings"][0]["values"][-1]
        self.assertEqual(added["range"], [100, 400])
        self.assertNotIn("value", added)
        self.assertEqual(literature_db.value_text(added), "dispersion measure span = [100, 400] pc cm^-3 [measured]")
        # Bounds written as strings keep their printed digits.
        values[-1]["range"] = [" 57175.743510388", "5.7176e4"]
        printed             = literature_db.validate_digest(digest)["facets"][0]["findings"][0]["values"][-1]
        self.assertEqual(printed["range"], ["57175.743510388", "5.7176e4"])
        self.assertIn("[57175.743510388, 5.7176e4]", literature_db.value_text(printed))
        for bad in ([400, 100], ["6e-3", "5e-3"], [1], [1, "about 2"], ["nan", 1], [True, 2], "100-400"):
            with self.subTest(bad=bad):
                values[-1]["range"] = bad
                with self.assertRaisesRegex(literature_db.LiteratureError, "range"):
                    literature_db.validate_digest(digest)
        values[-1] = {"name": "dispersion measure", "status": "measured"}
        with self.assertRaisesRegex(literature_db.LiteratureError, "range"):
            literature_db.validate_digest(digest)

    def test_attribution_and_optional_fields_are_kept_and_blank_ones_dropped(self):

        digest   = current_digest()
        findings = digest["facets"][0]["findings"]
        findings[0].update(kind="prediction", cited_from="Zhou et al. 2022")
        findings[0]["values"][0].update(cited_from="2022RAA....22l4001Z", symbol="", qualifier="", model="  ")
        findings[1]["cited_from"]            = " "
        digest["entities"][0]["description"] = ""
        digest["datasets"][0].update(locator={"section": "2.1", "table": "1"}, cited_from="Zhang et al. 2023")
        digest["methods"][0].update(locator={"section": ""}, cited_from="")
        digest["facets"][1]["findings"][1]["compared_with"] = ["Hilmarsson et al. 2021"]
        validated     = literature_db.validate_digest(digest)
        first, second = validated["facets"][0]["findings"][:2]
        self.assertEqual(first["kind"], "prediction")
        self.assertEqual(first["cited_from"], "Zhou et al. 2022")
        self.assertEqual(first["values"][0]["cited_from"], "2022RAA....22l4001Z")
        for field in ("symbol", "qualifier", "model"): self.assertNotIn(field, first["values"][0])
        self.assertNotIn("cited_from", second)
        self.assertNotIn("description", validated["entities"][0])
        self.assertEqual(validated["datasets"][0]["locator"], {"section": "2.1", "table": "1"})
        self.assertNotIn("locator", validated["methods"][0])
        self.assertNotIn("cited_from", validated["methods"][0])
        self.assertEqual(validated["facets"][1]["findings"][1]["compared_with"], ["Hilmarsson et al. 2021"])


class LibraryWorkflowTests(LibraryTestCase):

    def test_ingest_copies_fulltext_and_resolves_all_aliases(self):

        result = self.ingest()
        self.assertEqual(result["status"], "ingested")
        self.assertTrue(Path(result["object_paths"]["artifact"]).is_file())
        self.assertTrue(Path(result["object_paths"]["text"]).is_file())
        for identifier in ("2023ApJ...955..142Z", "10.3847/1538-4357/aced0b", "arXiv:2304.14665"):
            lookup = self.lookup(identifier=identifier)
            self.assertTrue(lookup["found"])
            self.assertEqual(lookup["reuse_status"], "reusable")

    def test_lookup_separates_unknown_papers_from_uncovered_topics(self):

        missing = self.lookup(topics=["one requested figure"])
        self.assertEqual(missing["reuse_status"], "not_found")

        self.ingest()
        uncovered = self.lookup(topics=["energy distribution"])
        self.assertEqual(uncovered["reuse_status"], "targeted_reading")

    def test_lookup_topics_match_values_quotes_and_named_objects(self):

        digest = sample_digest()
        digest["facets"][0]["findings"][0]["values"].append({"name": "spin-down timescale", "value": "5e-3", "unit": "s", "status": "predicted", "model": "pair cascade"})
        self.ingest(digest=digest)
        for topic in ("spin-down", "pair cascade", "1076 bursts in total", "FRB 20220912A", "RM"):
            with self.subTest(topic=topic):
                result = self.lookup(topics=[topic])
                self.assertEqual(result["reuse_status"], "reusable")
                self.assertEqual(result["matched_topics"], [topic])
        # A topic matches from the start of a word, so ate inside rate is not covered
        self.assertEqual(self.lookup(topics=["ate"])["reuse_status"], "targeted_reading")
        # A topic in capitals matches that acronym only, so a digest that writes RMS noise where this one writes RM misses RM
        self.ingest(digest=json.loads(json.dumps(digest).replace("RM", "RMS noise")), replace_digest=True)
        self.assertEqual(self.lookup(topics=["RM"])["missing_topics"], ["RM"])

    def test_visual_ingest_keeps_raw_artifact_content_identity(self):

        manifest = sample_manifest(self.source)
        artifact = Path(manifest["selected"]["artifact_path"])
        artifact.write_bytes(b"%PDF-1.7\nscanned pages")
        artifact_hash      = literature_db.fulltext.sha256_file(artifact)
        manifest["status"] = "needs_visual_reading"
        manifest["selected"].update(
            {
                "candidate"      : {"source": "ads", "version": "scan", "format": "pdf"},
                "actual_format"  : "pdf",
                "sha256"         : artifact_hash,
                "content_sha256" : artifact_hash,
                "status"         : "needs_visual_reading",
                "statistics"     : {"words": 2, "pages": 12},
            }
        )
        digest = sample_digest()
        digest["reading"].update({"status": "visual", "sections": [{"heading": "Pages 1-12 scientific content"}], "visual_page_ranges": ["1-12"], "notes": "All twelve rendered pages were inspected."})

        addition            = sample_digest()
        addition["reading"] = {"status": "targeted", "sections": [{"heading": "Pages 3-4 polarization", "gist": "Polarization results."}], "visual_page_ranges": ["3-4"]}
        addition["facets"][0]["findings"][0]["statement"] = "A result read on a later visit to pages 3 and 4."
        with self.assertRaisesRegex(literature_db.LiteratureError, "visual"):
            self.ingest(manifest=manifest, digest=addition)

        result = self.ingest(manifest=manifest, digest=digest)
        added  = self.ingest(manifest=manifest, digest=addition)

        self.assertEqual((added["status"], added["reading_status"]), ("updated", "visual"))
        self.assertEqual(result["content_sha256"], artifact_hash)
        version = literature_db.preferred_version(self.connection, int(result["paper_id"]))
        self.assertIsNotNone(version)
        self.assertEqual(version["content_sha256"], artifact_hash)
        self.assertEqual(version["reading_status"], "visual")
        audit = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=True)
        self.assertEqual(audit["errors"], [])

    def test_partial_reading_is_stored_and_extended_by_merge(self):

        partial                      = sample_digest()
        partial["reading"]["status"] = "targeted"
        without_overview             = json.loads(json.dumps(partial))
        without_overview.pop("overview")
        with self.assertRaisesRegex(literature_db.LiteratureError, "overview.tldr"):
            self.ingest(digest=without_overview)
        self.assertEqual(list((self.library / "objects").rglob("*")), [])

        first = self.ingest(digest=partial)
        self.assertEqual((first["status"], first["reading_status"]), ("ingested", "targeted"))
        added             = json.loads(json.dumps(without_overview))
        added["facets"][0]["findings"][0]["statement"] = "A result from a later section."
        added["overview"] = {"tldr": "A refined one-line summary."}
        merged            = self.ingest(digest=added)
        self.assertEqual((merged["status"], merged["version_id"]), ("updated", first["version_id"]))
        lookup = self.lookup(topics=["event rate"])
        self.assertEqual((lookup["reuse_status"], lookup["reading_status"], lookup["unread_sections"]), ("reusable", "targeted", []))
        self.assertEqual(lookup["overview"]["tldr"], "A refined one-line summary.")
        self.assertEqual(lookup["overview"]["summary"], partial["overview"]["summary"])
        audit = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        self.assertEqual(audit["errors"], [])
        self.assertEqual(len(audit["information"]["partial_readings"]), 1)

    def test_existing_arxiv_record_can_receive_ads_metadata(self):

        initial = sample_manifest(self.source)
        initial.update({"input": "arXiv:2304.14665", "input_type": "arxiv", "normalized_identifier": "2304.14665", "bibcode": None, "author": [], "abstract": None, "year": None, "pub": None})
        result                   = self.ingest(manifest=initial)
        stored_before            = {path.relative_to(self.library) for path in (self.library / "objects").rglob("*")}
        enriched_manifest        = sample_manifest(self.source)
        enriched_manifest["doi"] = ["10.5555/new-metadata-record"]
        enriched                 = literature_db.enrich_paper_metadata(self.connection, enriched_manifest)
        stored_after             = {path.relative_to(self.library) for path in (self.library / "objects").rglob("*")}
        self.assertEqual(enriched["paper_id"], result["paper_id"])
        self.assertEqual(enriched["bibcode"], "2023ApJ...955..142Z")
        self.assertEqual(enriched["authors"], 2)
        self.assertTrue(enriched["abstract"])
        self.assertEqual(stored_after, stored_before)
        shown = literature_db.show_paper(self.connection, "2023ApJ...955..142Z")
        self.assertIn("10.3847/1538-4357/aced0b", shown["paper"]["metadata"]["doi"])
        self.assertIn("10.5555/new-metadata-record", shown["paper"]["metadata"]["doi"])
        preserved = literature_db.enrich_paper_metadata(self.connection, initial)
        self.assertEqual(preserved["bibcode"], "2023ApJ...955..142Z")
        self.assertEqual(preserved["authors"], 2)
        self.assertTrue(preserved["abstract"])
        shown = literature_db.show_paper(self.connection, "2023ApJ...955..142Z")
        self.assertIn("10.5555/new-metadata-record", shown["paper"]["metadata"]["doi"])

    def test_fresh_arxiv_record_without_ads_bibcode_is_informational(self):

        manifest = sample_manifest(self.source)
        manifest.update({"input": "arXiv:2608.31161", "input_type": "arxiv", "normalized_identifier": "2608.31161", "bibcode": None, "doi": [], "arxiv_ids": ["2608.31161"]})
        self.ingest(manifest=manifest)
        audit         = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        warning_kinds = {item["kind"] for item in audit["warnings"]}
        self.assertNotIn("incomplete_metadata", warning_kinds)
        self.assertEqual(audit["information"]["arxiv_records_awaiting_ads_bibcode"], ["arxiv:2608.31161"])

    def test_audit_requires_text_path_for_fulltext_versions(self):

        self.ingest()
        self.connection.execute("UPDATE versions SET text_path = NULL")
        self.connection.commit()
        audit     = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        integrity = next(item for item in audit["errors"] if item["kind"] == "object_integrity")
        self.assertIn("missing_text_path", {item["kind"] for item in integrity["items"]})

    def test_audit_reports_an_invalid_stored_digest(self):

        result                   = self.ingest()
        row                      = self.connection.execute("SELECT digest_json FROM digests WHERE id = ?", (result["digest_id"],)).fetchone()
        digest                   = json.loads(row["digest_json"])
        digest["schema_version"] = 1
        self.connection.execute("UPDATE digests SET digest_json = ? WHERE id = ?", (literature_db.json_text(digest), result["digest_id"]))
        self.connection.commit()

        audit = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        self.assertIn("invalid_digests", {item["kind"] for item in audit["errors"]})

    def test_search_covers_summary_metadata_and_fulltext(self):

        self.ingest()
        summary = literature_db.search_library(self.connection, self.fts5, "circular polarization", scope="summary", mode="terms", topics=[], year_from=None, year_to=None, limit=10)
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["results"][0]["matched_facets"][0]["key"], "circular-polarization")
        self.assertEqual(summary["results"][0]["matched_facets"][0]["findings"][0]["kind"], "measurement")

        metadata = literature_db.search_library(self.connection, self.fts5, "FAST 20220912A", scope="metadata", mode="terms", topics=[], year_from=2023, year_to=2023, limit=10)
        self.assertEqual(metadata["count"], 1)

        article = literature_db.search_library(self.connection, self.fts5, "micropulse avalanche", scope="fulltext", mode="terms", topics=[], year_from=None, year_to=None, limit=10)
        self.assertEqual(article["count"], 1)

        chinese = literature_db.search_library(self.connection, self.fts5, "圆偏振 属性", scope="summary", mode="terms", topics=[], year_from=None, year_to=None, limit=10)
        self.assertEqual(chinese["count"], 1)
        self.assertEqual(chinese["search_engine"], "literal")

        cross_facet = literature_db.search_library(self.connection, self.fts5, "event reversal", scope="summary", mode="terms", topics=[], year_from=None, year_to=None, limit=10)
        self.assertEqual(cross_facet["count"], 1)
        matched_keys = {facet["key"] for facet in cross_facet["results"][0]["matched_facets"]}
        self.assertEqual(matched_keys, {"activity-event-rate", "circular-polarization"})

    def test_topic_filter_is_independent_of_free_text_query(self):

        self.ingest()
        result = literature_db.search_library(self.connection, self.fts5, "FAST", scope="all", mode="terms", topics=["Stokes V"], year_from=None, year_to=None, limit=10)
        self.assertEqual(result["count"], 1)

        absent = literature_db.search_library(self.connection, self.fts5, "FAST", scope="all", mode="terms", topics=["gravitational lensing"], year_from=None, year_to=None, limit=10)
        self.assertEqual(absent["count"], 0)

    def test_list_uses_the_preferred_article_version(self):

        preprint_manifest = sample_manifest(self.source, body=b"preprint shell")
        preprint_manifest["selected"]["candidate"]["version"] = "preprint"
        self.ingest(manifest=preprint_manifest)

        published_root = self.root / "published"
        published_root.mkdir()
        published_manifest = sample_manifest(published_root, body=b"published shell", text_body="The published article contains revised full text.")
        self.ingest(manifest=published_manifest)

        listed = literature_db.list_library(self.connection, topics=[], year_from=None, year_to=None, limit=10)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["results"][0]["version_kind"], "published")

    def test_parameters_flatten_values_with_locators_and_citekeys(self):

        digest = sample_digest()
        digest["facets"][1]["findings"][1]["values"][0].update(symbol="RM", status="fitted", dataset="FAST 2022 campaign")
        self.ingest(digest=digest)

        everything = literature_db.evidence_table(self.connection, "values")
        self.assertEqual(everything["count"], 3)
        self.assertEqual(everything["papers_scanned"], 1)

        rm = literature_db.evidence_table(self.connection, "values", query="RM")
        self.assertEqual(rm["count"], 1)
        row = rm["results"][0]
        self.assertEqual(row["value"], -0.08)
        self.assertEqual(row["unit"], "rad m^-2")
        self.assertEqual(row["locator"], {"section": "3.3", "figure": "1"})
        self.assertEqual(row["citekey"], "2023ApJ...955..142Z")
        self.assertEqual(row["reading_status"], "full")
        self.assertEqual(row["facet"], "circular-polarization")

        measured = literature_db.evidence_table(self.connection, "values", statuses=["fitted"])
        self.assertEqual(measured["count"], 1)
        self.assertEqual(literature_db.evidence_table(self.connection, "values", entity="FRB 20220912A")["count"], 3)
        self.assertEqual(literature_db.evidence_table(self.connection, "values", entity="Crab")["count"], 0)
        limited = literature_db.evidence_table(self.connection, "values", limit=2)
        self.assertEqual(limited["count"], 2)
        self.assertTrue(limited["truncated"])

        rate = literature_db.evidence_table(self.connection, "values", query="rate")
        self.assertEqual([(row["name"], row["match"]) for row in rate["results"]], [("maximum rate", "value"), ("burst count", "context")])
        self.assertEqual(literature_db.evidence_table(self.connection, "values", query="ate")["count"], 0)
        self.assertEqual(literature_db.evidence_table(self.connection, "values", query="事件率")["count"], 2)

        csv_text      = literature_db.evidence_csv(rm)
        header, first = csv_text.splitlines()[:2]
        self.assertIn("citekey", header)
        self.assertIn("section 3.3; figure 1", first)

    def test_findings_are_citable_rows_with_attribution(self):

        digest                              = sample_digest()
        rate_finding                        = digest["facets"][0]["findings"][0]
        rate_finding["cited_from"]          = "Zhou et al. 2022"
        rate_finding["values"][1]["status"] = "fitted"
        digest["facets"][1]["findings"][1]["values"][0]["cited_from"] = "2021ApJ...908L..10H"
        digest["facets"][1]["findings"].append(
            {
                "statement"  : "The sign reversals favor a magnetospheric origin.",
                "kind"       : "interpretation",
                "confidence" : "medium",
                "locator"    : {"section": "4.2"},
                "values"     : [],
                "keywords"   : ["radiation mechanism"],
            }
        )
        self.ingest(digest=digest)

        everything = literature_db.evidence_table(self.connection, "findings")
        self.assertEqual(everything["count"], 5)
        self.assertEqual(everything["unit"], "findings")

        inference = literature_db.evidence_table(self.connection, "findings", kinds=["interpretation"])
        self.assertEqual(inference["count"], 1)
        row = inference["results"][0]
        self.assertEqual(row["locator"], {"section": "4.2"})
        self.assertEqual(row["citekey"], "2023ApJ...955..142Z")
        self.assertEqual(row["values"], [])
        self.assertIsNone(row["cited_from"])

        origin = literature_db.evidence_table(self.connection, "findings", query="magnetospheric")
        self.assertEqual([row["match"] for row in origin["results"]], ["finding"])
        fitted = literature_db.evidence_table(self.connection, "findings", statuses=["fitted"])
        self.assertEqual(fitted["count"], 1)
        self.assertEqual(fitted["results"][0]["cited_from"], "Zhou et al. 2022")

        values      = literature_db.evidence_table(self.connection, "values")
        attribution = {row["name"]: row["cited_from"] for row in values["results"]}
        self.assertEqual(attribution, {"burst count": "Zhou et al. 2022", "maximum rate": "Zhou et al. 2022", "mean RM": "2021ApJ...908L..10H"})
        self.assertEqual(literature_db.evidence_table(self.connection, "values", kinds=["interpretation"])["count"], 0)

        csv_text      = literature_db.evidence_csv(fitted)
        header, first = csv_text.splitlines()[:2]
        self.assertTrue(header.startswith("bibcode,citekey,year,title,facet,finding_id,kind"))
        self.assertIn("maximum rate = 390 hr^-1 [fitted]", first)
        self.assertIn("Zhou et al. 2022", first)

    def test_evidence_rows_name_the_arxiv_version_they_were_read_from(self):

        versions = {}  # label -> id of the stored version
        for label, count in (("v1", 1000), ("v2", 2000)):
            root = self.root / label
            root.mkdir()
            manifest                                                 = sample_manifest(root, body=label.encode(), text_body=f"The {label} text of the article.")
            manifest["selected"]["candidate"]["version"]             = "preprint"
            manifest["selected"]["final_url"]                        = f"https://arxiv.org/html/2304.14665{label}"
            digest                                                   = sample_digest()
            digest["facets"][0]["findings"][0]["values"][0]["value"] = count
            if label == "v1":
                # A copy imported as arXiv:2304.14665v1 without the address it came from
                manifest.update(input="arXiv:2304.14665v1", input_type="arxiv", normalized_identifier="2304.14665v1")
                manifest["selected"].update(candidate={"source": "user", "version": "preprint", "format": "html", "url": ""}, final_url=None)
            versions[label] = self.ingest(manifest, digest)["version_id"]

        # Rows of each version: the one --paper pins, and by default the latest; lookup selects the pinned one too
        first  = literature_db.evidence_table(self.connection, "values", identifiers=["arXiv:2304.14665v1"])
        latest = literature_db.evidence_table(self.connection, "values")
        lookup = self.lookup("arXiv:2304.14665v1")
        self.assertEqual((lookup["reuse_status"], lookup["version"]["id"]), ("reusable", versions["v1"]))
        for table, expected in ((first, (1000, ["2304.14665v1"])), (latest, (2000, ["2304.14665v2"]))):
            self.assertEqual([(row["value"], row["arxiv_versions"]) for row in table["results"] if row["name"] == "burst count"], [expected])
        self.assertEqual(literature_db.evidence_output(first)["papers"]["2023ApJ...955..142Z"]["arxiv_versions"], ["2304.14665v1"])
        with self.assertRaisesRegex(literature_db.LiteratureError, "two stored versions"):
            literature_db.evidence_table(self.connection, "values", identifiers=["arXiv:2304.14665v1", "arXiv:2304.14665v2"])

    def test_parameters_list_unknown_papers_as_missing(self):

        self.ingest()
        table = literature_db.evidence_table(self.connection, "values", identifiers=["2023ApJ...955..142Z", "2099ApJ...1..1X"])
        self.assertEqual(table["missing"], ["2099ApJ...1..1X"])
        self.assertEqual(table["count"], 3)

    def test_merge_adds_a_facet_in_place(self):

        manifest  = sample_manifest(self.source)
        original  = self.ingest(manifest=manifest)
        new_facet = {
            "key"      : "waiting-time",
            "label"    : "等待时间分布",
            "aliases"  : ["waiting time"],
            "summary"  : "The distribution is bimodal.",
            "keywords" : ["lognormal"],
            "findings" : [
                {
                    "statement"  : "The two waiting-time peaks are near 18 s and 51 ms.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.1", "figure": "2"},
                    "values"     : [{"name": "long peak", "value": 18, "unit": "s"}, {"name": "short peak", "value": 51, "unit": "ms"}],
                    "keywords"   : ["bimodal"],
                }
            ],
            "methods": ["two-lognormal fit"],
        }
        incoming = sample_digest(facets=[new_facet])
        incoming["reading"].update({"status": "targeted", "unread_sections": ["Previously covered dimensions"]})
        result = self.ingest(manifest=manifest, digest=incoming, merge=True)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["digest_id"], original["digest_id"])
        self.assertEqual(len(result["facets"]), 3)
        shown = literature_db.show_paper(self.connection, "2023ApJ...955..142Z")
        self.assertEqual(len(shown["versions"][0]["digest"]["digest"]["facets"]), 3)

    def test_replace_digest_updates_the_single_digest_in_place(self):

        manifest          = sample_manifest(self.source)
        original          = self.ingest(manifest=manifest)
        replacement_facet = {
            "key"      : "waiting-time-distribution",
            "label"    : "Waiting-time distribution",
            "aliases"  : ["waiting time"],
            "summary"  : "The complete analysis identifies two waiting-time regimes.",
            "keywords" : ["bimodal waiting time"],
            "findings" : [
                {
                    "statement"  : "The two fitted peaks occur near 18 s and 51 ms.",
                    "kind"       : "measurement",
                    "confidence" : "high",
                    "locator"    : {"section": "3.2", "figure": "2"},
                    "values"     : [{"name": "long-timescale peak", "value": 18, "unit": "s"}, {"name": "short-timescale peak", "value": 51, "unit": "ms"}],
                    "keywords"   : ["waiting-time peaks"],
                },
                {
                    "statement"  : "Intervals longer than one second are near Poissonian.",
                    "kind"       : "interpretation",
                    "confidence" : "medium",
                    "locator"    : {"section": "3.2"},
                    "values"     : [],
                    "keywords"   : ["Poisson process"],
                },
            ],
            "methods": ["two-lognormal fit"],
        }
        supporting  = sample_digest()["facets"][1]
        replacement = sample_digest(facets=[replacement_facet, supporting])

        result = self.ingest(manifest=manifest, digest=replacement, replace_digest=True)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["digest_id"], original["digest_id"])
        self.assertEqual(result["facets"], ["waiting-time-distribution", "circular-polarization"])
        shown  = literature_db.show_paper(self.connection, "2023ApJ...955..142Z")
        stored = shown["versions"][0]["digest"]
        self.assertIsNotNone(stored)
        self.assertEqual([facet["key"] for facet in stored["digest"]["facets"]], ["waiting-time-distribution", "circular-polarization"])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM digests").fetchone()[0], 1)

    def test_digest_conflict_is_rejected_before_a_new_wrapper_is_copied(self):

        self.ingest(manifest=sample_manifest(self.source, body=b"<html>first</html>"))
        refreshed_root = self.root / "refreshed-wrapper"
        refreshed_root.mkdir()
        refreshed     = sample_manifest(refreshed_root, body=b"<html>second</html>")
        reduced       = sample_digest(facets=[sample_digest()["facets"][0]])
        artifact_hash = refreshed["selected"]["sha256"]
        object_dir    = self.library / "objects" / artifact_hash[:2] / artifact_hash

        with self.assertRaisesRegex(literature_db.LiteratureError, "already has a different digest"):
            self.ingest(manifest=refreshed, digest=reduced, merge=False)

        self.assertFalse(object_dir.exists())

    def test_new_article_content_creates_a_new_version(self):

        first_manifest = sample_manifest(self.source, body=b"<html>version one</html>")
        self.ingest(manifest=first_manifest)
        second_root = self.root / "second"
        second_root.mkdir()
        second_manifest = sample_manifest(second_root, body=b"<html>version two</html>", text_body="The scientific article now contains a revised result.")
        second          = self.ingest(manifest=second_manifest)
        self.assertTrue(second["version_created"])
        stats = literature_db.library_stats(self.connection, self.fts5, self.library)
        self.assertEqual(stats["counts"]["versions"], 2)
        changed = self.lookup(artifact_hash="0" * 64)
        self.assertEqual(changed["reuse_status"], "version_changed")

    def test_changed_html_wrapper_with_same_text_reuses_the_version(self):

        first_manifest = sample_manifest(self.source, body=b"<html>shell one</html>")
        first          = self.ingest(manifest=first_manifest)
        second_root    = self.root / "wrapper-refresh"
        second_root.mkdir()
        second_manifest = sample_manifest(second_root, body=b"<html data-request-id='new'>shell two</html>")
        second          = self.ingest(manifest=second_manifest)
        self.assertFalse(second["version_created"])
        self.assertEqual(second["version_id"], first["version_id"])
        self.assertEqual(second["content_sha256"], first["content_sha256"])
        self.assertNotEqual(second["artifact_sha256"], first["artifact_sha256"])
        stats = literature_db.library_stats(self.connection, self.fts5, self.library)
        self.assertEqual(stats["counts"]["versions"], 1)
        self.assertEqual(stats["counts"]["artifacts"], 2)
        reused = self.lookup(artifact_hash=second["content_sha256"])
        self.assertEqual(reused["reuse_status"], "reusable")
        shown = literature_db.show_paper(self.connection, "2023ApJ...955..142Z")
        self.assertEqual(len(shown["versions"][0]["artifacts"]), 2)

    def test_lookup_rejects_missing_or_modified_fulltext_objects(self):

        result = self.ingest()
        Path(result["object_paths"]["text"]).write_text("tampered", encoding="utf-8")
        assessment = self.lookup(include_digest=True)
        self.assertEqual(assessment["reuse_status"], "needs_reading")
        self.assertIn("reason", assessment)
        self.assertNotIn("digest", assessment)
        # Ingesting the intact source again replaces the damaged stored text
        self.ingest()
        self.assertEqual(self.lookup()["reuse_status"], "reusable")

    def test_stored_manifest_supports_merge_after_download_cache_disappears(self):

        result   = self.ingest()
        manifest = json.loads(Path(result["object_paths"]["manifest"]).read_text(encoding="utf-8"))
        for path in self.source.iterdir(): path.unlink()
        addition                      = sample_digest()
        addition["reading"]["status"] = "targeted"
        addition["keywords"].append("cached-only verification")
        self.ingest(manifest, addition, merge=True)
        self.assertIn("cached-only verification", self.lookup(include_digest=True)["digest"]["keywords"])

    def test_restore_rejects_existing_destination(self):

        with self.assertRaises(literature_db.LiteratureError):
            literature_db.restore_library(self.root, self.library)

    def test_unsupported_database_schema_is_refused_unchanged(self):

        self.connection.execute("PRAGMA user_version=2")
        self.connection.commit()
        with self.assertRaises(literature_db.LiteratureError):
            literature_db.connect_library(self.library)
        with self.assertRaises(literature_db.LiteratureError):
            literature_db.connect_library_readonly(self.library)
        self.assertEqual(self.connection.execute("PRAGMA user_version").fetchone()[0], 2)
        self.connection.execute("PRAGMA user_version=9")
        self.connection.commit()
        with self.assertRaises(literature_db.LiteratureError):
            literature_db.connect_library(self.library)
        self.assertEqual(self.connection.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_unhealthy_audit_returns_nonzero(self):

        result = self.ingest()
        Path(result["object_paths"]["artifact"]).unlink()
        out = io.StringIO()
        self.assertEqual(literature_db.run(["--library-dir", str(self.library), "audit"], stdout=out), 1)
        self.assertEqual(json.loads(out.getvalue())["status"], "unhealthy")


class ArticleTextTests(unittest.TestCase):

    def test_quotes_match_across_extraction_differences(self):

        text     = "The bursts show Faraday rotation measures bordering 9.3 × 104 rad m−2.\nThe ﬁtted spectral in-\ndex is steep.\nThe mean offset is −1.23 mJy in all bands.\nIn 2019 12 bursts were detected at 120 MHz, with a duty cycle of 0.25 and a fluence of 12.5 Jy ms.\nThe brightest burst came on day 12. 5 more followed.\n"
        skeleton = literature_db.text_skeleton(text)
        for quote in ("Faraday rotation measures bordering 9.3 x 10^4 rad m^-2", "the fitted spectral index is steep", "the mean offset is -1.23 mJy", "-1.23 mJy in all bands", "12 bursts were detected at 120 MHz", "the brightest burst came on day 12"):
            with self.subTest(quote=quote):
                hit = literature_db.locate_quote(*skeleton, quote)
                self.assertIsNotNone(hit)
                self.assertTrue(hit[2])
        partial = literature_db.locate_quote(*skeleton, "Faraday rotation measures bordering an entirely different number")
        self.assertEqual(partial[2], False)
        self.assertIsNone(literature_db.locate_quote(*skeleton, "rad m"))
        # A number with another sign or decimal place is another number, and a quote that begins or ends inside a number of the
        # text does not match it
        for quote in ("the mean offset is 1.23 mJy", "the mean offset is -12.3 mJy", "+1.23 mJy in all bands", "25 and a fluence of", "bursts were detected at 12", "and a fluence of 12"):
            with self.subTest(quote=quote):
                self.assertIsNone(literature_db.locate_quote(*skeleton, quote))
        self.assertIsNone(literature_db.locate_quote(*skeleton, "a sentence the paper never wrote"))

        # Signs, exponent signs, and decimal points of numbers are compared; the dash form, the markup of an exponent, the point
        # of an abbreviation, and the hyphen of a word are not
        pairs = (
            ("1e-3", "1e+3", False),
            (".25", "25", False),
            ("-1.23 mJy", "+1.23 mJy", False),
            ("10^{-2}", "10^{2}", False),
            ("m^-2", "m−2", True),
            ("10^{-2}", "10−2", True),
            ("Fig.2", "Fig. 2", True),
            ("X-ray", "Xray", True),
            ("10–20", "10-20", True),
        )
        for first, second, same in pairs:
            with self.subTest(first=first, second=second):
                self.assertEqual(literature_db.text_skeleton(first)[0] == literature_db.text_skeleton(second)[0], same)

        # A quote can start or end at a complete limit or scientific value. Reversals and truncated exponents lose the exact match.
        for left, right in (("<2", ">2"), ("≤2", "≥2"), ("2.5e-3", "2.5"), ("2.5 × 10⁻³", "2.5 × 10³"), ("2.5 × 10⁻³", "2.5"), (r"2.5 \times 10^{-3}", "2.5"), ("1e+3", "1e-3"), (".25", "25"), ("-1.23", "+1.23"), ("120", "12")):
            for fmt in ("{} mJy is the offset", "The measured offset is {}"):
                for number, other in ((left, right), (right, left)):
                    article = literature_db.text_skeleton(fmt.format(number))
                    with self.subTest(number=number, other=other, fmt=fmt):
                        self.assertTrue(literature_db.locate_quote(*article, fmt.format(number))[2])
                        self.assertIsNone(literature_db.locate_quote(*article, fmt.format(other)))


    def test_section_labels_resolve_numbers_prefixes_and_titles(self):

        sections = literature_db.article_sections(ARTICLE_TEXT)
        self.assertEqual(sections[0]["heading"], "Front matter")
        cases = {
            "3.1"                    : "3.1 Burst detections",
            "Section 3.3"            : "3.3 Polarization",
            "§4"                     : "4 Discussion",
            "discussion"             : "4 Discussion",
            "Sect. 1 (Introduction)" : "1 Introduction",
            "3.3 Polarization"       : "3.3 Polarization",
        }
        for label, heading in cases.items():
            with self.subTest(label=label):
                self.assertEqual(literature_db.match_section(sections, label)["heading"], heading)
        self.assertEqual(literature_db.match_section(sections, "3")["heading"], "3.1 Burst detections")
        self.assertIsNone(literature_db.match_section(sections, "7"))
        self.assertIsNone(literature_db.match_section(sections, ""))
        self.assertIsNone(literature_db.match_section(sections, "Table 1"))

    def test_paragraphs_rejoin_inline_math_split_by_extraction(self):

        text   = "4.2 Case studies\n\nThe data allow\n\n$N=5$\n\n–20 and dispersion\n\n$\\sigma_\\psi \\sim 22^\\circ$\n\n. Relaxing this gives fewer microshots.\n\nA second paragraph starts here.\n"
        blocks = [text[a:b] for a, b in literature_db.paragraph_blocks(text, 0, len(text))]
        self.assertEqual(blocks[0], "4.2 Case studies")
        self.assertTrue(blocks[1].startswith("The data allow"))
        self.assertTrue(blocks[1].endswith("Relaxing this gives fewer microshots."))
        self.assertEqual(blocks[2], "A second paragraph starts here.")
        start          = text.index("fewer")
        left, right, _ = literature_db.paragraph_passage(text, [], start, start + 5, 0, 0)
        self.assertIn("$N=5$", text[left:right])

    def test_digest_headings_locate_sections_the_outline_missed(self):

        # PDF text keeps a paragraph on one line, joining a heading to its prose.
        searches                      = "V. SEARCHES We present the analysis of the coincident data, " + "and the false alarm rate bound follows from the background. " * 4
        text                          = f"I. INTRODUCTION\nIntro text.\n{searches}\nVI. SOURCE DISCUSSION\nEnd.\n"
        digest                        = minimal_digest()
        digest["reading"]["sections"] = [{"heading": "I. Introduction"}, {"heading": "V. Searches"}, {"heading": "VI. Source Discussion"}]
        digest["facets"][0]["findings"][0].update(quote="the false alarm rate bound follows from the background", locator={"section": "V. Searches"})
        without = literature_db.article_sections(text)
        self.assertIsNone(literature_db.match_section(without, "Searches"))
        sections = literature_db.article_sections(text, None, digest)
        self.assertEqual(literature_db.match_section(sections, "Searches")["heading"], "V. Searches")
        anchors = literature_db.quote_anchors(literature_db.validate_digest(digest), text, sections)
        self.assertEqual(anchors["located"], 1)

    def test_full_reading_must_summarize_every_article_section(self):

        body                          = " ".join(["The fitted model describes the observed burst energies well."] * 30)
        outlook                       = " ".join(["Further monitoring will test the fitted model."] * 8)
        text                          = f"A Study of Bursts\n\nAbstract\nA short abstract.\n\n1 Introduction\n{body}\n\n2 Observations\n{body}\n\n3 Results\nA short section.\n\n4 Outlook\n{outlook}\n\nReferences\n{body}\n"
        digest                        = minimal_digest()
        digest["reading"]["sections"] = [{"heading": "1 Introduction", "gist": "背景。"}, {"heading": "3 Results", "gist": "结果。"}]
        with self.assertRaisesRegex(literature_db.LiteratureError, "2 Observations"):
            page_coverage(digest, text)

        digest["reading"]["sections"].append({"heading": "2 Observations", "gist": "FAST 的 L 波段观测配置与爆发搜索流程。"})
        coverage = page_coverage(digest, text)
        self.assertEqual(coverage, {"summarized": 3, "thin": ["1 Introduction"]})
        self.assertTrue(any("1 Introduction" in warning["message"] for warning in literature_db.digest_warnings(digest, None, coverage)))
        digest["reading"]["sections"][0]["gist"] = "综述重复暴的活动性与偏振如何约束辐射模型。"
        self.assertEqual(page_coverage(digest, text), {"summarized": 3, "thin": []})

        # An HTML outline starts with the title, whose section holds the author list.
        authors                       = " ".join(["A. Author"] * 100)
        digest["reading"]["sections"] = digest["reading"]["sections"][:1]
        plain_page                    = f"A Study of Bursts\n{authors}\n\n1 Introduction\n{body}\n"
        abstract_page                 = f"A Study of Bursts\n{authors}\n\nAbstract\nShort.\n\n1 Introduction\n{body}\n"
        titled                        = ["A Study of Bursts", "1 Introduction"]
        with self.assertRaisesRegex(literature_db.LiteratureError, "A Study of Bursts"):
            page_coverage(digest, plain_page, titled)
        self.assertEqual(page_coverage(digest, plain_page, titled, title="A study of bursts")["summarized"], 1)
        self.assertEqual(page_coverage(digest, abstract_page, ["A Study of Bursts", "Abstract", "1 Introduction"])["summarized"], 1)

        targeted = minimal_digest()
        targeted.pop("overview")
        targeted["reading"] = {"status": "targeted", "sections": [{"heading": "2 Observations", "gist": "FAST 的 L 波段观测配置与爆发搜索流程。"}], "unread_sections": ["Other sections"]}
        # A body section without a summary is unread also when it is too short for a full reading to summarize, as 4 Outlook
        # is; the few words of 3 Results are left out
        self.assertEqual(page_coverage(targeted, text), {"summarized": 1, "thin": [], "unread": ["1 Introduction", "4 Outlook"]})


class PassageTests(LibraryTestCase):

    def setUp(self):

        super().setUp()
        self.manifest = sample_manifest(self.source, text_body=ARTICLE_TEXT)
        self.result   = self.ingest(self.manifest, current_digest())

    # Stored passages of the sample paper; kwargs select them as article_passages takes them
    def passage(self, **kwargs):

        return literature_db.article_passages(self.connection, "2023ApJ...955..142Z", **kwargs)

    def test_ingest_reports_located_quotes(self):

        self.assertEqual(self.result["anchors"], {"quoted": 5, "located": 5, "partial": [], "unlocated": []})
        self.assertEqual(self.result["section_summaries"], {"summarized": 4, "thin": []})
        self.assertEqual(self.result["warnings"], [])

    def test_finding_returns_its_paragraph(self):

        result  = self.passage(findings=["activity-event-rate.2"])
        passage = result["passages"][0]
        self.assertEqual(passage["match"], "quote")
        self.assertEqual(passage["section"], "3.1 Burst detections")
        self.assertEqual(passage["text"], "The burst rate varied strongly be-\ntween sessions, as Table 1 lists.")
        self.assertEqual(passage["finding_id"], "activity-event-rate.2")
        self.assertFalse(passage["truncated"])
        self.assertEqual(result["paper"]["citekey"], "2023ApJ...955..142Z")
        wider = self.passage(findings=["activity-event-rate.2"], context=1)
        self.assertIn("1076 bursts in total", wider["passages"][0]["text"])

    def test_finding_without_quote_falls_back_to_its_locator(self):

        digest = json.loads(self.connection.execute("SELECT digest_json FROM digests WHERE id = ?", (self.result["digest_id"],)).fetchone()["digest_json"])
        digest["facets"][0]["findings"][1].pop("quote")
        digest["facets"][0]["findings"][1]["locator"] = {"section": "3.1; Table 1"}
        digest["facets"][1]["findings"][0].pop("quote")
        digest["facets"][1]["findings"][0]["locator"] = {"section": "3.3"}
        self.connection.execute("UPDATE digests SET digest_json = ? WHERE id = ?", (literature_db.json_text(digest), self.result["digest_id"]))
        result         = self.passage(findings=["activity-event-rate.2", "circular-polarization.1", "missing.9"])
        table, section = result["passages"]
        self.assertEqual(table["match"], "table")
        self.assertIn("as Table 1 lists", table["text"])
        self.assertEqual(section["match"], "section")
        self.assertTrue(section["text"].startswith("3.3 Polarization"))
        self.assertEqual(result["unresolved"][0]["finding"], "missing.9")

    def test_sections_terms_and_outline_stay_bounded(self):

        result        = self.passage(sections=["3.3", "Appendix Z"], terms=["rotation", "measure"])
        section, term = result["passages"]
        self.assertTrue(section["text"].startswith("3.3 Polarization"))
        self.assertNotIn("4 Discussion", section["text"])
        self.assertEqual(term["section"], "3.3 Polarization")
        self.assertEqual(term["match"], "terms")
        self.assertEqual(result["term_matches"], 1)
        self.assertEqual(result["unresolved"][0]["section"], "Appendix Z")
        clipped = self.passage(sections=["3.3"], max_chars=40)["passages"][0]
        self.assertTrue(clipped["truncated"])
        self.assertLessEqual(len(clipped["text"]), 40)
        self.assertEqual(clipped["section_lines"][0], 17)
        outline  = self.passage()["outline"]
        headings = [entry["heading"] for entry in outline]
        self.assertEqual(headings[:3], ["Front matter", "Abstract", "1 Introduction"])
        gists = {entry["heading"]: entry.get("gist") for entry in outline}
        self.assertEqual(gists["3.1 Burst detections"], "Burst detections and the event rate across sessions.")

    def test_changed_text_is_refused(self):

        Path(self.result["object_paths"]["text"]).write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(literature_db.LiteratureError, "missing or has changed"):
            self.passage(sections=["3.1"])

    def test_cli_is_read_only(self):

        self.connection.close()
        self.connection, _fts5 = literature_db.connect_library_readonly(self.library)
        output                 = io.StringIO()
        code                   = literature_db.run(["--library-dir", str(self.library), "passage", "2023ApJ...955..142Z", "--finding", "circular-polarization.2"], stdout=output)
        self.assertEqual(code, 0)
        passage = json.loads(output.getvalue())["passages"][0]
        self.assertIn("rotation measure stays close to zero", passage["text"])

    def test_ingest_stores_a_digest_with_warnings_only_when_accepted(self):

        digest                                      = current_digest()
        digest["facets"][0]["findings"][0]["quote"] = "Across seventeen sessions we detected 1076 bursts in total, and the peak rate reached 3900 bursts per hour"
        digest["facets"][1]["findings"][1]["quote"] = "a sentence the paper never wrote"
        digest_path                                 = self.root / "digest.json"
        digest_path.write_text(json.dumps(in_chinese(digest)), encoding="utf-8")
        manifest_path = self.root / "manifest.json"
        manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        library = self.root / "second-library"
        command = ["--library-dir", str(library), "ingest", "--manifest", str(manifest_path), "--digest", str(digest_path)]
        stderr  = io.StringIO()
        code    = literature_db.run(command, stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, 2)
        self.assertIn("circular-polarization.2", stderr.getvalue())
        self.assertEqual(list((library / "objects").rglob("*")), [])

        output = io.StringIO()
        code   = literature_db.run([*command, "--accept-warnings"], stdout=output)
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "ingested")
        self.assertEqual(len(report["accepted_warnings"]), 1)
        self.assertIn("circular-polarization.2", report["accepted_warnings"][0])
        # A quote that matches the text only in part is stored and listed
        self.assertEqual(report["partial_quotes"], ["activity-event-rate.1"])
        for command in ("findings", "parameters"):
            output = io.StringIO()
            self.assertEqual(literature_db.run(["--library-dir", str(library), command], stdout=output), 0)
            matches = {row["finding_id"]: row["quote_match"] for row in json.loads(output.getvalue())["results"]}
            self.assertEqual(matches["activity-event-rate.1"], "partial")
            self.assertEqual(matches["circular-polarization.2"], "unlocated")


class SearchIndexTests(LibraryTestCase):

    def setUp(self):

        super().setUp()
        if not self.fts5: self.skipTest("SQLite lacks FTS5")
        self.ingest()

    # Number of index rows that match the FTS5 query term
    def matches(self, term):

        return self.connection.execute("SELECT COUNT(*) FROM search_fts WHERE search_fts MATCH ?", (term,)).fetchone()[0]

    def test_audit_reports_index_rows_missing_from_the_index(self):

        audit = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        self.assertEqual(audit["errors"], [])
        row          = self.connection.execute("SELECT * FROM search_documents").fetchone()
        columns      = ", ".join(literature_db.SEARCH_COLUMNS)
        placeholders = ", ".join("?" for _ in literature_db.SEARCH_COLUMNS)
        # The FTS5 'delete' command removes the document from the index while search_documents keeps it.
        self.connection.execute(f"INSERT INTO search_fts(search_fts, rowid, {columns}) VALUES ('delete', ?, {placeholders})", (row["id"], *(row[column] for column in literature_db.SEARCH_COLUMNS)))
        self.connection.commit()
        audit = literature_db.audit_library(self.connection, self.fts5, self.library, verify_hashes=False)
        self.assertIn("fts_document_mismatch", [item["kind"] for item in audit["errors"]])
        literature_db.rebuild_index(self.connection, self.fts5)
        self.assertEqual(self.matches("micropulse"), 1)


class CliTests(unittest.TestCase):

    def test_template_does_not_create_a_database(self):

        with tempfile.TemporaryDirectory() as temporary:
            output = io.StringIO()
            code   = literature_db.run(["--library-dir", temporary, "template"], stdout=output)
            self.assertEqual(code, 0)
            template = json.loads(output.getvalue())
            self.assertEqual(template["schema_version"], literature_db.DIGEST_SCHEMA_VERSION)
            self.assertFalse((Path(temporary) / "literature.sqlite3").exists())
            # The template leaves the reading to the agent, so it does not pass validation as it is.
            with self.assertRaises(literature_db.LiteratureError):
                literature_db.validate_digest(template)

    def test_ingest_requires_chinese_digests(self):

        with tempfile.TemporaryDirectory() as temporary:
            root   = Path(temporary)
            source = root / "source"
            source.mkdir()
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps(sample_manifest(source)), encoding="utf-8")
            library                = root / "library"
            mislabeled             = in_chinese(sample_digest())
            mislabeled["language"] = "en"
            cases                  = (
                ("english",    sample_digest(), "finding activity-event-rate.1"),
                ("mislabeled", mislabeled,      "digest.language"),
            )
            for name, digest, message in cases:
                digest_path = root / f"{name}.json"
                digest_path.write_text(json.dumps(digest), encoding="utf-8")
                stderr = io.StringIO()
                code   = literature_db.run(["--library-dir", str(library), "ingest", "--manifest", str(manifest_path), "--digest", str(digest_path)], stdout=io.StringIO(), stderr=stderr)
                self.assertEqual(code, 2)
                self.assertIn(message, stderr.getvalue())

            chinese_path = root / "chinese.json"
            chinese_path.write_text(json.dumps(in_chinese(sample_digest())), encoding="utf-8")
            output = io.StringIO()
            code   = literature_db.run(["--library-dir", str(library), "ingest", "--manifest", str(manifest_path), "--digest", str(chinese_path), "--accept-warnings"], stdout=output)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "ingested")

    def test_compact_returns_freed_pages_and_keeps_the_library_intact(self):

        with tempfile.TemporaryDirectory() as temporary:
            library           = Path(temporary) / "library"
            connection, _fts5 = literature_db.connect_library(library)
            with connection:
                connection.execute("CREATE TABLE filler(body TEXT)")
                connection.executemany("INSERT INTO filler VALUES (?)", [("x" * 4000,)] * 500)
            with connection:
                connection.execute("DROP TABLE filler")
            connection.close()
            output = io.StringIO()
            code   = literature_db.run(["--library-dir", str(library), "compact"], stdout=output)
            self.assertEqual(code, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["status"], "compacted")
            self.assertEqual(report["integrity"], ["ok"])
            self.assertGreater(report["bytes_freed"], 1_000_000)
            self.assertEqual(report["bytes_after"], (library / "literature.sqlite3").stat().st_size)

    def test_audit_uses_a_read_only_database_connection(self):

        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary) / "library"
            stderr  = io.StringIO()
            code    = literature_db.run(["--library-dir", str(library), "audit"], stderr=stderr)
            self.assertEqual(code, 2)
            self.assertFalse((library / "literature.sqlite3").exists())

            connection, _fts5 = literature_db.connect_library(library)
            connection.close()
            database = library / "literature.sqlite3"
            before   = hashlib.sha256(database.read_bytes()).hexdigest()
            output   = io.StringIO()
            code     = literature_db.run(["--library-dir", str(library), "audit"], stdout=output)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "healthy")
            after = hashlib.sha256(database.read_bytes()).hexdigest()
            self.assertEqual(after, before)

    def test_lookup_on_missing_library_is_read_only_and_returns_not_found(self):

        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary) / "missing-library"
            output  = io.StringIO()

            code = literature_db.run(["--library-dir", str(library), "lookup", "2023ApJ...955..142Z"], stdout=output)

            self.assertEqual(code, 0)
            result = json.loads(output.getvalue())["results"][0]
            self.assertEqual(result["reuse_status"], "not_found")
            self.assertFalse(library.exists())

    def test_parameters_cli_is_read_only_and_exports_csv(self):

        with tempfile.TemporaryDirectory() as temporary:
            root    = Path(temporary)
            library = root / "library"
            source  = root / "source"
            source.mkdir()
            connection, _fts5 = literature_db.connect_library(library)
            try:
                literature_db.ingest_record(connection, library, sample_manifest(source), literature_db.validate_digest(sample_digest()), merge=False, accept_warnings=True)
            finally:
                connection.close()
            database = library / "literature.sqlite3"
            before   = hashlib.sha256(database.read_bytes()).hexdigest()
            target   = root / "parameters.csv"
            output   = io.StringIO()
            code     = literature_db.run(["--library-dir", str(library), "parameters", "--format", "csv", "--output", str(target)], stdout=output)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["count"], 3)
            text = target.read_text(encoding="utf-8-sig")
            self.assertTrue(text.startswith("bibcode,citekey"))
            output = io.StringIO()
            code   = literature_db.run(["--library-dir", str(library), "findings", "rotation measure", "--kind", "measurement"], stdout=output)
            self.assertEqual(code, 0)
            findings = json.loads(output.getvalue())
            self.assertEqual(findings["count"], 1)
            self.assertEqual(findings["results"][0]["match"], "finding")
            # Paper-level fields are listed once per paper, keyed by citekey.
            citekey = findings["results"][0]["citekey"]
            self.assertEqual(findings["papers"][citekey]["bibcode"], "2023ApJ...955..142Z")
            self.assertNotIn("title", findings["results"][0])
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)

            code = literature_db.run(["--library-dir", str(library), "parameters", "--output", str(library / "inside.json")], stderr=io.StringIO())
            self.assertEqual(code, 2)
            self.assertFalse((library / "inside.json").exists())


if __name__ == "__main__": unittest.main()

# fmt: on
