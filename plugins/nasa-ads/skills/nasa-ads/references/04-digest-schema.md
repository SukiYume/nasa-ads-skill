# Article Digest and Ingest

Contents: [What a digest retains](#what-a-digest-retains) · [Fields](#fields) · [Findings](#findings) · [Values](#values) · [Reading coverage](#reading-coverage) · [Ingest](#ingest) · [Extend a stored digest](#extend-a-stored-digest) · [Replace a stored digest](#replace-a-stored-digest)

Load this reference to write the digest of an article that was just read, to add a later reading to a stored digest, or to replace one. Under the no-write opt-out in [Working Rules](../SKILL.md#working-rules), keep the same evidence traceability in the answer and skip ingest.

## What a Digest Retains

A digest is the reusable record of what was read of one exact article version. Later readings of the same version add to it. Its layers let later work stop at the depth a task needs:

| Layer | Fields | Answers |
|---|---|---|
| 1 | `overview.tldr` | Whether the paper matters for a question, in one sentence |
| 2 | `overview.summary`, `questions`, `study_types` | What the paper did and found, in one paragraph |
| 3 | `reading.sections`, each with its summary in `gist` | What each section that was read says; also the map for later passage reads |
| 4 | `facets` → `findings` → `values` | What a manuscript can cite, each with a locator and a verbatim quote |
| Context | `entities`, `datasets`, `methods`, `global_limitations`, `assessment`, `data_products` | The objects, data, procedures, and caveats that bound the results |

The stored article keeps the full wording and all remaining detail, and [`passage`](02-stored-evidence.md#read-stored-passages) returns the paragraph behind a finding, one section, or the paragraphs matching a term.

Three kinds of content stay apart: the article's own content, traced to where the article states it; content the article takes from other work, marked with `cited_from`, with `compared_with` for the works a result is set against; and the reader's own evaluation, kept in `assessment`.

Write digest prose in the user's working language (default `zh-CN`), keeping quotes verbatim and keeping object names, symbols, units, and technical terms as the article prints them.

## Fields

`literature_db.py template` prints the skeleton with the current `schema_version`; write the digest to a temporary JSON file outside the library. `schema_version`, `language`, `facets`, and `reading` are required, and so are `statement`, `kind`, `confidence`, and `locator` in each finding. The first digest of an article version also needs `overview.tldr` and `overview.summary`; for a partial reading, write them from the abstract and the sections read. The other lists may be empty, and unknown keys are rejected.

| Field | Contents |
|---|---|
| `overview.tldr` | One sentence: what the paper did and its main result |
| `overview.summary` | One paragraph: question, data and method, main results, significance, and scope |
| `overview.questions` | The research questions the paper addresses |
| `overview.study_types` | One or more of `observational`, `theoretical`, `simulation`, `laboratory`, `instrumentation`, `methods`, `catalog`, `review` |
| `keywords` | Retrieval terms; also saved as tags |
| `entities` | The objects, instruments, surveys, catalogs, software, simulations, and models the paper relies on: `name`, `type` (`source`, `instrument`, `survey`, `catalog`, `software`, `simulation`, `model`, or `other`), `aliases` |
| `datasets` | The data the paper analyzes: `name`, `type` (`observation`, `survey`, `archival`, `catalog`, `simulation`, or `laboratory`), `description`, `identifiers`, `locator`, `cited_from` |
| `methods` | The procedures its results depend on: `name`, `description`, `assumptions`, `locator`, `cited_from` |
| `facets` | Groups of findings on one scientific question: `key` (a lowercase slug), `label`, `summary`, `findings`, and optional `aliases`, `keywords`, `methods` |
| `global_limitations` | Limitations the authors state for the whole paper |
| `assessment` | The reader's evaluation, in self-contained sentences |
| `data_products` | Released tables, catalogs, data, and code: `name`, `type` (`data`, `code`, `catalog`, `table`, `software`, or `other`), `url`, `availability`, and `locator` (a short location string such as `"Table 1"`) |
| `reading` | The coverage of this reading, described under [Reading coverage](#reading-coverage) |

For `datasets`, `methods`, and `findings`, a `locator` is an object naming at least one of `section`, `page`, `figure`, `table`, `equation`, `appendix`, and `paragraph`, using the article's own labels. Values and facets may name datasets and methods directly without duplicating them in top-level `datasets` or `methods`.

## Findings

A finding is one result that a manuscript sentence would cite. Derive facets and findings from the article's own structure of evidence. Merge statements that would always be cited together, and keep a measurement apart from the authors' interpretation of it.

| Field | Contents |
|---|---|
| `statement` | A concise paraphrase of the result and what it rests on |
| `kind` | One of the kinds below |
| `confidence` | The authors' own certainty: `high`, `medium`, or `low` |
| `locator` | Where the article states it |
| `quote` | A short run of consecutive words copied verbatim from the prepared text where the result is stated |
| `values` | The headline quantities of the result, when it has any |
| `cited_from` | The work a restated or adopted result comes from, as text; empty for the paper's own results |
| `compared_with` | A list of the works a comparison sets the result against |
| `keywords` | An optional list of retrieval terms |

| Kind | Records |
|---|---|
| `measurement` | A quantity or property measured from data |
| `constraint` | A bound, allowed region, or exclusion inferred from data |
| `nondetection` | A search without detection, with its limits |
| `interpretation` | An inference the authors draw about cause or meaning |
| `prediction` | A consequence of a model or simulation |
| `comparison` | The result set against other works or models |
| `method` | A methodological fact that conditions results |
| `limitation` | A caveat the authors state |

The quote anchors [`passage`](02-stored-evidence.md#read-stored-passages), which finds it in the stored text regardless of case, spacing, hyphenation, and punctuation. A scan read visually can leave quotes empty and rely on page locators. Each finding is referenced as `<facet key>.<position>`, and merges append findings so earlier references stay valid.

## Values

Values hold the headline numbers of a finding, copied as printed in the article's units. A number that only gives context can stay in the statement.

| Field | Use |
|---|---|
| `name`, `symbol` | The quantity and its symbol in the article's terminology; `name` is required |
| `value`, `range` | The reported number, or `[low, high]` for an interval; a string keeps a written form such as `"1.2e-3"` |
| `uncertainty`, `unit`, `qualifier` | As written; the qualifier holds a confidence level, an interval type, or `approximately` |
| `status` | Required: `measured`, `fitted`, `derived`, `fixed`, `assumed`, `predicted`, `upper-limit`, or `lower-limit` |
| `model`, `dataset`, `method`, `condition` | What the value depends on and where it applies |
| `cited_from` | The work an adopted value comes from |

A long table becomes one finding with counts and ranges, and the table is listed under `data_products`.

## Reading Coverage

`reading.status` states how much of the article this digest covers:

| Status | Coverage |
|---|---|
| `full` | Every body section and appendix was read and has an entry in `reading.sections` |
| `targeted` | The complete sections listed in `reading.sections` were read; `ingest` records the other body sections of at least 30 words in `unread_sections`. For a scan, a `targeted` digest only adds to its stored `visual` digest |
| `visual` | Every page of a scan was inspected and listed in `visual_page_ranges` |

`reading.sections` holds one entry for each body section, subsection, and appendix read, in article order:

- `heading`: the article heading as printed, with its number, so `passage --section` can find it. Use the headings of the fetch result's `sections`.
- `gist`: the summary of that section, written so it can stand in for the section when a later question touches it. State what the section says in its own terms, keep the names and numbers it turns on, and let the length follow the section, from one sentence to a short paragraph.

The title block, abstract, reference list, footnotes, and acknowledgment, funding, availability, ethics, and author statements need no entry. `reading.notes` records which version was read and how it was retrieved.

## Ingest

```bash
python3 "<skill-dir>/scripts/literature_db.py" ingest \
  --manifest "<manifest_path>" \
  --digest "<digest.json>" \
  --collection "<topic path>"
```

`--collection` (repeatable), `--role`, and `--note` are optional and classify the paper in the same transaction.

`ingest` validates the digest structure, checks the manifest and file hashes, computes `quote_match` for every finding against the prepared article text, and stores both in one shot. Structural errors (unknown keys, missing required fields, invalid vocabularies, bad ranges, or incomplete visual page coverage for scans) reject the digest and name what to fix.

An exact quote preserves comparison signs and complete numbers, including scientific notation at either end of the quote; the matcher tolerates extraction differences in spacing, word hyphenation, and ligatures. Non-structural findings are reported without blocking storage:

- `partial_quotes` and `unlocated_quotes` list findings whose quote matched only in part or did not occur in the extracted text; verify their numbers with `passage --finding` before citing.
- `unsummarized_sections` lists body sections of at least 150 words without a gist in a `full` digest; `unread_sections` lists body sections of at least 30 words without a gist in a `targeted` digest.
- `manifest_path` gives the durable stored manifest, and `classification_status` is `complete` when `--collection` was supplied or the paper already has a topic, and `pending` otherwise.

A scan is read whole: the first digest of a `needs_visual_reading` manifest is a `visual` one whose page ranges cover every page. An `abstract_only` manifest cannot be ingested.

## Extend a Stored Digest

When a later question needs a result the stored digest lacks:

1. Find the sections that hold it: the `unread_sections` from `lookup`, the summaries in `passage --outline`, or `passage --grep "<term>"`.
2. Read them completely with `passage "<identifier>" --section "<heading>" --max-chars 0`.
3. Write a `targeted` digest that holds only what this reading adds: the summaries of the sections just read, and the new facets and findings. It needs `schema_version`, `language`, `facets`, and `reading`.
4. Ingest it with the `manifest_path` that `lookup` returns:

```bash
python3 "<skill-dir>/scripts/literature_db.py" ingest --manifest "<manifest_path>" --digest "<targeted-digest.json>"
```

A scan has no stored text, so steps 1 and 2 use its pages: take `version.artifact_path` from `lookup`, inspect the pages that hold the result as in [`needs_visual_reading`](03-fulltext.md#needs_visual_reading), and list them in `reading.visual_page_ranges` of the `targeted` digest, with a `reading.sections` entry for what those pages cover. The stored digest stays `visual`.

A `targeted` digest merges into the stored one without an option: stored records stay, new findings and facets are appended, a finding with the same statement and locator is replaced, and a stored section gains its summary when it had none. While the stored digest is itself `targeted`, an `overview.tldr` or `overview.summary` in the new digest replaces the stored one, so refine the overview when the new sections change it; the overview of a `full` digest stays. The status stays `targeted` until a `full` digest is merged with `--merge`.

## Replace a Stored Digest

Replacing a digest discards the stored one, so it needs the user's approval. Run `backup`, rebuild the complete digest from the stored article, and replace it:

```bash
python3 "<skill-dir>/scripts/literature_db.py" ingest --manifest "<manifest_path>" --digest "<complete-replacement.json>" --replace-digest
```
