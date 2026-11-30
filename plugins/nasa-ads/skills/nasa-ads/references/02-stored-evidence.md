# Stored Evidence

Contents: [Look up a paper](#look-up-a-paper) · [Read a stored record](#read-a-stored-record) · [Read stored passages](#read-stored-passages) · [Search the library](#search-the-library) · [Findings and parameters](#findings-and-parameters)

Load this reference to reuse what the library already holds: a paper read earlier, a stored result or value, or the papers on a topic. Every command here is read-only and works offline. Commands run `python3 "<skill-dir>/scripts/literature_db.py" [--library-dir <dir>] <subcommand>`; the examples show only the subcommand.

## Look Up a Paper

```bash
lookup "<identifier>" --topic "<scientific dimension the task needs>"
lookup "<identifier-1>" "<identifier-2>"
```

An identifier is a bibcode, DOI, arXiv ID, or the `citekey` of a findings row; an arXiv suffix such as `v2` selects that exact version. `--topic` is covered when its words occur in a facet's text, findings, quotes, or value names, models, and conditions, among the paper's entities, keywords, datasets, and methods, or in the heading and summary of one section. Each word matches from the start of a word, ignoring case, and a word in capitals, such as `RM`, only in capitals and not before another capital letter, so not in `RMS`.

Digest prose follows the user's working language, while quotes, value names, symbols, and most keywords keep the article's English wording. Query with the article's English term first, for `--topic`, `search`, `findings`, and `parameters` alike, and try the prose language or a synonym such as the symbol (`RM` for `rotation measure`) before concluding that the library lacks something.

| Field | Contents |
|---|---|
| `reuse_status` | `reusable`, `targeted_reading`, `needs_reading`, `not_found`, or `version_changed`; the actions are in [Using a Paper's Content](../SKILL.md#using-a-papers-content) |
| `reading_status` | `full`, `visual`, or `targeted` for a paper with a digest |
| `unread_sections` | For a `targeted` digest, the article sections of at least 30 words that no reading has covered; `passage --outline` lists every section |
| `matched_topics`, `missing_topics` | Which requested topics the digest covers |
| `overview` | The digest's `tldr`, `summary`, `questions`, and `study_types` |
| `facet_labels` | Each facet's `key`, `label`, and number of findings |
| `version` | `version_kind`, `source`, `format`, and the stored `text_path`, `artifact_path`, and `manifest_path` |
| `collections`, `tags`, `roles`, `notes` | The paper's organization |
| `brief` | For a paper without a digest, its stored abstract and source metadata |
| `reason` | Present when a stored file is missing or changed; the record then needs repair before reuse |

`--include-digest` adds the complete digest, `show "<identifier>"` lists every stored version of the paper, and `--sha256` selects a version by a known artifact, text, or content hash.

## Read a Stored Record

Go only as deep as the task needs, and stop at the first layer that answers it:

1. The `overview` from `lookup` says what the paper did and found.
2. `passage "<identifier>" --outline` gives the summary of every section that was read.
3. `findings --paper "<identifier>"` gives the citable results with their values, locators, and quotes; add a query to keep the matching ones.
4. `passage` returns the article's own wording for one finding, one section, or the paragraphs containing a term.

A result the record lacks is closed by reading the sections that hold it with `passage --section` and [extending the stored digest](04-digest-schema.md#extend-a-stored-digest).

## Read Stored Passages

```bash
passage "<identifier>" --outline
passage "<identifier>" --finding "<finding_id>"
passage "<identifier>" --section "3.2" --section "Discussion"
passage "<identifier>" --grep "<term>" --grep "<second term>"
```

| Request | Returns |
|---|---|
| `--outline` (also the default) | Section headings with starting `line`, length in `lines`, `words`, and the digest's summary of each section in `gist` |
| `--finding` | The paragraph its quote anchors; without a quote, the paragraph naming its table, figure, or equation, or the start of its locator section; the finding's statement and locator come with it |
| `--section` | One section, matched by number, heading, or heading words, such as `2.3`, `Sec. 4`, or `Discussion` |
| `--grep` | Paragraphs containing every term, with their section headings; `term_matches` counts all matches |

Each passage reports its `section`, `match` type, `lines` in the stored text, and `truncated` when it reached `--max-chars` (default 3000; `0` returns complete passages). A truncated section adds `section_lines` for reading the rest by line range from `version.text_path`. `--context <n>` adds neighboring paragraphs and `--limit` caps grep paragraphs (default 5). Requests that resolve nowhere are listed in `unresolved`; a scan without extracted text returns the finding locators and the artifact path.

## Search the Library

```bash
search "<concept or method>"
search "<concept>" --scope summary
search "<exact article phrase>" --scope fulltext --mode phrase
list --collection "<topic path>" --role discussion
```

`search` returns one row per paper with its `reading_status`, a `snippet`, and, for papers with a digest, the `matched_facets` with their matching findings, values, and locators. Papers known only from a search appear with `reading_status` `abstract` or `metadata`.

| Option | Use |
|---|---|
| `--scope` | `metadata` (title, authors, abstract, identifiers), `summary` (digests), `fulltext` (stored article text), or `all` (default) |
| `--mode` | `terms` requires every term (default), `phrase` matches the phrase, `fts` uses SQLite FTS5 syntax and covers papers with a digest |
| `--topic` | Keep papers whose digest covers that scientific dimension |
| `--year-from`, `--year-to`, `--collection`, `--role`, `--tag` | Narrow by year or organization; a collection includes its descendants |
| `--limit` | Rows returned (default 20 for `search`, 50 for `list`) |

A query needs at least one term. Give whole words: in a paper with a digest, a Latin term matches a whole word, ignoring case. In `matched_facets`, in papers known only from a search, and in a query that holds CJK text, a Latin term matches from the start of a word, ignoring case, and a term in capitals, such as `RM`, only in capitals and not before another capital letter, so not in `RMS`. CJK text matches as substrings. `list` takes the same filters without a query and returns each paper's facets.

## Findings and Parameters

`findings` returns one row per stored finding, including inferences, predictions, and constraints without numbers. `parameters` returns one row per stored value.

```bash
findings "<concept, object, or mechanism>" --kind interpretation
findings --paper "<identifier>"
parameters "<quantity, symbol, or model>"
parameters "<quantity>" --entity "<object name>" --status fitted --status measured
parameters "<quantity>" --collection "<topic path>" --format csv --output "<table.csv>"
```

Both commands accept `--paper`, `--entity`, `--kind`, `--status`, `--collection`, `--role`, `--tag`, `--year-from`, `--year-to`, `--limit` (default 200), `--format json|csv`, and `--output`. Narrow a broad query with these filters; `truncated` reports a result set beyond `--limit`.

In JSON output, `papers` lists each paper once under its `citekey` with `bibcode`, `title`, `year`, `version_kind`, `reading_status`, and the `arxiv_versions` of a version read under an explicit arXiv version, and each row in `results` names its paper by `citekey`. `--paper` takes one version of a paper per query. The `citekey` is the key of the paper's BibTeX entry in [`citations`](06-literature-memory.md#citation-export) output: its bibcode, or `arxiv:<id>` or `doi:<doi>` for a paper without one.

| Row | Fields |
|---|---|
| Both | `citekey`, `finding_id` (`<facet key>.<position>`), `statement`, `kind`, `confidence`, `locator`, `quote_match`, `cited_from` |
| Finding | `quote`, `compared_with`, `values`, `keywords` |
| Value | `name`, `symbol`, `value`, `range`, `uncertainty`, `unit`, `qualifier`, `status`, `model`, `dataset`, `method`, `condition`; a value without its own `cited_from` takes the finding's |

Each row reports the finding's `quote_match` at ingest. Its values are `exact` (whole quote located), `partial` (half located), `unlocated` (quote supplied but absent from the extracted text), `missing` (no quote), and `unchecked` (text matching unavailable). The field describes the quote. Verify the reported value and its scientific interpretation in context.

Latin query terms match at word starts, ignoring case, and a term in capitals, such as `RM`, only in capitals and not before another capital letter, so not in `RMS`; other scripts match as substrings. Rows whose own text matches every term (`"match":"finding"` or `"value"`) precede rows matched only through the enclosing finding or facet (`"context"`). `--entity` keeps papers whose digest names that object, alias, or dataset identifier; include the object in the query to select its specific findings. For `findings`, `--status` keeps findings that report a value with that status. `missing` and `without_digest` list requested papers that the library lacks or holds unread.

CSV output is UTF-8 with a byte-order mark for spreadsheet tools and repeats the paper fields on every row; `--output` must lie outside the library directory. `cited_from` names the work a restated result comes from; [citing specific results](05-research-writing.md#cite-specific-results) covers how these rows enter manuscript writing.
