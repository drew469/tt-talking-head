"""
Transcribe talking-head reels for the TikTok research (spoken hook + full script per video).

Runs after build.py in the GitHub Action. For every reel that has no transcript yet it
downloads the video from the temporary link Apify returned, transcribes the audio with
faster-whisper (free, runs on the runner), and reads the on-screen text from the first
seconds with Tesseract OCR. Per page, the top 4 and bottom 4 reels by views go first, so a
time-limited run still covers the best and worst of every page.

Output: data/transcripts.json  {shortCode: {...}}
"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.argv = ["build.py"]
import build  # noqa: E402  (reuses the dashboard's own outlier score)

OUT = ROOT / "data" / "transcripts.json"
MAX_PER_RUN = int(os.environ.get("TX_MAX_PER_RUN", "200"))
BUDGET_S = int(os.environ.get("TX_BUDGET_SECONDS", "2700"))
EDGE = int(os.environ.get("TX_EDGE", "4"))  # top and bottom reels per page that go first
MODEL = os.environ.get("TX_MODEL", "small.en")
OCR_TIMES = [0.3, 1.0, 2.0, 3.5]


def log(msg):
    print(f"[transcribe] {msg}", flush=True)


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def download(url, target):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(target, "wb") as f:
        f.write(r.read())
    return os.path.getsize(target) > 10_000


def ocr_frames(video, workdir):
    texts = []
    for t in OCR_TIMES:
        img = os.path.join(workdir, f"f{t}.png")
        if run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", video, "-frames:v", "1",
                "-vf", "scale=1080:-2,format=gray", img]).returncode != 0 or not os.path.exists(img):
            continue
        r = run(["tesseract", img, "stdout", "--psm", "11"])
        lines = [ln.strip() for ln in r.stdout.splitlines() if len(ln.strip()) >= 3]
        texts.append({"t": t, "text": " / ".join(lines)[:400]})
    return texts


def main():
    history = json.loads(build.HISTORY_PATH.read_text())
    done = json.loads(OUT.read_text()) if OUT.exists() else {}
    scored = {p["code"]: p for p in build.score_posts(history)}
    handles = {h.lower() for g in build.CONFIG["groups"].values() for h in g}
    reels = [p for p in history["posts"].values()
             if p.get("kind") == "reel" and p.get("video") and p.get("views") and p["owner"] in handles]
    by_owner = {}
    for p in reels:
        by_owner.setdefault(p["owner"], []).append(p)
    priority = {}
    for owner, ps in by_owner.items():
        ps.sort(key=lambda p: p["views"], reverse=True)
        for p in ps[:EDGE] + ps[-EDGE:]:
            priority[p["code"]] = 0
    todo = [p for p in reels if p["code"] not in done]
    for p in todo:
        p["score"] = (scored.get(p["code"]) or {}).get("score")
    todo.sort(key=lambda p: (priority.get(p["code"], 1), -p["views"]))
    todo = todo[:MAX_PER_RUN]
    log(f"{len(todo)} reels to transcribe ({len(done)} already done)")
    if not todo:
        return

    from faster_whisper import WhisperModel
    model = WhisperModel(MODEL, device="cpu", compute_type="int8")
    start = time.time()
    for p in todo:
        if time.time() - start > BUDGET_S:
            log("time budget used up; the rest will be done next run")
            break
        with tempfile.TemporaryDirectory() as wd:
            vid = os.path.join(wd, "v.mp4")
            try:
                if not download(p["video"], vid):
                    raise RuntimeError("empty download")
            except Exception as e:  # link expired or blocked
                log(f"skip {p['code']} (@{p['owner']}): download failed: {e}")
                continue
            wav = os.path.join(wd, "a.wav")
            has_audio = run(["ffmpeg", "-v", "error", "-y", "-i", vid, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]).returncode == 0
            segs = []
            if has_audio and os.path.exists(wav):
                try:
                    # decode ourselves: newer PyAV breaks faster-whisper's own decoder
                    import wave, numpy as np
                    with wave.open(wav) as w:
                        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
                    pieces, _ = model.transcribe(audio, vad_filter=True, beam_size=1)
                    segs = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()} for s in pieces]
                except Exception as e:
                    log(f"speech failed for {p['code']}: {e}")
            try:
                onscreen = ocr_frames(vid, wd)
            except Exception as e:
                log(f"ocr failed for {p['code']}: {e}")
                onscreen = []
            hook_spoken = " ".join(s["text"] for s in segs if s["start"] < 3.0).strip()
            done[p["code"]] = {
                "url": p["url"], "owner": p["owner"], "group": p.get("group"),
                "views": p.get("views"), "likes": p.get("likes"), "comments": p.get("comments"), "posted": p.get("posted"), "caption": p.get("caption"), "score": p.get("score"), "duration": p.get("duration"),
                "hook_spoken": hook_spoken,
                "hook_onscreen": onscreen[0]["text"] if onscreen else "",
                "onscreen": onscreen,
                "transcript": " ".join(s["text"] for s in segs).strip(),
                "segments": segs,
                "transcribed_at": build.NOW.isoformat(),
            }
            log(f"ok {p['code']} @{p['owner']} score {p.get('score')} — {len(segs)} segments")
            OUT.write_text(json.dumps(done, indent=1))  # save as we go

    # keep the file small: drop transcripts of posts that have left the history window
    keep = set(history["posts"])
    done = {c: v for c, v in done.items() if c in keep}
    OUT.write_text(json.dumps(done, indent=1))
    log(f"transcripts.json now holds {len(done)} reels")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the dashboard refresh
        log(f"FAILED: {e}")
    sys.stdout.flush()
    os._exit(0)
