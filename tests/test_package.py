# fmt: off

# Release checks that AGENTS.md requires before a commit:
#   1. The release version is the same in the marketplace, both plugin manifests, the scripts, and both READMEs.
#   2. Every routed skill resource is packaged.
#   3. Relative links and anchors in the READMEs, SKILL.md, and the references resolve.
# Run: python -m unittest discover -s tests -p test_package.py (from the repository root)

import re, json, unittest
from pathlib import Path

REPO_ROOT  = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "nasa-ads"
SKILL_DIR  = PLUGIN_DIR / "skills" / "nasa-ads"


# GitHub's anchor for a Markdown heading: tags and backticks dropped, lowercased, punctuation removed, spaces turned into single hyphens
def github_anchor(heading):

    heading = re.sub(r"<[^>]+>", "", heading).strip().lower()
    heading = heading.replace("`", "")
    heading = re.sub(r"[^\w\- ]", "", heading, flags=re.UNICODE)
    heading = re.sub(r"\s+", "-", heading)

    return re.sub(r"-+", "-", heading).strip("-")


class ReleaseSyncTests(unittest.TestCase):

    # Check that every relative link in markdown_file points to an existing file and, for a Markdown target, to an existing heading anchor
    def assert_markdown_links(self, markdown_file):

        text = markdown_file.read_text(encoding="utf-8")
        for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
            target = target.strip().strip("<>")
            if target.startswith(("http://", "https://", "mailto:")): continue
            path_part, _, fragment = target.partition("#")
            destination            = markdown_file.parent / path_part if path_part else markdown_file
            with self.subTest(file=markdown_file, target=target):
                self.assertTrue(destination.exists(), f"Missing target: {destination}")
                if fragment and destination.suffix.lower() == ".md":
                    lines   = destination.read_text(encoding="utf-8").splitlines()
                    anchors = {github_anchor(match.group(1)) for line in lines if (match := re.match(r"^#{1,6}\s+(.+?)\s*$", line))}
                    self.assertIn(fragment, anchors)

    def test_release_versions_are_identical(self):

        marketplace     = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        claude_manifest = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        codex_manifest  = json.loads((PLUGIN_DIR / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        versions        = {marketplace["metadata"]["version"], claude_manifest["version"], codex_manifest["version"]}
        self.assertEqual(len(versions), 1)
        version = versions.pop()
        for script_name in ("ads_api.py", "fulltext.py", "literature_db.py"):
            script = (SKILL_DIR / "scripts" / script_name).read_text(encoding="utf-8")
            match  = re.search(r'^VERSION *= "([^"]+)"$', script, re.MULTILINE)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(1), version)
        for readme_name in ("README.md", "README.zh-CN.md"):
            readme = (REPO_ROOT / readme_name).read_text(encoding="utf-8")
            self.assertIn(f"version-{version}-", readme)
            self.assertIn(f"`{version}`", readme)

    def test_all_routed_skill_resources_are_packaged(self):

        required = (
            PLUGIN_DIR / "commands" / "ads-fulltext.md",
            PLUGIN_DIR / "commands" / "ads-memory.md",
            SKILL_DIR / "SKILL.md",
            SKILL_DIR / "agents" / "openai.yaml",
            SKILL_DIR / "scripts" / "ads_api.py",
            SKILL_DIR / "scripts" / "fulltext.py",
            SKILL_DIR / "scripts" / "literature_db.py",
            SKILL_DIR / "scripts" / "library_catalog.py",
            SKILL_DIR / "scripts" / "library_web.py",
            SKILL_DIR / "scripts" / "adslib.py",
            SKILL_DIR / "assets" / "index.html",
            SKILL_DIR / "assets" / "style.css",
            SKILL_DIR / "assets" / "app.js",
            SKILL_DIR / "references" / "05-research-writing.md",
            SKILL_DIR / "references" / "01-ads-cli.md",
            SKILL_DIR / "references" / "03-fulltext.md",
            SKILL_DIR / "references" / "02-stored-evidence.md",
            SKILL_DIR / "references" / "06-literature-memory.md",
            SKILL_DIR / "references" / "07-library-maintenance.md",
            SKILL_DIR / "references" / "04-digest-schema.md",
            SKILL_DIR / "references" / "08-libraries.md",
            SKILL_DIR / "references" / "09-http-fallback.md",
        )
        for path in required:
            with self.subTest(path=path):
                self.assertTrue(path.is_file())

    def test_readme_relative_links_and_internal_anchors(self):

        for name in ("README.md", "README.zh-CN.md"): self.assert_markdown_links(REPO_ROOT / name)

    def test_skill_and_reference_relative_links_exist(self):

        markdown_files = [SKILL_DIR / "SKILL.md", *sorted((SKILL_DIR / "references").glob("*.md"))]
        for markdown_file in markdown_files: self.assert_markdown_links(markdown_file)


if __name__ == "__main__": unittest.main()

# fmt: on
