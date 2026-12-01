# Research and Manuscript Workflows

Load this reference for literature reviews and for manuscript introduction, methods, or discussion research. Apply these rules across the literature research workflow together with stored-evidence queries (`lookup`, `search`, `findings`, `parameters`, `passage`).

## Evidence Standard for Writing

A citation often targets one specific result: a measurement, a fitted value, a derived constraint, a model prediction, or one inference in the paper's argument, wherever it appears in the article. Digests record each of these as a finding with its locator, so a sentence that states what a paper measured, fitted, assumed, predicted, observed, or inferred cites that finding and article version. When a cited paper is still at the abstract level, read the sections that state the result before the claim enters the manuscript, or flag the claim as abstract-level with the access gap.

Numbers in a manuscript come from stored values or from the article itself, never from memory or an abstract paraphrase.

## Cite Specific Results

Find the target with `findings` for statements and inferences, or `parameters` for numbers (filtering by `--paper`, `--entity`, `--kind`, `--status`, `--collection`, `--role`, `--tag`, or year range as needed). For each cited result:

1. Match the sentence to the row's evidential status: a `measured` value as a measurement, a `fitted` value with its `model`, an `interpretation` as the authors' inference, a `prediction` with the model that produces it, and a limit as a limit.
2. Carry the value with its `uncertainty`, `unit`, `qualifier`, and `condition`, and keep the `dataset`, `method`, `model`, reference frame, and sign or definition convention that bound it in the sentence or its caveats. Verify tabulated values against the article's own table rather than a secondary summary.
3. A row with `cited_from` restates another work's result. Resolve the named work with `ads_api.py reference "<cited_from text>"` and cite it as the source; cite the restating paper for its own use or reanalysis of the result. In a table of values, name the original in a source column. Read the original when a manuscript claim rests on the value.
4. A finding's `quote` is the article's own wording. When `quote_match` is anything other than `exact`, or the sentence depends on more than the quote shows, run `passage "<citekey>" --finding "<finding_id>"` and check the number, sign, exponent, and the authors' wording of the inference in the returned paragraph. When `papers` gives `arxiv_versions` for the paper, pass `arXiv:<that version>` in place of the citekey, so the paragraph comes from the version the row was read from. Add `--context 1` or read the `--section` when the paragraph lacks the needed setup.
5. When the needed result is absent from the stored digest, read the covering sections and extend the stored digest before citing it.
6. Treat arXiv preprints as normal primary articles for analysis and synthesis; do not discount a paper because it is a preprint. `papers` gives the `version_kind` each row was read from: when the reading used a preprint while the bibliography cites a later published version, note that in the handoff and check any decisive number against the published version when lawful access exists. When a correction, retraction, or later reinterpretation affects a cited paper, identify the affected result explicitly and retain unaffected measurements only after verifying them in the full text.
7. An `assessment` point is the reader's evaluation of the paper. A manuscript states it as its own argument, supported by the findings it rests on.

## Plan the Search

State the scientific question, population or physical regime, time range, required evidence, and target manuscript section. Search existing summaries, findings, methods, entities, and parameters first; reuse verified versions and cached citations. Search SciX for missing coverage, newly published work, updated versions, and citation relationships.

The library stores every search with its query, filters, and counts, and `runs` lists them; state them with the screening rules in the answer. Track selections and exclusions so the synthesis scope and any unfinished reading stay traceable.

Writing roles go to the papers a section ends up using, directly via `ingest --role <role>` when already known or later via `annotate "<identifier>" --role <role>`. Leave `--collection` and `--role` off a search, where they would mark every hit.

## Review

Choose query families that cover the terminology, physical mechanisms, observations, methods, and competing explanations in scope. Include foundational, representative, contradictory, and method-defining work. Compare questions, samples, data, methods, findings, uncertainties, limitations, and exact versions; an evidence matrix built from `findings` and `parameters` rows keeps substantial comparisons consistent. Group the synthesis around scientific questions and explain agreement, disagreement, and coverage gaps with traceable evidence. A comprehensive or systematic review states its coverage and screening protocol.

## Introduction

Assign the `intro` role. Retrieve foundational results, the current observational or theoretical state, competing explanations, and the specific open question the manuscript addresses. Check the primary papers behind decisive historical or quantitative claims, connect each planned claim to its evidence, and state the scope over which it holds.

## Methods

Assign the `methods` role. Retrieve original algorithms, calibration and preprocessing procedures, estimator definitions, assumptions, validation studies, and known failure conditions. Inspect equations, units, parameter choices, selection functions, and implementation details in the stored article, and compare the intended use with the conditions validated in the cited work. Digest `methods` entries and `fixed` or `assumed` values make these conditions queryable.

## Discussion

Assign the `discussion` or `comparison` role. Before comparing reported values, compare samples, observational coverage, preprocessing, estimators, models, uncertainties, and selection effects; the `dataset`, `method`, `model`, and `condition` fields of each value support this. Separate measurements, author interpretations, model-dependent predictions, and the present manuscript's inference. Retrieve contrary evidence and state unresolved differences; `findings "<work>" --kind comparison` lists stored comparisons with a given work, which `compared_with` names.

## Claim-to-Evidence Handoff

For drafting, give the writer, or a manuscript-writing skill, one record per planned claim:

| Field | Source |
|---|---|
| Claim | The sentence or point the manuscript makes |
| Evidence | The `findings` row, and the `parameters` row for each number |
| Evidential status | Finding `kind` and value `status`, such as fitted value or author inference |
| Locator and version | Finding `locator` and `finding_id`, version kind, and reading status |
| Citation key | `citekey` of the paper, or of the original source for rows with `cited_from` |
| Scope and caveats | Sample, denominator, selection boundary, case-study vs. population role, reference frame, specific model variant supported (split grouped citations that support different mechanisms), and limitations that bound the claim |

Export the matching bibliography with `literature_db.py citations` (`citations --collection "<manuscript collection>" --output <file.bib>` or by identifiers); fetch official entries with `--fetch` before submission. Keep project-specific relevance in notes and the manuscript collection; reusable scientific evidence stays in each paper's digest. Include original-paper links, versions, evidence locators, scope, and coverage gaps in the delivery.
