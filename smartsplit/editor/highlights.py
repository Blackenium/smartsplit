"""Smart highlight selection: turn a long talking video into a few high-impact
clips instead of many evenly-cut ones.

Pipeline:
  1. transcribe the whole video (faster-whisper, segment level)
  2. a LOCAL LLM (Ollama) scores the transcript through a "virality" framework
     (hook, emotional peak, opinion, revelation, conflict, quotable, payoff)
  3. keep the top-N moments, snapped to sentence boundaries

No data leaves the machine. Requires a running Ollama server (see HL_HOST) with
the HL_MODEL pulled.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from ..config import (HL_HOST, HL_MAX_CLIP, HL_MIN_CLIP, HL_MODEL, HL_NUM_CTX,
                      HL_PAD_BEFORE, HL_PER_WINDOW_MAX, HL_WINDOW_CHARS,
                      HL_WINDOW_SECONDS)
from ..console import fail, step_done, step_progress
from .energy import apply_energy_boost


# --------------------------------------------------------------------------- #
#  Transcription (whole video, segment level)
# --------------------------------------------------------------------------- #
def transcribe_segments(model, video: Path, language) -> list[tuple[float, float, str]]:
    """(start, end, text) for every speech segment of the whole video."""
    segments, info = model.transcribe(str(video), language=language, beam_size=5,
                                      vad_filter=True, word_timestamps=False)
    dur = info.duration or 1.0
    out: list[tuple[float, float, str]] = []
    for seg in segments:
        step_progress("transcribing", min(1.0, seg.end / dur))
        text = seg.text.strip()
        if text:
            out.append((float(seg.start), float(seg.end), text))
    step_done("transcribing")
    return out


def _transcript_block(segments) -> str:
    """Timestamped lines the LLM can quote start/end from: [12.3-15.0] text."""
    return "\n".join(f"[{s:.1f}-{e:.1f}] {t}" for s, e, t in segments)


# --------------------------------------------------------------------------- #
#  Local LLM scoring (Ollama)
# --------------------------------------------------------------------------- #
_SYSTEM = (
    "You are a viral short-form video editor (TikTok / Reels / YouTube Shorts). "
    "From a timestamped transcript you find the moments most likely to hook a "
    "viewer in the first 2 seconds and hold them to the end. Judge each candidate "
    "on: strong hook, emotional peak, bold opinion, surprising revelation, "
    "conflict/tension, quotable one-liner, or a satisfying payoff. Avoid filler, "
    "intros, and rambling. Each clip must be self-contained and make sense alone."
)

_INSTRUCTION = """From the transcript below, pick the {n} BEST short-clip moments.

Rules:
- Each clip is {lo:.0f}-{hi:.0f} seconds long.
- start/end MUST be timestamps copied from the transcript lines.
- Clips must NOT overlap. Order them best-first.
- score is 0-100 (how viral/engaging). hook is the punchy opening line a viewer
  sees. reason is one short sentence on why it works.

Answer with ONLY this JSON (no prose):
{{"clips":[{{"start":<sec>,"end":<sec>,"score":<int>,"hook":"<text>","reason":"<text>"}}]}}

