"""Offline tests. Real profiles, instructions and session content stay off Git."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import codex_context as ctx


class ContextTests(unittest.TestCase):
    def setUp(self):
        adb, worker, ios, _ = ctx.MARKERS
        direct = "[Temporary Recommend direct-work workaround v1]\nDirect only."
        self.worker = worker + " v1]\nRun the approved client.\n"
        self.common = f"\n\n{adb}]\nAndroid.\n\n{self.worker}\n\n{ios}]\niOS."
        self.extended = self.common.replace(worker, direct + "\n\n\n" + worker)
        self.codex = {"recently_used_models": {"models": ["saved"]}}
        for name in ctx.VARIANTS:
            for prefix, text in (("", self.common), ("DIRECT_", self.extended)):
                self.codex[prefix + name] = {"CODEX": {
                    "append_prompt": text, "sandbox": "read-only", "model": "saved",
                    "developer_instructions": "Standing preference.",
                }}
        self.codex["CUSTOM"] = {"CODEX": {"append_prompt": "Repeat this. Repeat this."}}
        self.profiles = {"executors": {
            "CODEX": self.codex, "OTHER": {"DEFAULT": {"OTHER": {"append_prompt": self.common}}},
        }}
        headings = {"storage": "Host storage policy",
                    "workspace": "Keep the Vibe workspace branch attached"}
        self.original = "# Index\n" + "".join(
            f"\n## {headings.get(name, name)}\nBody for {name}.\n"
            for name in ctx.TOPICS
        )
        self.enterContext(patch.multiple(ctx, ORIGINAL_INDEX=ctx.digest(self.original),
                                         COMMON=ctx.digest(self.common),
                                         DIRECT=ctx.digest(self.extended)))

    def test_preserves_non_target_settings_and_every_topic(self):
        expected = deepcopy(self.profiles)
        after, index, guides = ctx.prepare(self.profiles, self.original)
        self.assertEqual(expected, self.profiles)
        for name in ctx.VARIANTS:
            codex = expected["executors"]["CODEX"]
            codex[name]["CODEX"]["append_prompt"] = None
            codex["DIRECT_" + name]["CODEX"]["append_prompt"] = (
                "\n\n[Temporary Recommend direct-work workaround v1]\nDirect only."
            )
        self.assertEqual(expected, after)
        self.assertEqual(self.worker, guides["workers.md"])
        for name in ctx.TOPICS:
            self.assertIn(f"Body for {name}.", index if name in ("storage", "workspace")
                          else guides[name + ".md"])
        self.assertNotIn("{{", index)

    def test_refuses_mixed_or_intentionally_repeated_text(self):
        for value in ("", None, self.common * 2, "Operator note" + self.common,
                      self.common.rstrip() + " ", self.common + "Operator note"):
            self.codex["RECOMMEND_READ_ONLY"]["CODEX"]["append_prompt"] = value
            with self.assertRaises(ValueError):
                ctx.migrate_profiles(self.profiles)

    def test_refuses_stale_index_or_variant(self):
        with self.assertRaises(ValueError):
            ctx.prepare(self.profiles, self.original + "New instructions.")
        self.codex["DIRECT_DEFAULT"]["CODEX"]["append_prompt"] = self.extended + "New"
        with self.assertRaises(ValueError):
            ctx.prepare(self.profiles, self.original)

    def test_revision_tracks_topic_edits_and_unindexed_files(self):
        _, index, guides = ctx.prepare(self.profiles, self.original)
        old = ctx.revision(guides)
        guides["ios.md"] += "Updated.\n"
        with self.assertRaises(ValueError):
            ctx.audit_index(index, guides)
        ctx.audit_index(index.replace(old, ctx.revision(guides)), guides)
        for name in ("extra.md", "workers.md"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                changed = dict(guides)
                if name in changed:
                    del changed[name]
                else:
                    changed[name] = "New."
                ctx.audit_index(index.replace(old, ctx.revision(changed)), changed)

    def test_detects_reintroduction_on_future_profiles(self):
        result, _ = ctx.migrate_profiles(self.profiles)
        for field in ("developer_instructions", "append_prompt", "base_instructions"):
            result["executors"]["CODEX"]["FUTURE"] = {"CODEX": {field: self.common}}
            with self.assertRaisesRegex(ValueError, "FUTURE"):
                ctx.audit_profiles(result)

    def test_preserves_required_inline_rules(self):
        _, index, guides = ctx.prepare(self.profiles, self.original)
        for label in ("## Host storage policy", "## Keep the Vibe workspace branch attached",
                      "$CODEX_HOME/vibe-guides/", "`workers.md`"):
            with self.subTest(label=label), self.assertRaises(ValueError):
                ctx.audit_index(index.replace(label, ""), guides)

    def test_partial_profiles_are_not_an_audit(self):
        with self.assertRaises(ValueError):
            ctx.audit_profiles({"executors": {"CODEX": {}}})

    def test_repo_defaults(self):
        root = Path(__file__).resolve().parents[2]
        defaults = json.loads((root / "crates/executors/default_profiles.json").read_text())
        ctx.audit_profiles(defaults)
        # A new per-message default warrants an explicit review, even with a new heading.
        for name, profile in defaults["executors"]["CODEX"].items():
            if name != "recently_used_models":
                self.assertFalse(profile["CODEX"].get("append_prompt"), name)


if __name__ == "__main__":
    unittest.main()
