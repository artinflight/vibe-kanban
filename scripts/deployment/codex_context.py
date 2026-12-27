"""Prepare the reviewed Green migration and audit Codex guidance without writing live state.

Only the exact six known values qualify. No user prompt, rollout, pending input
or live service is edited here. Use the full effective profile object as input.
"""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

ORIGINAL_INDEX = "b65a350bc0c3caa94fa962b165cb91b6fd2f062be44d4e7892d9054a4af361f2"
COMMON = "b058b09cdd1794243f9f310b91c0f010a91ae9800860792a56e7b344679839ab"
DIRECT = "cc1ada5a012ad321a5007e2a8199b66c3fa9f0a7f7daea67d10f97fb64f4fd72"
VARIANTS = ("DEFAULT", "NATIVE_APPROVE_FOR_ME", "RECOMMEND_READ_ONLY")
MARKERS = ("[S25+ ADB documentation", "[Recommend ordinary-worker route",
           "[Windows iOS build lab", "# MCP-wide capabilities")
TOPICS = ("artifacts", "vault", "browser", "android", "ios", "storage", "hardware",
          "printing", "amazon", "elevenlabs", "wakewatch", "turnsteer", "workspace")
REVISION = re.compile(r"^<!-- Vibe guide revision [0-9a-f]{16} -->$", re.M)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def migrate_profiles(current):
    """Never match substrings or normalize operator text. Reject stale plans."""
    result = deepcopy(current)
    codex = result["executors"]["CODEX"]
    common = codex["DEFAULT"]["CODEX"].get("append_prompt")
    if not isinstance(common, str) or digest(common) != COMMON:
        raise ValueError("Unrecognized default instructions")
    worker = common[common.index(MARKERS[1]):common.index(MARKERS[2])]
    for name in VARIANTS:
        normal = codex[name]["CODEX"]
        direct = codex["DIRECT_" + name]["CODEX"]
        extended = direct.get("append_prompt")
        if (normal.get("append_prompt") != common or not isinstance(extended, str)
                or digest(extended) != DIRECT):
            raise ValueError(f"Unrecognized profile instructions for {name}")
        start = extended.index("[Temporary Recommend direct-work workaround")
        end = extended.index(MARKERS[1])
        if extended[:start] + extended[end:] != common:
            raise ValueError("Unexpected direct-work boundary")
        normal["append_prompt"] = None
        direct["append_prompt"] = "\n\n" + extended[start:end].rstrip("\n")
    audit_profiles(result)
    return result, worker.rstrip() + "\n"


def audit_profiles(profiles):
    """Check every variant, including future profiles. Report only the variant."""
    codex = profiles["executors"]["CODEX"]
    if "DEFAULT" not in codex:
        raise ValueError("Expected full Codex profiles including DEFAULT")
    for name, profile in codex.items():
        if name == "recently_used_models":
            continue
        settings = profile["CODEX"]
        for field in ("append_prompt", "developer_instructions", "base_instructions"):
            value = settings.get(field)
            if value is not None and (
                not isinstance(value, str) or any(marker in value for marker in MARKERS)
            ):
                raise ValueError(f"Review shared instructions in CODEX/{name}/{field}")


def revision(guides):
    # Make a guide-only edit visible to native change detection on resume.
    manifest = {name: digest(text) for name, text in guides.items()}
    return "<!-- Vibe guide revision " + digest(json.dumps(manifest, sort_keys=True))[:16] + " -->"


def prepare(current, original):
    if digest(original) != ORIGINAL_INDEX:
        raise ValueError("Global instructions changed. Reconcile before migration.")
    profiles, worker = migrate_profiles(current)
    sections = original.split("\n## ")[1:]
    guides = dict(zip(TOPICS, ("## " + s.rstrip() for s in sections), strict=True))
    index = Path(__file__).with_name("codex_context_index.md").read_text()
    for name in ("storage", "workspace"):
        index = index.replace("{{" + name + "}}", guides.pop(name))
    guides["workers"] = worker
    guides = {name + ".md": text.rstrip() + "\n" for name, text in guides.items()}
    index += "\n" + revision(guides) + "\n"
    audit_index(index, guides)
    return profiles, index, guides


def audit_index(index, guides):
    expected = {name + ".md" for name in TOPICS if name not in ("storage", "workspace")}
    expected.add("workers.md")
    if not all(key in index for key in ("$CODEX_HOME/vibe-guides/", "## Host storage policy",
                                        "## Keep the Vibe workspace branch attached")):
        raise ValueError("Missing guidance location, storage policy or branch rules")
    if not expected <= guides.keys() or not all(
        content.strip() and f"`{name}`" in index for name, content in guides.items()
    ):
        raise ValueError("Missing, empty or unindexed guidance")
    if REVISION.findall(index) != [revision(guides)]:
        raise ValueError("Update the guide revision in AGENTS.md to " + revision(guides))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path, help="Effective profiles JSON or repository defaults")
    parser.add_argument("--home", type=Path, help="Also check the installed Codex guide index")
    args = parser.parse_args()
    audit_profiles(json.loads(args.profiles.read_text()))
    if args.home:
        guides = {p.name: p.read_text() for p in (args.home / "vibe-guides").glob("*.md")}
        audit_index((args.home / "AGENTS.md").read_text(), guides)
    print("Codex context audit passed")


if __name__ == "__main__":
    main()
