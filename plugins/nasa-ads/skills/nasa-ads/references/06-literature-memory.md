# Personal Literature Library

Contents: [Storage](#storage) · [Capture](#capture) · [Closing check](#closing-check) · [Classification and manuscript roles](#classification-and-manuscript-roles) · [Citation export](#citation-export) · [Web library](#web-library)

Load this reference to store search results by hand, close a task, classify papers, export citations, or run the Web library. Reusing stored papers is in [02-stored-evidence.md](02-stored-evidence.md), digest authoring in [04-digest-schema.md](04-digest-schema.md), and backup, restore, and repair in [07-library-maintenance.md](07-library-maintenance.md).

Commands run `python3 "<skill-dir>/scripts/literature_db.py" [--library-dir <dir>] <subcommand>`; the examples show only the subcommand.

## Storage

The default root is `%LOCALAPPDATA%/nasa-ads/literature` on Windows and `${XDG_DATA_HOME:-~/.local/share}/nasa-ads/literature` on macOS/Linux. `NASA_ADS_LITERATURE_DIR` or `--library-dir <path>` selects another root. The root holds `literature.sqlite3` and an `objects/` tree with the stored articles; change both only through the CLI.

| A paper holds | Written by |
|---|---|
| Metadata and abstract | Every search, big query, fetch, and import, automatically |
| Article versions, each with its text and one digest | `ingest`, from a fetch or import and the digest the agent wrote |
| Collections, tags, writing roles, notes | `annotate` and `organize` |

## Capture

`ads_api.py search`, `ads_api.py bigquery`, `fulltext.py fetch`, and `fulltext.py import` store the records they return. Their output adds a `literature` object:

| Field | Contents |
|---|---|
| `status` | `captured`, or `failed` with an `error` |
| `run_id`, `captured` | The stored run and its number of papers |
| `already_read` | Identifiers among the returned records that already have a digest; reuse them through `lookup` |
| `owed` | What this run still needs: for a fetch or import, the `ingest` of the prepared article version; for a paper with a digest, a topic. Empty when nothing is owed |

Records known only from a search owe nothing. Pass `--no-store` for a search whose results are not worth keeping, such as counts, facets, or a trial query.

Store a saved SciX response, or the saved output or manifest of a fetch or import, by hand, for example after a storage failure:

```bash
capture --results "<response-or-fetch-output.json>" --query "<the query it answered>"
runs
```

A saved manifest is stored as it is, and each result of saved fetch or import output from the manifest its `manifest_path` names, with the same `owed` as the fetch reports; a result with `status` `error` is passed over, since the fetch stored nothing for it. All runs from one saved file commit together. A missing or replaced manifest requires a fresh fetch. A storage failure rolls back the batch, so retry the same file after resolving the reported cause. `--query` records the query the results answered; without it, a fetch or import result records the identifier it was fetched for. `capture` accepts `--collection` and `--role` to organize every record it stores. `runs` lists the stored searches and fetches with their queries, counts, and times.

## Closing Check

```bash
check --recent 12
check --run-id <id>
check
```

`--recent <hours>` covers every search and fetch stored within that window, `--run-id` one run, and plain `check` the whole library. The command exits 1 while its scope lists anything:

| List | Meaning | Finish with |
|---|---|---|
| `needs_reading` | A fetch or import prepared this article version, and no digest covers it | Read it and `ingest` with the listed `manifest_path`; fetch again when the cache no longer holds the file |
| `needs_classification` | The paper has a digest and no topic | `annotate "<identifier>" --collection "<topic path>"` |

A digest of the same version, or of a more authoritative version of the paper, settles a fetched version. A published version fetched after its preprint was read is listed, and each explicit arXiv version such as `v1` and `v2` is listed on its own.

## Classification and Manuscript Roles

```bash
collections
collections --create "FRB/Polarization" --description "<source-backed thematic overview>"
annotate "<identifier>" --collection "FRB/Polarization/Circular" --collection "My manuscript/Discussion" --tag "FAST" --role discussion --note "<comparison and its limitations>"
organize --annotations "<annotations.json>"
```

`collections` lists every path with its paper count; a parent counts the papers of its descendants once. Before creating a branch, compare its concept with the listed paths, including synonyms and translations, and reuse a matching branch in the library's established language. Paths have up to twelve levels and create their parents. A paper can belong to several branches.

Writing roles are `review`, `intro`, `methods`, `discussion`, and `comparison`. Additions keep existing memberships, tags, and notes. `ingest` saves a digest's keywords as tags. A collection description holds a concise thematic synthesis with identifiable paper references; detailed evidence stays in each paper's digest.

For bulk classification, write an `annotations` array whose items have `identifier`, a nonempty `collections` list, and optional `tags`, `roles`, and `note`. `organize` applies the whole batch in one transaction or rejects it.

## Citation Export

Citation-only tasks use this section without opening article content.

```bash
citations "<identifier>"
citations "<identifier>" --fetch
citations --collection "My manuscript" --output "<references.bib>"
citations --all --output "<personal-library.bib>"
```

`citations` takes any number of identifiers. `--fetch` caches the official SciX BibTeX entry of each selected paper, using `ADS_API_TOKEN`, and reuses entries already cached. A paper without a cached entry gets BibTeX generated from its stored metadata, marked with a provenance comment; check such an entry before submission. Direct arXiv records awaiting SciX indexing keep generated entries. Output files must lie outside the library directory.

For papers missing from the library, retrieve their metadata with `ads_api.py bigquery`, then export. A manuscript's reference list reaches bibcodes through [`ads_api.py reference`](01-ads-cli.md#references-objects-and-journals). Other citation formats use [`ads_api.py export`](01-ads-cli.md#citation-export).

## Web Library

Run the registered `adslib` command, or the bundled script when the command is unregistered:

```bash
adslib
python3 "<skill-dir>/scripts/adslib.py"
```

`open` (the default) starts or reuses a background service and opens the browser; `start`, `status`, `stop`, `restart`, and `serve` (foreground) manage it. Pass the same `--library-dir <path>` to later commands. `--port <number>` sets the preferred port for a new service; an occupied port is replaced by a free one, and `status` reports the port in use. `--no-open` suppresses the browser. `status` exits 3 when no managed instance runs. Verify `status` and the page, then report the URL, the library directory, the paper count, and that `adslib stop` ends the service. The service binds to localhost, needs no SciX token, and is read-only: classification and notes are edited through the CLI.

Register the command once during installation or on request, then verify it in a fresh shell:

```bash
python3 "<skill-dir>/scripts/adslib.py" install
adslib --version
```

Registration writes a user-level wrapper that points at this installed script and the working Python: `~/.local/bin/adslib.cmd` plus a Git Bash script on Windows, and `~/.local/bin/adslib` with a managed PATH block for bash, zsh, or sh on macOS, Linux, and WSL. `install --bin-dir <path> --no-path` uses a user-managed directory. Register again after moving the skill, changing Python, or updating a plugin, whose update lands in a new folder.
