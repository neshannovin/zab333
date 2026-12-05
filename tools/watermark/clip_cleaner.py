#!/usr/bin/env python3
"""
Shavix Clip Cleaner - removes burned-in watermark / promo text from the picture-word clips
for good (the cleaned files replace the originals on the media server).

How it finds the text (several methods together, per clip):
  1. Set-wide prior   - overlay text that sits on the same pixels in many clips
                        (frequency of persistent edges across clips, see detect_watermark.py).
  2. OCR (optional)   - RapidOCR (PP-OCR, ONNX) reads the frames; any text that contains
                        the promo keywords (amirrezaeeeeee, instagram, www, .com, @ ...) is taken.
  3. Glyph mask       - "temporal min/max": light text stays light in every frame while the
                        film behind it changes, so the per-pixel minimum over time shows the
                        exact letters (maximum for dark text). Otsu + colour distance give
                        the pixels of the letters themselves, not a big box.
  4. Tracking         - if the text moves, it is followed frame by frame with template matching.
How it removes the text:
  5. Inpainting       - only the letter pixels (+ a thin halo for shadow / anti-aliasing) are
                        rebuilt from their surroundings (OpenCV Telea), frame by frame.
  6. Re-encode        - H.264 (CRF 18) + original audio, faststart, same file name.

Install once:   pip install opencv-python-headless numpy imageio-ffmpeg rapidocr_onnxruntime
Run:
   python tools/watermark/clip_cleaner.py --out cleaned                 # download + clean all
   python tools/watermark/clip_cleaner.py --src D:/clips --out cleaned  # files already on disk
   python tools/watermark/clip_cleaner.py --limit 10 --preview          # quick test + previews
Options: --shard 3/12 (process every 12th clip starting at 3), --keywords "amir,insta"
Outputs: cleaned/<set>/<file>.mp4, cleaned/clean_report.json, cleaned/previews/*.jpg
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import detect_watermark as dw  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
DEFAULT_KEYWORDS = "amirreza,amirrezaee,rezaee,eeeee,instagram,insta,gram,www,.com,.ir,http,@,telegram,t.me,youtube,page,follow"


# ----------------------------------------------------------------------------- helpers
def log(*a):
    print(*a, flush=True)


def ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa
        sys.exit("ffmpeg not found: pip install imageio-ffmpeg (or install ffmpeg)")


def download(url, path, tries=4):
    host = urllib.parse.urlparse(url)
    ref = f"{host.scheme}://{host.netloc}/"
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": ref, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            if os.path.getsize(path) > 10000:
                return True, "ok"
            last = "file too small"
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (401, 403, 404):
                break
        except Exception as e:  # noqa
            last = str(e)
        time.sleep(1.5 * (k + 1))
    return False, last


class Ocr:
    """Optional RapidOCR wrapper (works with rapidocr_onnxruntime 1.x and rapidocr 2.x/3.x)."""

    def __init__(self):
        self.engine = None
        self.kind = None
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore
            self.engine, self.kind = RapidOCR(), "onnx1"
        except Exception:  # noqa
            try:
                from rapidocr import RapidOCR  # type: ignore
                self.engine, self.kind = RapidOCR(), "v2"
            except Exception:  # noqa
                self.engine = None

    @property
    def ok(self):
        return self.engine is not None

    def read(self, img):
        """-> list of (x, y, w, h, text, score) in image pixels."""
        if not self.engine:
            return []
        try:
            out = []
            if self.kind == "onnx1":
                res, _ = self.engine(img)
                for box, txt, sc in res or []:
                    pts = np.array(box, dtype=np.float32)
                    x, y = pts[:, 0].min(), pts[:, 1].min()
                    out.append((x, y, pts[:, 0].max() - x, pts[:, 1].max() - y, str(txt), float(sc)))
            else:
                r = self.engine(img)
                boxes = getattr(r, "boxes", None)
                txts = getattr(r, "txts", None)
                scores = getattr(r, "scores", None)
                if boxes is not None and txts is not None:
                    for box, txt, sc in zip(boxes, txts, scores if scores is not None else [1] * len(txts)):
                        pts = np.array(box, dtype=np.float32)
                        x, y = pts[:, 0].min(), pts[:, 1].min()
                        out.append((x, y, pts[:, 0].max() - x, pts[:, 1].max() - y, str(txt), float(sc)))
            return out
        except Exception as e:  # noqa
            log("  ocr error:", e)
            return []


def is_promo(text, keywords):
    t = re.sub(r"\s+", "", text.lower())
    if not t:
        return False
    if re.search(r"e{4,}", t):  # amirrezaeeeeee
        return True
    return any(k and k in t for k in keywords)


# ----------------------------------------------------------------------------- per clip
def read_samples(path, n=24):
    cap = cv2.VideoCapture(path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    frames = []
    idx = set(np.linspace(0, max(0, total - 1), num=min(n, max(1, total))).astype(int).tolist()) if total > 0 else None
    k = 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        if idx is None or k in idx:
            frames.append(fr)
        k += 1
    cap.release()
    return frames, fps


def glyph_mask_in_box(samples, box, halo):
    """Exact letter pixels of overlay text inside box (x, y, w, h) in pixels."""
    x, y, w, h = box
    stack = np.stack([cv2.cvtColor(f[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY) for f in samples]).astype(np.float32)
    tmin = stack.min(axis=0)
    tmax = stack.max(axis=0)
    tmed = np.median(stack, axis=0)
    # polarity: light text -> temporal min is high on the letters; dark text -> temporal max low
    light = float(np.percentile(tmin, 97) - np.median(tmin))
    dark = float(np.median(tmax) - np.percentile(tmax, 3))
    if light >= dark:
        src = cv2.normalize(tmin, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    else:
        src = cv2.normalize(255 - tmax, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    _, m = cv2.threshold(src, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # stable pixels only (the letters do not change much over time)
    spread = stack.std(axis=0)
    stable = spread < max(18.0, float(np.percentile(spread, 40)))
    m = (m > 0) & (stable | (src > 200))
    m = m.astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    cover = float((m > 0).mean())
    if cover < 0.01 or cover > 0.75:
        # could not isolate the letters (very low contrast): rebuild the whole box instead
        m = np.full((h, w), 255, np.uint8)
    if halo > 0:
        m = cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * halo + 1, 2 * halo + 1)))
    return m, tmed.astype(np.uint8)


def find_regions(samples, prior_boxes, ocr, keywords, pad):
    """-> list of boxes (x, y, w, h) in pixels + list of methods used."""
    H, W = samples[0].shape[:2]
    regions, methods, moving = [], [], []
    for bx, by, bw, bh in prior_boxes:
        regions.append([int(bx * W), int(by * H), int(bw * W), int(bh * H)])
    if regions:
        methods.append("prior")
    if ocr is not None and ocr.ok:
        picks = [samples[i] for i in sorted(set(np.linspace(0, len(samples) - 1, num=min(4, len(samples))).astype(int).tolist()))]
        stack = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in samples]).astype(np.float32)
        tmin = cv2.cvtColor(stack.min(axis=0).astype(np.uint8), cv2.COLOR_GRAY2BGR)
        found = 0
        dets = []  # (pick index, box)
        for pi, img in enumerate(picks + [tmin]):
            for x, y, w, h, txt, sc in ocr.read(img):
                if sc < 0.45 or not is_promo(txt, keywords):
                    continue
                dets.append((pi, [int(x), int(y), int(w), int(h)], picks[pi] if pi < len(picks) else None))
                found += 1
        for pi, b, frame in dets:
            # static if the text is found at (almost) the same place in other frames or in the temporal min
            same = sum(1 for pj, c, _ in dets if pj != pi and _iou(b, c) > 0.3)
            if same >= 1 or frame is None:
                regions.append(b)
            elif frame is not None:
                x, y, w, h = b
                g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                tpl = g[max(0, y):y + h, max(0, x):x + w]
                if tpl.size > 50:
                    moving.append(tpl.copy())
        if found:
            methods.append("ocr")
        if moving:
            methods.append("tracking")
    # pad, clip and merge
    out = []
    for x, y, w, h in regions:
        x0, y0 = max(0, x - pad), max(0, y - pad)
        x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
        if x1 - x0 > 4 and y1 - y0 > 4:
            out.append([x0, y0, x1, y1])
    merged = True
    while merged:
        merged = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                a, b = out[i], out[j]
                if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                    out[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    out.pop(j)
                    merged = True
                    break
            if merged:
                break
    return [[a[0], a[1], a[2] - a[0], a[3] - a[1]] for a in out], methods, moving


def _iou(a, b):
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0, min(ax1, bx1) - max(a[0], b[0]))
    ih = max(0, min(ay1, by1) - max(a[1], b[1]))
    inter = iw * ih
    return inter / max(1, a[2] * a[3] + b[2] * b[3] - inter)


class Track:
    """Follows moving text with template matching (on a half-size frame for speed)."""

    def __init__(self, template, halo):
        self.t = cv2.resize(template, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
        self.size = template.shape[::-1]
        self.halo = halo

    def mask(self, frame):
        g = cv2.cvtColor(cv2.resize(frame, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        if g.shape[0] < self.t.shape[0] or g.shape[1] < self.t.shape[1]:
            return None
        r = cv2.matchTemplate(g, self.t, cv2.TM_CCOEFF_NORMED)
        _, mx, _, loc = cv2.minMaxLoc(r)
        if mx < 0.5:
            return None
        x, y = loc[0] * 2, loc[1] * 2
        w, h = self.size
        m = np.zeros(frame.shape[:2], np.uint8)
        p = self.halo + 2
        m[max(0, y - p):y + h + p, max(0, x - p):x + w + p] = 255
        return m


def clean_clip(src, dst, prior_boxes, ocr, a, preview_dir=None):
    samples, fps = read_samples(src)
    if len(samples) < 3:
        return {"status": "error", "why": "cannot read video"}
    H, W = samples[0].shape[:2]
    pad = max(3, int(min(W, H) * 0.012))
    regions, methods, moving = find_regions(samples, prior_boxes, ocr, a.keywords, pad)
    if not regions and not moving:
        shutil.copyfile(src, dst)
        return {"status": "no-text", "methods": methods, "size": [W, H]}
    halo = max(3, int(min(W, H) / 160))
    masks = []
    for (x, y, w, h) in regions:
        m, _ = glyph_mask_in_box(samples, (x, y, w, h), halo)
        masks.append(((x, y, w, h), m))
    tracks = [Track(t, halo) for t in moving]
    full = np.zeros((H, W), np.uint8)
    for (x, y, w, h), m in masks:
        full[y:y + h, x:x + w] = np.maximum(full[y:y + h, x:x + w], m)

    ff = ffmpeg_exe()
    tmp_out = dst + ".part.mp4"
    cmd = [ff, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", f"{fps:.5f}", "-i", "-",
           "-i", src, "-map", "0:v:0", "-map", "1:a?", "-c:v", "libx264", "-preset", a.preset, "-crf", str(a.crf),
           "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", "-shortest", tmp_out]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    cap = cv2.VideoCapture(src)
    n = 0
    first_before = first_after = None
    radius = max(3, halo + 1)
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        mk = full
        for tr in tracks:
            tm = tr.mask(fr)
            if tm is not None:
                mk = np.maximum(mk, tm)
        out = cv2.inpaint(fr, mk, radius, cv2.INPAINT_TELEA) if mk.any() else fr
        if n == len(samples) // 2 and preview_dir:
            first_before, first_after = fr.copy(), out.copy()
        try:
            p.stdin.write(out.tobytes())
        except BrokenPipeError:
            break
        n += 1
    cap.release()
    p.stdin.close()
    err = p.stderr.read().decode(errors="ignore")
    p.wait()
    if p.returncode != 0 or not os.path.exists(tmp_out):
        return {"status": "error", "why": err[-300:]}
    os.replace(tmp_out, dst)
    if preview_dir and first_before is not None:
        os.makedirs(preview_dir, exist_ok=True)
        name = os.path.splitext(os.path.basename(dst))[0][:60]
        vis = first_before.copy()
        for (x, y, w, h), _ in masks:
            cv2.rectangle(vis, (x, y), (x + w, y + h), (0, 0, 255), 2)
        sbs = np.hstack([vis, first_after])
        cv2.imwrite(os.path.join(preview_dir, name + ".jpg"), sbs, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return {"status": "cleaned", "methods": methods, "size": [W, H], "frames": n,
            "boxes": [[round(x / W, 4), round(y / H, 4), round(w / W, 4), round(h / H, 4)] for (x, y, w, h), _ in masks]}


# ----------------------------------------------------------------------------- prior
def build_prior(items, tmpdir, a):
    """Set-wide overlay boxes from a sample of clips (detect_watermark method)."""
    by_set = {}
    for sid, url, rel in items:
        by_set.setdefault(sid, []).append((url, rel))
    prior = {}
    rnd = np.random.RandomState(1405)
    for sid, lst in by_set.items():
        pick = [lst[i] for i in rnd.permutation(len(lst))[: a.prior_sample]]
        groups = {}
        for url, rel in pick:
            path = local_or_download(url, rel, tmpdir, a)
            if not path:
                continue
            r = dw.clip_features(path)
            if r is None:
                continue
            m, res = r
            groups.setdefault(res, []).append(m)
        for res, maps in groups.items():
            if len(maps) < 4:
                continue
            freq = np.mean(np.stack(maps), axis=0)
            bx = dw.boxes_from_frequency(freq, a.threshold)
            prior[(sid, res)] = [b[:4] for b in bx]
            log(f"prior {sid} {res[0]}x{res[1]} from {len(maps)} clips: {prior[(sid, res)]}")
    return prior


def local_or_download(url, rel, tmpdir, a):
    if a.src:
        p = os.path.join(a.src, rel)
        return p if os.path.exists(p) else None
    p = os.path.join(tmpdir, hashlib.md5(url.encode()).hexdigest()[:16] + ".mp4")
    if os.path.exists(p) and os.path.getsize(p) > 10000:
        return p
    ok, why = download(url, p)
    if not ok:
        log("  download failed:", why, "|", url[-80:])
        return None
    return p


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", default=os.path.join(HERE, "..", "..", "assets", "clips", "picture_words.json"))
    ap.add_argument("--out", default="cleaned")
    ap.add_argument("--src", help="folder with the original clips (<set>/<file> like the URL path)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--shard", default="0/1", help="k/n: process clips k, k+n, k+2n ...")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--threshold", type=float, default=0.42)
    ap.add_argument("--prior-sample", type=int, default=36)
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--preview", action="store_true", help="save before/after images")
    ap.add_argument("--keywords", default=DEFAULT_KEYWORDS)
    a = ap.parse_args()
    a.keywords = [k.strip().lower() for k in a.keywords.split(",") if k.strip()]

    data = json.load(open(a.json, encoding="utf-8"))
    items = []
    for s in data["sets"]:
        for l in s["lessons"]:
            for w in l["words"]:
                for c in w["c"]:
                    rel = urllib.parse.unquote(urllib.parse.urlparse(c[1]).path.lstrip("/"))
                    items.append((s["id"], c[1], rel))
    k, n = (int(v) for v in a.shard.split("/"))
    work = items[k::n]
    if a.limit:
        work = work[: a.limit]
    os.makedirs(a.out, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="shavix_cc_")
    ocr = None if a.no_ocr else Ocr()
    log(f"clips: {len(work)} of {len(items)} | OCR: {'on (' + ocr.kind + ')' if ocr and ocr.ok else 'off'} | ffmpeg: {ffmpeg_exe()}")

    prior = build_prior(items, tmpdir, a)

    report = {}

    def one(it):
        sid, url, rel = it
        dst = os.path.join(a.out, rel)
        if os.path.exists(dst):
            return rel, {"status": "skip"}
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        src = local_or_download(url, rel, tmpdir, a)
        if not src:
            return rel, {"status": "download-failed"}
        cap = cv2.VideoCapture(src)
        res = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        cap.release()
        pb = prior.get((sid, res), [])
        try:
            r = clean_clip(src, dst, pb, ocr if (ocr and ocr.ok) else None, a, os.path.join(a.out, "previews") if a.preview else None)
        except Exception as e:  # noqa
            r = {"status": "error", "why": str(e)}
        if not a.src:
            try:
                os.remove(src)
            except OSError:
                pass
        r["url"] = url
        return rel, r

    stats = {}
    t0 = time.time()
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for i, (rel, r) in enumerate(ex.map(one, work), 1):
            report[rel] = r
            stats[r["status"]] = stats.get(r["status"], 0) + 1
            if i % 20 == 0 or i == len(work):
                log(f"{i}/{len(work)}  {stats}  {time.time() - t0:.0f}s")
    json.dump({"stats": stats, "clips": report}, open(os.path.join(a.out, f"clean_report_{k}.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # the same boxes as an app mask (per clip): useful even before the cleaned files are uploaded
    mask = {"version": 2, "updated": int(time.time() * 1000), "style": "auto", "blur": 16, "rules": [], "clips": {}}
    for rel, r in report.items():
        if r.get("status") == "cleaned" and r.get("boxes"):
            mask["clips"][r["url"]] = {"mode": "auto", "boxes": r["boxes"]}
    json.dump(mask, open(os.path.join(a.out, f"watermark_mask_part_{k}.json"), "w", encoding="utf-8"), ensure_ascii=False)
    log("done:", stats)
    return 0 if stats.get("cleaned", 0) + stats.get("no-text", 0) + stats.get("skip", 0) > 0 else 2


if __name__ == "__main__":
    sys.exit(main())
