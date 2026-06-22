"""Football mode (--foot): cut a match video action-by-action and keep the play
in the 9:16 crop, without any subtitles.

Two ideas make this work without a heavy object-detection model:

  * detect_scene_cuts()  - a football broadcast cuts between camera angles at
    every new action (build-up, shot, replay, celebration). ffmpeg's scene
    detection finds those hard cuts, so one camera shot == one "action" clip.
  * compute_action_track() - the ball is tiny and fast, but the *motion* on the
    pitch (players + ball) clusters where the action is. We follow the
    horizontal centre of motion so the 9:16 crop stays on the play. This reuses
    the existing reframe code, which already pans the crop along a per-frame
    track.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import numpy as np

from .. import ffmpeg
from ..config import (FOOT_CAPTION_BAND_TOP, FOOT_CAPTION_BIN,
                      FOOT_CAPTION_CHANGE, FOOT_CAPTION_DETECT_TOP,
                      FOOT_CAPTION_MIN_GAP, FOOT_CAPTION_SAMPLE_FPS,
                      FOOT_CAPTION_TOP_MARGIN, FOOT_MAX_CLIP, FOOT_MIN_CLIP,
                      FOOT_SAMPLE_FPS, FOOT_SCENE_THRESHOLD, FOOT_SMOOTH_SECONDS,
                      OUT_H, OUT_W)
from ..console import step_done, step_progress
from .reframe import _moving_average

try:
    import cv2
except ImportError:                       # pragma: no cover - handled gracefully
    cv2 = None

_PTS_RE = re.compile(r"pts_time:([0-9.]+)")
_TRACK_WIDTH = 320                        # motion analysis is done downscaled (fast)


# --------------------------------------------------------------------------- #
#  Action detection (scene cuts -> segments)
# --------------------------------------------------------------------------- #
def _scene_timestamps(video: Path, threshold: float, start: float,
                      read_dur: float | None) -> list[float]:
    """Times (s, relative to `start`) where ffmpeg detects a hard camera cut."""
    cmd = [ffmpeg.FFMPEG, "-hide_banner", "-nostats"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(video)]
    if read_dur:
        cmd += ["-t", str(read_dur)]
    cmd += ["-an", "-sn",
            "-vf", f"scale={_TRACK_WIDTH}:-2,select='gt(scene,{threshold})',showinfo",
            "-f", "null", "-"]
    proc = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
    return sorted({float(m) for m in _PTS_RE.findall(proc.stderr)})


def detect_scene_cuts(video: Path, duration: float, start: float = 0.0,
                      read_dur: float | None = None,
                      threshold: float = FOOT_SCENE_THRESHOLD,
                      min_clip: float = FOOT_MIN_CLIP,
                      max_clip: float = FOOT_MAX_CLIP) -> list[tuple[float, float]]:
    """List of (start, end) action segments for a match video.

    `duration` is the length of the window being analysed (relative to `start`).
    Tiny segments (replay flashes) are merged into the previous action; very long
    continuous shots are hard-split so a clip never exceeds `max_clip` seconds.
    """
    cuts = _scene_timestamps(video, threshold, start, read_dur)
    bounds = [0.0] + [c for c in cuts if 0.0 < c < duration] + [duration]

    merged: list[tuple[float, float]] = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a < min_clip and merged:                  # fold flash into previous
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))

    segments: list[tuple[float, float]] = []
    for a, b in merged:
        while b - a > max_clip:
            segments.append((a, a + max_clip))
            a += max_clip
        segments.append((a, b))
    return segments


def split_by_segments(video: Path, clips_dir: Path,
                      segments: list[tuple[float, float]],
                      start: float = 0.0) -> list[Path]:
    """Cut the source into one file per action (stream copy, snaps to keyframes).

    Cut points are the segment ends; ffmpeg's segment muxer produces exactly
    len(segments) files (action_000.mp4, action_001.mp4, ...).
    """
    clips_dir.mkdir(parents=True, exist_ok=True)
    cut_pts = [b for _, b in segments[:-1]]
    pattern = str(clips_dir / "action_%03d.mp4")
    cmd = [ffmpeg.FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(video), "-map", "0", "-c", "copy",
            "-f", "segment", "-reset_timestamps", "1"]
    if cut_pts:
        cmd += ["-segment_times", ",".join(f"{t:.3f}" for t in cut_pts)]
    cmd += [pattern]
    proc = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        from ..console import fail
        fail("ffmpeg action split failed:\n" + proc.stderr)
    return sorted(clips_dir.glob("action_*.mp4"))


# --------------------------------------------------------------------------- #
#  Caption detection (the lower-third "Player vs Opponent - Year" band)
# --------------------------------------------------------------------------- #
def _caption_band(video: Path, start: float, read_dur: float | None,
                  fps: int = FOOT_CAPTION_SAMPLE_FPS, w: int = 256, h: int = 24):
    """Decode the bottom caption bar as a tiny grayscale stream (one frame per
    sample). Returns an (N, h, w) uint8 array."""
    top = FOOT_CAPTION_DETECT_TOP
    cmd = [ffmpeg.FFMPEG, "-hide_banner", "-loglevel", "error"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(video)]
    if read_dur:
        cmd += ["-t", str(read_dur)]
    cmd += ["-an", "-sn",
            "-vf", f"crop=iw:ih*{1 - top:.3f}:0:ih*{top:.3f},fps={fps},"
                   f"scale={w}:{h},format=gray",
            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    raw = subprocess.run(cmd, stdout=subprocess.PIPE).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w)


def detect_caption_changes(video: Path, start: float = 0.0,
                           read_dur: float | None = None):
    """Times (s, relative to `start`) where the lower-third caption text changes,
    plus the fraction of frames that actually carry a caption.

    A caption change flips many "white text" pixels at once; fades are debounced
    so each new caption yields a single boundary.
    """
    a = _caption_band(video, start, read_dur).astype(np.float32)
    if len(a) < 2:
        return [], 0.0
    white = (a > FOOT_CAPTION_BIN).astype(np.float32)
    ink = white.mean(axis=(1, 2))                     # how much text per frame
    present_ratio = float((ink > 0.008).mean())

    fps = FOOT_CAPTION_SAMPLE_FPS
    bounds: list[float] = []
    last = -1e9
    for i in range(1, len(white)):
        t = i / fps
        flipped = float(np.abs(white[i] - white[i - 1]).mean())
        present = ink[i] > 0.008 or ink[i - 1] > 0.008
        if flipped > FOOT_CAPTION_CHANGE and present and t - last > FOOT_CAPTION_MIN_GAP:
            bounds.append(round(t, 2))
            last = t
    return bounds, present_ratio


def detect_caption_cuts(video: Path, duration: float, start: float = 0.0,
                        read_dur: float | None = None,
                        min_clip: float = FOOT_MIN_CLIP,
                        max_clip: float = FOOT_MAX_CLIP):
    """Caption-change boundaries -> (start, end) action segments. Tiny fragments
    (intro fades) are merged; over-long stretches are hard-split."""
    bounds, _ = detect_caption_changes(video, start, read_dur)
    edges = [0.0] + [b for b in bounds if 0.0 < b < duration] + [duration]

    merged: list[tuple[float, float]] = []
    for a, b in zip(edges, edges[1:]):
        if b - a < min_clip and merged:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))

    segments: list[tuple[float, float]] = []
    for a, b in merged:
        while b - a > max_clip:
            segments.append((a, a + max_clip))
            a += max_clip
        segments.append((a, b))
    return segments


def detect_actions(video: Path, duration: float, start: float = 0.0,
                   read_dur: float | None = None) -> tuple[list, bool]:
    """Pick the best cut signal: the montage caption when present (reliable
    one-clip-per-goal), otherwise fall back to broadcast camera cuts.

    Returns (segments, used_caption).
    """
    bounds, ratio = detect_caption_changes(video, start, read_dur)
    if ratio > 0.30 and len(bounds) >= 5:
        print(f"[foot] caption band found ({len(bounds)+1} actions, "
              f"text on {ratio*100:.0f}% of frames) -> cutting on caption changes")
        return detect_caption_cuts(video, duration, start, read_dur), True
    print("[foot] no usable caption band -> cutting on camera/scene changes")
    return detect_scene_cuts(video, duration, start=start, read_dur=read_dur), False


def make_caption_relocator(src_w: int, src_h: int):
    """Build a frame_post hook that moves the bottom caption band to the top of
    the 1080x1920 output (and blacks out the original at the bottom).

    The caption spans the full source width, so it is taken from the source frame
    (not the narrow 9:16 crop, which would clip the text) and scaled to OUT_W.
    """
    if cv2 is None:
        return None
    y0 = int(round(src_h * FOOT_CAPTION_BAND_TOP))
    band_h = max(1, int(round((src_h - y0) * (OUT_W / src_w))))
    by0 = int(round(y0 * (OUT_H / src_h)))            # original band, output coords
    margin = FOOT_CAPTION_TOP_MARGIN

    def relocate(crop, frame):
        band = cv2.resize(frame[y0:src_h, :], (OUT_W, band_h),
                          interpolation=cv2.INTER_AREA)
        crop[by0:OUT_H, :] = 0                        # erase the caption at bottom
        crop[margin:margin + band_h, :] = band        # paste it at the top
        return crop

    return relocate


# --------------------------------------------------------------------------- #
#  Action tracking (follow the play in the 9:16 crop)
# --------------------------------------------------------------------------- #
def compute_action_track(clip: Path, src_w: int, src_h: int, fps: float):
    """Smoothed per-frame x-centre of on-pitch motion (players + ball), or None
    when OpenCV is unavailable / no motion is found (caller then centre-crops)."""
    if cv2 is None:
        return None
    step = max(1, int(round(fps / FOOT_SAMPLE_FPS)))
    det_w = min(_TRACK_WIDTH, src_w)
    scale = det_w / src_w
    det_h = max(1, int(round(src_h * scale)))
    cols = np.arange(det_w)

    cap = cv2.VideoCapture(str(clip))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    sample_idx: list[int] = []
    sample_cx: list[float] = []
    prev = None
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if i % step == 0:
            small = cv2.resize(frame, (det_w, det_h))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            if prev is not None:
                colmass = cv2.absdiff(gray, prev).sum(axis=0).astype(np.float64)
                if colmass.sum() > 0:
                    cx = float((cols * colmass).sum() / colmass.sum()) / scale
                    sample_idx.append(i)
                    sample_cx.append(cx)
            prev = gray
            step_progress("action analysis", i / total)
        i += 1
    cap.release()
    step_done("action analysis")

    if not sample_idx:
        return None
    track = np.interp(np.arange(i), sample_idx, sample_cx)
    return _moving_average(track, int(round(fps * FOOT_SMOOTH_SECONDS)))
