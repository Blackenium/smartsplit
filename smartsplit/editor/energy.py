"""Audio-energy boost for highlight selection.

The local LLM scores only the *words* of the transcript, so it cannot see the
moments that are viral but not textual: a burst of laughter, applause, a crowd
reaction, a voice suddenly raised. This module reads the loudness envelope of the
whole video (ffmpeg -> mono PCM, nothing leaves the machine) and lets
``select_highlights`` nudge each candidate's score up when it sits on a loud peak.

Everything here is best-effort: if there is no audio track, ffmpeg fails, or numpy
is unavailable, the envelope is ``None`` and highlight selection is unchanged.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .. import ffmpeg
from ..config import HL_ENERGY_RATE, HL_ENERGY_WEIGHT, HL_ENERGY_WINDOW

# Loudest a 16-bit sample can be; used to express RMS as dB below full scale.
_FULL_SCALE = 32768.0


# --------------------------------------------------------------------------- #
#  Loudness envelope (whole video, one value per HL_ENERGY_WINDOW seconds)
# --------------------------------------------------------------------------- #
def loudness_envelope(video: Path, rate: int = HL_ENERGY_RATE,
                      win: float = HL_ENERGY_WINDOW) -> list[float] | None:
    """dBFS loudness per ``win``-second window across the whole video.

    Window ``i`` covers ``[i*win, (i+1)*win)`` seconds. Returns ``None`` (so the
    caller skips the boost) when there is no audio, numpy is missing, or ffmpeg
    cannot decode the track. Memory stays bounded: the PCM stream is consumed in
    1 MiB chunks and reduced to one RMS value per window on the fly.
    """
    try:
        import numpy as np
    except ImportError:
        return None
    if not ffmpeg.has_audio(video):
        return None

    win_samples = max(1, int(rate * win))
    cmd = [ffmpeg.FFMPEG, "-hide_banner", "-loglevel", "error",
           "-i", str(video), "-map", "0:a:0?",
           "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError:
        return None

    env: list[float] = []
    leftover = np.empty(0, dtype=np.int16)
    try:
        while True:
            raw = proc.stdout.read(1 << 20)        # 1 MiB of int16 PCM
            if not raw:
                break
            samples = np.frombuffer(raw, dtype=np.int16)
            if leftover.size:
                samples = np.concatenate((leftover, samples))
            n_full = samples.size // win_samples
            if n_full:
                block = samples[:n_full * win_samples].astype(np.float32)
                block = block.reshape(n_full, win_samples)
                rms = np.sqrt(np.mean(block * block, axis=1))
                db = 20.0 * np.log10(np.maximum(rms, 1.0) / _FULL_SCALE)
                env.extend(float(x) for x in db)
                leftover = samples[n_full * win_samples:].copy()
            else:
                leftover = samples.copy()           # not a full window yet
    except Exception:
        return None                                 # decode hiccup -> no boost
    finally:
        if proc.stdout:
            proc.stdout.close()
        proc.wait()
    # A trailing partial window (< win seconds) is dropped on purpose.
    return env or None


def _clip_db(env: list[float], win: float, start: float, end: float):
    """Peak loudness of one candidate: the 90th-percentile window inside it.

    The 90th percentile (rather than the mean) catches a short burst of laughter
    or applause without letting a single outlier window dominate; the mean would
    dilute a 3-second reaction across a 60-second clip.
    """
    import numpy as np
    i0 = max(0, int(start / win))
    i1 = min(len(env), int(round(end / win)))
    if i1 <= i0:
        i1 = min(len(env), i0 + 1)
    seg = env[i0:i1]
    if not seg:
        return None
    return float(np.percentile(seg, 90))


# --------------------------------------------------------------------------- #
#  Fuse loudness into the LLM scores (in place)
# --------------------------------------------------------------------------- #
def apply_energy_boost(video: Path, cands: list[dict],
                       weight: float = HL_ENERGY_WEIGHT,
                       rate: int = HL_ENERGY_RATE,
                       win: float = HL_ENERGY_WINDOW) -> None:
    """Blend each candidate's LLM score with how loud its peak is vs the video.

    ``score`` becomes ``llm * (1 - weight) + energy * weight`` (both 0-100), and
    the originals are kept on the dict as ``llm_score`` and ``energy`` for the
    log line. Candidates are mutated in place. A no-op when there is no usable
    audio, so highlight selection degrades gracefully to LLM-only ranking.
    """
    if not cands or weight <= 0:
        return
    env = loudness_envelope(video, rate, win)
    if not env:
        return

    import numpy as np
    arr = np.asarray(env, dtype=np.float32)
    for c in cands:
        loud = _clip_db(env, win, c["start"], c["end"])
        if loud is None:
            continue
        pct = float((arr < loud).mean())            # 0-1 loudness vs whole video
        energy = int(round(pct * 100))
        llm = int(c.get("score", 0))
        c["llm_score"] = llm
        c["energy"] = energy
        c["score"] = int(round(llm * (1.0 - weight) + energy * weight))
