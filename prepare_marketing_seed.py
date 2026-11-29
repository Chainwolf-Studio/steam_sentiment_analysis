"""Prepare a deterministic, auditable seed from the user-provided XLSX."""
import argparse
import base64
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path

from openpyxl import load_workbook
from marketing_rules import classify, VERSION


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    book = load_workbook(args.input, read_only=True, data_only=True)
    iterator = book.active.values
    fields = next(iterator)
    rows, counts, appids, collected = [], Counter(), set(), []
    for values in iterator:
        r = dict(zip(fields, values))
        if not r.get("appid"):
            continue
        appid = int(r["appid"])
        if appid in appids:
            raise ValueError(f"Duplicate AppID {appid}")
        appids.add(appid)
        selection = classify(r.get("ai_disclosure"))
        counts[selection["selection_status"]] += 1
        if r.get("collected_at_utc"):
            collected.append(r["collected_at_utc"])
        if selection["selection_status"] in ("missing", "not_candidate"):
            continue
        release = r.get("release_date")
        rows.append(dict(appid=appid, name=r["name"],
                         release_date=release.date().isoformat() if hasattr(release, "date") else str(release or ""),
                         original_total_reviews=r.get("total_reviews"),
                         original_collected_at_utc=r.get("collected_at_utc"),
                         original_reviews_status=r.get("reviews_status"),
                         store_url=r.get("store_url"), ai_disclosure=r["ai_disclosure"], **selection))
    source = {"filename": args.input.name, "sha256": hashlib.sha256(args.input.read_bytes()).hexdigest(),
              "rows": len(appids), "collected_at_utc_min": min(collected), "collected_at_utc_max": max(collected),
              "selection_counts_all_rows": dict(counts), "rule_version": VERSION}
    data = json.dumps({"source": source, "candidates": rows}, ensure_ascii=False, separators=(",", ":")).encode()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "steam_marketing_seed.json.gz.b64").write_bytes(base64.b64encode(gzip.compress(data, mtime=0)))
    (args.output_dir / "marketing_source.json").write_text(json.dumps(source, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(source, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
