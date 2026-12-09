"""Tests for scripts/check_repo.py: the real repo passes, and each kind of breakage is caught."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_repo as C  # noqa: E402


class RepoCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-repo-"))
        self.repo = self.tmp / "repo"
        shutil.copytree(ROOT, self.repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def edit_json(self, rel, fn):
        p = self.repo / rel
        d = json.loads(p.read_text())
        fn(d)
        p.write_text(json.dumps(d))

    def assertCaught(self, needle):
        probs = C.check(self.repo)
        self.assertTrue(any(needle in p for p in probs), f"expected a problem containing {needle!r}, got {probs}")


class TestCheck(RepoCopy):
    def test_real_repo_passes(self):
        self.assertEqual(C.check(ROOT), [])

    def test_copy_passes(self):
        self.assertEqual(C.check(self.repo), [])

    def test_plugin_name_mismatch(self):
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.update(name="beat"))
        self.assertCaught("plugin.json name is 'beat'")

    def test_bad_version(self):
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.update(version="1.0"))
        self.assertCaught("not MAJOR.MINOR.PATCH")

    def test_skill_name_mismatch(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text(p.read_text().replace("name: heartbeat", "name: heart-beat", 1))
        self.assertCaught("frontmatter name is 'heart-beat'")

    def test_missing_frontmatter(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text("# no frontmatter\n")
        self.assertCaught("no frontmatter block")

    def test_long_description(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        t = p.read_text()
        p.write_text(t.replace("description: ", "description: " + "x" * 1100, 1))
        self.assertCaught("description is")

    def test_plugin_missing_from_marketplace(self):
        self.edit_json(".claude-plugin/marketplace.json",
                       lambda d: d.update(plugins=[e for e in d["plugins"] if e["name"] != "heartbeat"]))
        self.assertCaught("plugin 'heartbeat' listed 0 times")

    def test_marketplace_wrong_source(self):
        def f(d):
            d["plugins"][0]["source"] = "./elsewhere"
        self.edit_json(".claude-plugin/marketplace.json", f)
        self.assertCaught("source is './elsewhere'")

    def test_marketplace_description_drift(self):
        def f(d):
            d["plugins"][0]["description"] = "stale"
        self.edit_json(".claude-plugin/marketplace.json", f)
        self.assertCaught("description differs")

    def test_skills_sh_missing_path(self):
        self.edit_json("skills.sh.json", lambda d: d.update(paths=d["paths"][1:]))
        self.assertCaught("skills.sh.json: missing")

    def test_skills_sh_stray_path(self):
        self.edit_json("skills.sh.json", lambda d: d["paths"].append("./nowhere"))
        self.assertCaught("is not a plugin's skills folder")

    def test_readme_missing_plugin(self):
        p = self.repo / "README.md"
        p.write_text(p.read_text().replace("heartbeat", "hb"))
        self.assertCaught("README.md: doesn't give the install id heartbeat@blobspire-skills")

    def test_readme_missing_bundle(self):
        p = self.repo / "README.md"
        p.write_text(p.read_text().replace("all@blobspire-skills", "everything"))
        self.assertCaught("install id all@blobspire-skills")

    def test_bundle_leaves_out_a_skill(self):
        self.edit_json("plugins/all/.claude-plugin/plugin.json",
                       lambda d: d.update(dependencies=[x for x in d["dependencies"] if x != "heartbeat"]))
        self.assertCaught("dependencies leave out 'heartbeat'")

    def test_new_skill_plugin_must_join_the_bundle(self):
        src = self.repo / "plugins/heartbeat"
        dst = self.repo / "plugins/heartbeat-two"
        shutil.copytree(src, dst)
        (dst / "skills/heartbeat").rename(dst / "skills/heartbeat-two")
        self.assertCaught("dependencies leave out 'heartbeat-two'")

    def test_bundle_names_unknown_plugin(self):
        self.edit_json("plugins/all/.claude-plugin/plugin.json", lambda d: d["dependencies"].append("ghost"))
        self.assertCaught("dependencies name 'ghost'")

    def test_bundle_duplicate_dependency(self):
        self.edit_json("plugins/all/.claude-plugin/plugin.json", lambda d: d["dependencies"].append("heartbeat"))
        self.assertCaught("dependencies list a plugin twice")

    def test_bundle_without_dependencies(self):
        self.edit_json("plugins/all/.claude-plugin/plugin.json", lambda d: d.pop("dependencies"))
        self.assertCaught('needs "dependencies"')

    def test_bundle_with_own_skills(self):
        (self.repo / "plugins/all/skills/all").mkdir(parents=True)
        (self.repo / "plugins/all/skills/all/SKILL.md").write_text("---\nname: all\ndescription: x\n---\n")
        self.assertCaught("the bundle ships no skills of its own")

    def test_skills_sh_must_not_list_bundle(self):
        self.edit_json("skills.sh.json", lambda d: d["paths"].append("./plugins/all/skills"))
        self.assertCaught("is not a plugin's skills folder")

    def test_pycache_in_exported_copy_is_ignored(self):
        # an exported copy (git archive) has no .git; caches the .gitignore names are not "published"
        d = self.repo / "plugins/heartbeat/skills/heartbeat/__pycache__"
        d.mkdir()
        (d / "x.pyc").write_bytes(b"0")
        self.assertEqual(C.check(self.repo), [])

    def test_junk_outside_gitignore_in_exported_copy(self):
        (self.repo / "plugins/heartbeat/skills/heartbeat/x.part.mp4").write_bytes(b"0")
        self.assertCaught("cache or junk file")

    def test_pycache_force_added_in_git_checkout(self):
        d = self.repo / "plugins/heartbeat/skills/heartbeat/__pycache__"
        d.mkdir()
        (d / "x.pyc").write_bytes(b"0")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", str(d / "x.pyc")], check=True)
        self.assertCaught("cache or junk file")

    def test_oversized_file(self):
        (self.repo / "plugins/heartbeat/skills/heartbeat/big.bin").write_bytes(b"0" * (C.MAX_FILE_BYTES + 1))
        self.assertCaught("bytes (max")

    def test_missing_plugin_description(self):
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.pop("description"))
        self.assertCaught("plugin.json has no description")

    def test_bad_plugin_dir_name(self):
        src = self.repo / "plugins/heartbeat"
        src.rename(self.repo / "plugins/Heart_Beat")
        self.assertCaught("plugins/Heart_Beat: name must be lowercase")

    def test_duplicate_marketplace_entry(self):
        self.edit_json(".claude-plugin/marketplace.json", lambda d: d["plugins"].append(dict(d["plugins"][0])))
        self.assertCaught("listed 2 times")

    def test_marketplace_entry_without_plugin(self):
        def f(d):
            d["plugins"].append({"name": "ghost", "source": "./plugins/ghost", "description": "x"})
        self.edit_json(".claude-plugin/marketplace.json", f)
        self.assertCaught("lists 'ghost', which has no plugins/ghost/")

    def test_new_plugin_without_files(self):
        (self.repo / "plugins/new-one").mkdir()
        self.assertCaught("plugins/new-one/.claude-plugin/plugin.json: missing")
        self.assertCaught("missing skills/new-one/SKILL.md")


class TestFrontmatter(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(C.frontmatter("---\nname: a\ndescription: b c\n---\nbody"), {"name": "a", "description": "b c"})

    def test_quoted(self):
        self.assertEqual(C.frontmatter('---\nname: "a"\ndescription: \'b: c\'\n---\n')["description"], "b: c")

    def test_crlf(self):
        self.assertEqual(C.frontmatter("---\r\nname: a\r\ndescription: b\r\n---\r\nbody"), {"name": "a", "description": "b"})

    def test_folded_block(self):
        fm = C.frontmatter("---\nname: a\ndescription: >\n  one\n  two\nother: x\n---\n")
        self.assertEqual(fm, {"name": "a", "description": "one two", "other": "x"})

    def test_literal_block(self):
        self.assertEqual(C.frontmatter("---\ndescription: |-\n  one\n  two\n---\n")["description"], "one\ntwo")

    def test_none(self):
        self.assertIsNone(C.frontmatter("# title\n"))
        self.assertIsNone(C.frontmatter("---\nname: a\n"))


class TestBumps(RepoCopy):
    def setUp(self):
        super().setUp()
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True)

    def commit(self):
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "commit", "-q", "-m", "change"], check=True)

    def test_change_without_bump_fails(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text(p.read_text() + "\nMore.\n")
        self.commit()
        probs = C.check_bumps(self.repo, "HEAD~1")
        self.assertTrue(any("plugins/heartbeat" in x and "bump" in x for x in probs), probs)

    def test_change_with_bump_passes(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text(p.read_text() + "\nMore.\n")
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.update(version="9.9.9"))
        self.commit()
        self.assertEqual(C.check_bumps(self.repo, "HEAD~1"), [])

    def test_lowered_version_fails(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text(p.read_text() + "\nMore.\n")
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.update(version="0.9.0"))
        self.commit()
        probs = C.check_bumps(self.repo, "HEAD~1")
        self.assertTrue(any("is not above" in x for x in probs), probs)

    def test_move_between_plugins_needs_both_bumps(self):
        src = self.repo / "plugins/synced-episode-viewer/skills/synced-episode-viewer/references/data-contract.md"
        dst = self.repo / "plugins/fresh-eyes-review/skills/fresh-eyes-review/data-contract.md"
        subprocess.run(["git", "-C", str(self.repo), "mv", str(src), str(dst)], check=True)
        self.edit_json("plugins/fresh-eyes-review/.claude-plugin/plugin.json", lambda d: d.update(version="9.9.9"))
        self.commit()
        probs = C.check_bumps(self.repo, "HEAD~1")
        self.assertTrue(any("plugins/synced-episode-viewer" in x for x in probs), probs)

    def test_uncommitted_bump_does_not_count(self):
        p = self.repo / "plugins/heartbeat/skills/heartbeat/SKILL.md"
        p.write_text(p.read_text() + "\nMore.\n")
        self.commit()
        self.edit_json("plugins/heartbeat/.claude-plugin/plugin.json", lambda d: d.update(version="9.9.9"))
        self.assertTrue(C.check_bumps(self.repo, "HEAD~1"))

    def test_unknown_base_is_reported(self):
        probs = C.check_bumps(self.repo, "no-such-ref")
        self.assertEqual(len(probs), 1)
        self.assertIn("can't diff against it", probs[0])

    def test_base_without_value(self):
        self.assertEqual(C.main(["check_repo.py", str(self.repo), "--base"]), 2)

    def test_change_outside_plugins_needs_no_bump(self):
        (self.repo / "README.md").write_text((self.repo / "README.md").read_text() + "\nMore.\n")
        self.commit()
        self.assertEqual(C.check_bumps(self.repo, "HEAD~1"), [])


if __name__ == "__main__":
    unittest.main()
