# Full-Text Retrieval and Reading

Contents: [Fetch](#fetch) · [Import a local copy](#import-a-local-copy) · [Fetch results](#fetch-results) · [Reading procedure](#reading-procedure) · [Optional local helpers](#optional-local-helpers)

Load this reference to fetch and read an article that the library holds no digest of. [Using a Paper's Content](../SKILL.md#using-a-papers-content) decides when that is the case and how much to read; [04-digest-schema.md](04-digest-schema.md) covers the digest.

## Fetch

Fetch bibcodes, DOIs, arXiv IDs, or arXiv URLs, each as a separate shell-quoted argument:

```bash
python3 "<skill-dir>/scripts/fulltext.py" fetch \
  2019MNRAS.489..176M \
  arXiv:1602.03837
```

Bibcodes and DOIs need `ADS_API_TOKEN`. Direct arXiv identifiers use public arXiv services without a token. An arXiv ID without a suffix names the paper, so `auto` can prepare its published version; `--source arxiv` keeps the preprint, and a suffix such as `v2` fetches that exact version. The result's `version` and `source` say what was prepared; figure and section numbers can differ between versions.

| Option | Use |
|---|---|
| `--source auto\|publisher\|author\|arxiv\|ads` | Restrict the source; `auto` prefers the open published version, then the accepted manuscript, the preprint, and the ADS scan |
| `--format auto\|html\|pdf` | `auto` prefers structured HTML and falls back to PDF; ask for `pdf` to check equations, figures, tables, or pagination |
| `--refresh` | Check the sources again when a cached copy exists |
| `--use-unpaywall` | Also ask Unpaywall for open copies; needs `UNPAYWALL_EMAIL`, which is sent to that service |
| `--cache-dir`, `--timeout`, `--max-mib` | Cache location, request timeout in seconds, and size limit |
| `--library-dir`, `--no-store` | Library location, or no library writes |

A fetch reuses the copy in the download cache when it has one; every spelling of an identifier, such as `arXiv:1602.03837`, `1602.03837`, and its arXiv URL, shares that copy.

## Import a Local Copy

When retrieval returns `abstract_only` or a weaker version, the user can supply a PDF or HTML copy obtained through their own access. Import it with the paper's identifier and the version the file holds:

```bash
python3 "<skill-dir>/scripts/fulltext.py" import "<paper.pdf>" \
  --identifier 2019MNRAS.489..176M \
  --version published \
  --source-url "https://doi.org/10.1093/mnras/stz1521"
```

`--version` is `published`, `accepted`, `preprint`, or `scan`; confirm it from the file itself, such as journal typesetting or an arXiv stamp. `--source-url` optionally records an HTTPS address the file came from; an arXiv address there must name the same version as a versioned arXiv `--identifier`. The file passes the same checks as a download, and the result has the same fields as a fetch result with `source` `user`. Bibcodes and DOIs need `ADS_API_TOKEN` for metadata.

## Fetch Results

`fetch` and `import` print one result per input:

| Field | Contents |
|---|---|
| `status` | `fulltext`, `needs_visual_reading`, `abstract_only`, or `error` |
| `bibcode`, `title` | The paper |
| `version`, `source`, `format` | Which version was prepared, from where, as HTML or PDF |
| `text_path`, `words`, `lines` | The prepared article text and its size |
| `sections` | The article outline: each `heading` with its first `line`, length in `lines`, and `words`; text before the first heading appears as `Front matter` |
| `artifact_path`, `pages` | The downloaded HTML or PDF, and the page count of a PDF |
| `manifest_path` | The complete record of this fetch, which `ingest` takes |
| `warnings` | For example `selected_fulltext_is_preprint` or `user_supplied_artifact` |
| `literature` | The [capture](06-literature-memory.md#capture) of this fetch; `owed` names the `ingest` it still needs |

A nonzero exit status with `literature.status` `failed` means the article was prepared and the library write failed; the files stay in the cache.

### `fulltext`

Read the article from `text_path`; figure and table captions are part of the text. The HTML at `artifact_path` holds the tables and equations as published and settles what the text extraction left ambiguous.

To look at a figure itself, fetch the same version as a PDF, with `--format pdf` and the `--source` of the first result, and open it with the host's reader, or render the pages that hold the figure with `fulltext.py render "<artifact_path>" --pages <first>-<last>`. The digest of that version covers the PDF too, so it needs no ingest of its own.

Prepared HTML text marks superscripts as `^{...}` and subscripts as `_{...}`, so `2 × 10^{16} G` stays distinct from `1016`, and carries math as TeX: `$...$` inline and `$$...$$` on its own line for a displayed equation. Equations published only as images leave a gap in the text. PDF text keeps the characters of superscripts and subscripts on the line, so `10^{16}` can read as `1016`; check exponents and indices in the artifact.

Headings of a PDF are inferred from its text and can be noisy, duplicated, or missing; reconcile them against the artifact. When the prepared version is a preprint, claims specific to the publication use the published version where lawful access exists.

### `needs_visual_reading`

The PDF has no usable text layer, so a scan is read whole, page by page:

1. Take `pages` and `artifact_path` from the result.
2. Use the host's native PDF vision reader when available. Otherwise render page images in ranges of at most twenty pages:

```bash
python3 "<skill-dir>/scripts/fulltext.py" render "<artifact_path>" --pages 1-20
```

3. Inspect every content-bearing page in order, and recheck exact values, symbols, table cells, and short quotations at a higher resolution with `--dpi <72-300>` (default 150); page images are authoritative because OCR can drop characters and flatten tables.
4. Record the inspected ranges in `reading.visual_page_ranges` of a `visual` digest; `ingest` requires them to cover every page.

A host without visual capability reports `visual_reading_unavailable` and keeps the article outside claim-level evidence.

### `abstract_only`

Every full-text source failed. The result carries the `abstract` and the `attempts` with each source and error; report them. The abstract supports relevance triage and clearly labeled abstract-level statements. Claims about methods, limitations, appendices, tables, or what the paper lacks remain unsupported until a copy is [imported](#import-a-local-copy).

### `error`

The identifier, credentials, network, or input failed before an article was prepared. Correct the cause named in `error` and run the command again.

## Reading Procedure

These points refine the reading step of [Using a Paper's Content](../SKILL.md#using-a-papers-content):

- Confirm that the title and `version` of the result are the paper and version the task needs.
- Read the chosen sections in article order. Skip the reference list, acknowledgments, and author lists; look up a single reference entry when a finding needs `cited_from` or `compared_with`.
- After each section, write its [summary](04-digest-schema.md#reading-coverage) and its [findings](04-digest-schema.md#findings), with quotes copied from the text just read.
- Write the overview last.

`fulltext.py outline "<manifest_path>"` prints the `sections` of a prepared article again.

## Optional Local Helpers

PDF work uses these helpers when they are installed: `pdftotext` for text in reading order, `pdfinfo` for page counts, `pdftoppm` for `render`, and the Python package `pypdf` as a fallback for text and page counts. A missing helper produces a warning in the result and can route a PDF to visual reading; tell the user which helper to install. `NASA_ADS_PDFTOTEXT`, `NASA_ADS_PDFINFO`, and `NASA_ADS_PDFTOPPM` name an executable outside the PATH.
