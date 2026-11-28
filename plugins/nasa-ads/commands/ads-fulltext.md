---
description: "Read lawful full text for SciX bibcodes, DOIs, or arXiv IDs, or a PDF you supply, and store a digest of what was read"
argument-hint: "<bibcode, DOI, or arXiv ID...> [local PDF or HTML file] [question about the paper]"
allowed-tools:
  - Bash
  - Read
  - Write
---

# SciX Full Text

Papers and question: $ARGUMENTS

Read `${CLAUDE_PLUGIN_ROOT}/skills/nasa-ads/SKILL.md`; bundled scripts and references live under `${CLAUDE_PLUGIN_ROOT}/skills/nasa-ads/`.

1. Parse the papers, versions, local files, and scientific question from `$ARGUMENTS`.
2. Take each paper through Using a Paper's Content, loading the references its route names. A request to read a paper means the whole body.
3. Return the result named in Completion and Handoff.
