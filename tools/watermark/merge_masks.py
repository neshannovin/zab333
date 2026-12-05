#!/usr/bin/env python3
"""Merge watermark_mask_part_*.json (from clip_cleaner.py shards) into one app mask.
   python tools/watermark/merge_masks.py cleaned  ->  assets/clips/watermark_mask.json"""
import glob, json, os, sys, time

src = sys.argv[1] if len(sys.argv) > 1 else "cleaned"
out = sys.argv[2] if len(sys.argv) > 2 else "assets/clips/watermark_mask.json"
base = {"version": 2, "updated": int(time.time() * 1000), "style": "auto", "blur": 16, "rules": [], "clips": {}}
if os.path.exists(out):
    try:
        old = json.load(open(out, encoding="utf-8"))
        base["rules"] = old.get("rules", [])
        base["clips"].update(old.get("clips", {}))
    except Exception:
        pass
n = 0
for f in glob.glob(os.path.join(src, "**", "watermark_mask_part_*.json"), recursive=True):
    part = json.load(open(f, encoding="utf-8"))
    base["clips"].update(part.get("clips", {}))
    n += 1
json.dump(base, open(out, "w", encoding="utf-8"), ensure_ascii=False)
print(f"merged {n} parts -> {out}: {len(base['clips'])} clips, {len(base['rules'])} rules")