TRANSCRIPT:
{transcript}"""


def _ollama_json(prompt: str, system: str, model_name: str, host: str) -> dict:
    """One non-streaming Ollama call, forced to return a JSON object."""
    body = json.dumps({
        "model": model_name,
        "prompt": prompt,
        "system": system,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_ctx": HL_NUM_CTX},
    }).encode()
    req = urllib.request.Request(f"{host}/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            payload = json.loads(resp.read())
    except urllib.error.URLError as e:
        fail(f"Cannot reach Ollama at {host} ({e}).\n"
             f"   Start it with `ollama serve` and `ollama pull {model_name}`.")
    try:
        return json.loads(payload.get("response", "{}"))
    except json.JSONDecodeError:
        return {}


def _windows(segments, window: float, max_chars: int = HL_WINDOW_CHARS):
    """Split the transcript into windows that fit the LLM context.

    A new window starts when the elapsed time exceeds ``window`` OR the running
    transcript length would exceed ``max_chars``. The char limit matters: a dense
    20-minute stretch can overflow num_ctx on its own, and an overflowed prompt
    makes the model return nothing.
    """
    if not segments:
        return []
    chunks, cur, base, chars = [], [], segments[0][0], 0
    for s, e, t in segments:
        line = len(t) + 16                       # text + approx timestamp markup
        if cur and (s - base > window or chars + line > max_chars):
            chunks.append(cur)
            cur, base, chars = [], s, 0
        cur.append((s, e, t))
        chars += line
    if cur:
        chunks.append(cur)
    return chunks


def score_highlights(segments, n: int, model_name: str = HL_MODEL,
                     host: str = HL_HOST) -> list[dict]:
    """Ask the local LLM for the best moments across the whole transcript."""
    chunks = _windows(segments, HL_WINDOW_SECONDS)
    per_chunk = n if len(chunks) == 1 else max(2, (n // len(chunks)) + 1)
    per_chunk = min(per_chunk, HL_PER_WINDOW_MAX)   # keep the prompt sane
    cands: list[dict] = []
    for i, chunk in enumerate(chunks, 1):
        step_progress("scoring", i / len(chunks))
        prompt = _INSTRUCTION.format(n=per_chunk, lo=HL_MIN_CLIP, hi=HL_MAX_CLIP,
                                     transcript=_transcript_block(chunk))
        data = _ollama_json(prompt, _SYSTEM, model_name, host)
        for c in data.get("clips", []):
            try:
                cands.append({"start": float(c["start"]), "end": float(c["end"]),
                              "score": int(c.get("score", 0)),
                              "hook": str(c.get("hook", "")).strip(),
                              "reason": str(c.get("reason", "")).strip()})
            except (KeyError, TypeError, ValueError):
                continue
    step_done("scoring")
    return cands


# --------------------------------------------------------------------------- #
#  Cleanup: validate, clamp, de-overlap, keep top-N
# --------------------------------------------------------------------------- #
def _clean(cands: list[dict], video_dur: float, n: int,
           min_score: float | None = None) -> list[dict]:
    """Clamp, de-overlap and keep moments.

    Count mode (min_score is None): keep the top-``n`` by score.
    Threshold mode (min_score set): keep EVERY non-overlapping moment scoring at
    least ``min_score``, capped at ``n`` so a long video can't run away.
    """
    good = []
    for c in cands:
        s, e = c["start"], c["end"]
        if not (0 <= s < e <= video_dur + 1):
            continue
        e = min(e, s + HL_MAX_CLIP)                  # clamp length
        if e - s < HL_MIN_CLIP:
            e = min(video_dur, s + HL_MIN_CLIP)
        c["start"], c["end"] = max(0.0, s - HL_PAD_BEFORE), e
        good.append(c)

    good.sort(key=lambda c: c["score"], reverse=True)
    picked: list[dict] = []
    for c in good:
        if min_score is not None and c["score"] < min_score:
            break                                     # sorted desc -> rest are too
        if any(c["start"] < p["end"] and p["start"] < c["end"] for p in picked):
            continue                                  # drop overlaps (keep higher score)
        picked.append(c)
        if len(picked) >= n:
            break
    picked.sort(key=lambda c: c["start"])             # chronological for output
    return picked


def select_highlights(model, video: Path, language, n: int, video_dur: float,
                      min_score: float | None = None,
                      model_name: str = HL_MODEL, host: str = HL_HOST) -> list[dict]:
    """Full selection: transcribe -> LLM score -> energy boost -> keep moments.

    ``n`` is the exact count in count mode, or the safety cap in threshold mode
    (when ``min_score`` is set, every non-overlapping moment >= min_score is kept).
    """
    segments = transcribe_segments(model, video, language)
    if not segments:
        fail("No speech found - --highlights needs a talking video "
             "(stream, interview, podcast). For football use --foot.")
    cands = score_highlights(segments, n, model_name, host)
    try:
        apply_energy_boost(video, cands)   # loud peaks the text can't show
    except Exception:
        pass                               # best-effort: never break selection
    picked = _clean(cands, video_dur, n, min_score)
    if not picked:
        # Distinguish "the model gave nothing" from "nothing cleared the bar".
        if cands and min_score is not None:
            best = max(c["score"] for c in cands)
            fail(f"No moment scored >= {min_score:.0f} (best was {best}). "
                 "Lower --min-score, or try a larger model / a different video.")
        fail("The local model returned no usable highlights. Try a larger model "
             f"(current: {model_name}) or a different video.")
    return picked
