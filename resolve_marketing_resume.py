"""Choose the latest intact artifact for the same input seed; no write permissions."""
import hashlib
import json
import os
from pathlib import Path
import urllib.parse
import urllib.request


def choose_artifact(artifacts, expected_seed_sha, tree_reader):
    candidates = sorted((a for a in artifacts if a.get("name") == "steam-marketing" and not a.get("expired")),
                        key=lambda a: a.get("created_at", ""), reverse=True)
    for artifact in candidates:
        run = artifact.get("workflow_run") or {}
        if run.get("head_branch") != "main" or not run.get("head_sha"):
            continue
        tree = tree_reader(run["head_sha"])
        if any(x.get("path") == "data/steam_marketing_seed.json.gz.b64" and x.get("sha") == expected_seed_sha
               for x in tree.get("tree", [])):
            return str(run["id"])
    return ""


def main():
    explicit = os.environ.get("REQUESTED_RESUME_RUN_ID", "").strip()
    if explicit and not explicit.isdigit():
        raise ValueError("resume_run_id must be numeric")
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    def get(path):
        req = urllib.request.Request("https://api.github.com/repos/" + repo + path,
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "SteamMarketingResume"})
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.load(response)
    run_id = explicit
    if not run_id:
        seed = Path("data/steam_marketing_seed.json.gz.b64").read_bytes()
        seed_sha = hashlib.sha1(b"blob " + str(len(seed)).encode() + b"\0" + seed).hexdigest()
        artifacts = get("/actions/artifacts?name=steam-marketing&per_page=100").get("artifacts", [])
        run_id = choose_artifact(artifacts, seed_sha, lambda sha: get("/git/trees/" + urllib.parse.quote(sha, safe="") + "?recursive=1"))
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        stream.write("run_id=" + run_id + "\n")
    print("Resume source run: " + (run_id or "none; new input"))


if __name__ == "__main__":
    main()
