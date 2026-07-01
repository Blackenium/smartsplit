"""Per-video / per-platform orchestration of the editor pipeline."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import ffmpeg
from ..config import (FOOT_MAX_CLIP, HL_MAX_CLIP, OUT_H, OUT_W, SILENCE_DB,
                      YOUTUBE_MAX_DURATION)
from ..console import fail
from .captions import write_ass, write_srt
from .football import (compute_action_track, detect_actions,
                       make_caption_relocator, split_by_segments)
from .highlights import select_highlights
from .reframe import burn_only, compute_face_track, reframe_and_burn
from .split import split_video
from .transcribe import transcribe


def load_model(model_name: str):
    """Load a faster-whisper model once (downloaded on first use)."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        fail("faster-whisper is not installed. Activate the venv then: "
             "pip install -r requirements.txt")
    print(f"\nLoading Whisper model '{model_name}' "
          "(the model is downloaded on first run)...")
    return WhisperModel(model_name, device="cpu", compute_type="int8")


def resolve_targets(platform: str, tiktok_dur: int, youtube_dur: int):
    """Return [(platform, max_duration), ...] for the requested platform(s),
    warning when the durations look off."""
    if tiktok_dur <= 60:
        print(f"Warning: TikTok duration {tiktok_dur}s <= 60s - TikTok targets clips > 60s.")
    if youtube_dur > YOUTUBE_MAX_DURATION:
        print(f"Warning: YouTube Shorts are <= {YOUTUBE_MAX_DURATION}s - capping "
              f"({youtube_dur}s -> {YOUTUBE_MAX_DURATION}s).")
        youtube_dur = YOUTUBE_MAX_DURATION

    targets = []
    if platform in ("tiktok", "both"):
        targets.append(("tiktok", tiktok_dur))
    if platform in ("youtube", "both"):
        targets.append(("youtube", youtube_dur))
    return targets


def _render_clip(model, clip: Path, out: Path, language, reframe: str,
                 duration: int, tmp: str):
    """Transcribe one raw clip and produce its final vertical/landscape file."""
    captions, _ = transcribe(model, clip, language)
    n = len(captions)

    if reframe == "none":
        srt = Path(tmp) / f"{clip.stem}.srt"
        if n:
            write_srt(captions, srt)
        burn_only(clip, srt if n else None, out, duration)
        return

    src_w, src_h, fps, fps_frac = ffmpeg.probe_video(clip)
    track = None
    if reframe == "track":
        track = compute_face_track(clip, src_w, src_h, fps)
        if track is None:
            print("   no face detected -> center crop")
    ass = Path(tmp) / f"{clip.stem}.ass"
    if n:
        write_ass(captions, ass)
    reframe_and_burn(clip, ass if n else None, out, track,
                     src_w, src_h, fps, fps_frac, reframe, duration)


def _cut_clip(video: Path, dst: Path, start: float, dur: float):
    """Accurate cut of one highlight window (re-encoded so the hook is precise)."""
    subprocess.run(
        [ffmpeg.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{dur:.3f}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-c:a", "aac", str(dst)], check=True)


def process_highlights(model, video: Path, base_out: Path, language, reframe: str,
                       n: int, keep_clips: bool, min_score: float | None = None) -> Path:
    """--highlights N: keep the N most engaging moments (local LLM scoring), or with
    a min_score, every non-overlapping moment scoring at least that (capped at n).

    Output: base_out/highlights/<title>_NN.mp4, best moments in chronological order.
    """
    video_dur = ffmpeg.video_duration(video)
    goal = (f"every moment scoring >= {min_score:.0f}" if min_score is not None
            else f"the top {n} moments")
    print(f"\n[highlights] transcribing + scoring {video_dur:.0f}s for {goal} ...")
    picks = select_highlights(model, video, language, n, video_dur, min_score)

    final_dir = base_out / "highlights"
    final_dir.mkdir(parents=True, exist_ok=True)
    clips_dir = base_out / ".clips_highlights"
    clips_dir.mkdir(parents=True, exist_ok=True)
    pad = max(2, len(str(len(picks))))

    print(f"[highlights] {len(picks)} clip(s)  ->  {final_dir}/")
    ok, skipped = 0, 0
    with tempfile.TemporaryDirectory() as tmp:
        for idx, c in enumerate(picks, 1):
            out = final_dir / f"{video.stem}_{idx:0{pad}d}.mp4"
            dur = c["end"] - c["start"]
            extra = f", llm {c['llm_score']}, energy {c['energy']}" \
                if "energy" in c else ""
            print(f"[{idx}/{len(picks)}] {out.name}  "
                  f"({c['start']:.0f}-{c['end']:.0f}s, score {c['score']}{extra})")
            if c.get("hook"):
                print(f"   hook: {c['hook']}")
            try:
                raw = clips_dir / f"hl_{idx:0{pad}d}.mp4"
                _cut_clip(video, raw, c["start"], dur)
                _render_clip(model, raw, out, language, reframe, HL_MAX_CLIP, tmp)
            except Exception as e:
                skipped += 1
                detail = str(e).splitlines()[0][:120] if str(e).strip() else type(e).__name__
                print(f"   clip skipped ({detail})")
                out.unlink(missing_ok=True)
                continue
            print(f"   -> {out.name}")
            ok += 1

    if not keep_clips:
        shutil.rmtree(clips_dir, ignore_errors=True)
    print(f"\nDone -> {base_out.name}/")
    line = f"   - highlights: {ok}/{len(picks)} clip(s)"
    if skipped:
        line += f"  ({skipped} skipped)"
    print(line)
    return base_out


def process_platform(model, video: Path, platform: str, duration: int,
                     base_out: Path, language, reframe: str, limit, start: float,
                     keep_clips: bool, skip_silent: bool = False) -> tuple[int, int, int]:
    """Split the video to the platform's length and generate the final clips.

    Output: base_out/<platform>/<title>_NN.mp4 (title = source file name).
    Returns (succeeded, skipped, total).
    """
    stem = video.stem
    final_dir = base_out / platform
    final_dir.mkdir(parents=True, exist_ok=True)
    clips_dir = base_out / f".clips_{platform}"

    print(f"\n[{platform}] clips of <= {duration}s  ->  {final_dir}/")
    clips = split_video(video, clips_dir, duration, limit, start)
    pad = max(2, len(str(len(clips))))   # zero-padded index: _01, _02 ... (or _001 if >99)

    ok, skipped = 0, 0
    with tempfile.TemporaryDirectory() as tmp:
        for idx, clip in enumerate(clips, 1):
            out = final_dir / f"{stem}_{idx:0{pad}d}.mp4"
            print(f"[{idx}/{len(clips)}] {out.name}")
            if skip_silent:
                peak = ffmpeg.max_volume(clip)
                if peak <= SILENCE_DB:
                    skipped += 1
                    print(f"   silent clip skipped (peak {peak:.0f} dB)")
                    continue
            try:
                _render_clip(model, clip, out, language, reframe, duration, tmp)
            except Exception as e:
                # A corrupt/unreadable clip must NOT abort the whole video.
                skipped += 1
                detail = str(e).splitlines()[0][:120] if str(e).strip() else type(e).__name__
                print(f"   clip skipped ({detail})")
                out.unlink(missing_ok=True)
                continue
            print(f"   -> {out.name}")
            ok += 1

    if not keep_clips:
        shutil.rmtree(clips_dir, ignore_errors=True)
    return ok, skipped, len(clips)


def _render_action(clip: Path, out: Path, reframe: str, move_caption: bool):
    """Football mode: produce one action clip, no subtitles. The crop follows the
    on-pitch action (reframe='track') or stays centred / original aspect, and the
    goal caption is relocated to the top when move_caption is set."""
    if reframe == "none":
        burn_only(clip, None, out, FOOT_MAX_CLIP)        # keep landscape, no subs
        return
    src_w, src_h, fps, fps_frac = ffmpeg.probe_video(clip)
    track = compute_action_track(clip, src_w, src_h, fps) if reframe == "track" else None
    post = make_caption_relocator(src_w, src_h) if move_caption else None
    reframe_and_burn(clip, None, out, track,
                     src_w, src_h, fps, fps_frac, reframe, FOOT_MAX_CLIP, post)


def process_football(video: Path, base_out: Path, reframe: str,
                     limit, start: float, keep_clips: bool) -> Path:
    """--foot: cut the match action-by-action and keep the play in view, no subs.

    Output: base_out/foot/<title>_NN.mp4 (one file per detected action).
    """
    total = ffmpeg.video_duration(video)
    if start >= total:
        fail(f"--start {start:.0f}s is past the end of the video ({total:.0f}s).")
    avail = total - start
    read_dur = min(avail, limit * FOOT_MAX_CLIP) if limit else None
    window = read_dur or avail

    print(f"\n[foot] detecting actions over {window:.0f}s ...")
    segments, move_caption = detect_actions(video, window, start=start, read_dur=read_dur)
    if limit:
        segments = segments[:limit]

    final_dir = base_out / "foot"
    final_dir.mkdir(parents=True, exist_ok=True)
    clips_dir = base_out / ".clips_foot"
    clips = split_by_segments(video, clips_dir, segments, start)[:len(segments)]
    pad = max(2, len(str(len(clips))))

    print(f"[foot] {len(clips)} action(s)  ->  {final_dir}/")
    ok, skipped = 0, 0
    for idx, clip in enumerate(clips, 1):
        out = final_dir / f"{video.stem}_{idx:0{pad}d}.mp4"
        print(f"[{idx}/{len(clips)}] {out.name}")
        try:
            _render_action(clip, out, reframe, move_caption)
        except Exception as e:
            skipped += 1
            detail = str(e).splitlines()[0][:120] if str(e).strip() else type(e).__name__
            print(f"   clip skipped ({detail})")
            out.unlink(missing_ok=True)
            continue
        print(f"   -> {out.name}")
        ok += 1

    if not keep_clips:
        shutil.rmtree(clips_dir, ignore_errors=True)
    print(f"\nDone -> {base_out.name}/")
    line = f"   - foot    : {ok}/{len(clips)} clip(s)"
    if skipped:
        line += f"  ({skipped} skipped)"
    print(line)
    if keep_clips:
        print("   (raw clips kept in .clips_foot/)")
    return base_out


def process_video(model, video: Path, targets, language, reframe: str,
                  limit, start: float, out_dir, keep_clips: bool,
                  skip_silent: bool = False, foot: bool = False,
                  highlights: int = 0, min_score: float | None = None) -> Path:
    """Run the editor over one source video for every target platform.

    Prints the per-video header and summary. Returns the output directory.
    """
    stem = video.stem
    base_out = out_dir if out_dir else video.parent / f"{stem}_final"
    base_out.mkdir(parents=True, exist_ok=True)

    if foot:
        print(f"\nInput  : {video.name}")
        print(f"Output : {base_out}/")
        print("Mode   : football (action-by-action, no subtitles)")
        print(f"Reframe: {reframe} ({OUT_W}x{OUT_H})"
              + (f"  -  quick test ({limit} action(s))" if limit else ""))
        return process_football(video, base_out, reframe, limit, start, keep_clips)

    if highlights:
        sel = (f"score >= {min_score:.0f}, up to {highlights}"
               if min_score is not None else f"top {highlights}")
        print(f"\nInput  : {video.name}")
        print(f"Output : {base_out}/")
        print(f"Mode   : smart highlights ({sel}, local LLM scoring)")
        print(f"Reframe: {reframe} ({OUT_W}x{OUT_H})")
        return process_highlights(model, video, base_out, language, reframe,
                                  highlights, keep_clips, min_score)

    print(f"\nInput  : {video.name}")
    print(f"Output : {base_out}/")
    if not ffmpeg.has_audio(video):
        print("WARNING: this source has no audio track -> the clips will be SILENT "
              "(if it was downloaded, the audio stream was probably not fetched).")
    print("Targets: " + " | ".join(f"{p} (<= {d}s)" for p, d in targets))
    print(f"Reframe: {reframe} ({OUT_W}x{OUT_H})"
          + (f"  -  quick test ({limit} clip(s))" if limit else ""))

    summary = []
    for platform, dur in targets:
        ok, skipped, total = process_platform(
            model, video, platform, dur, base_out, language, reframe, limit, start,
            keep_clips, skip_silent)
        summary.append((platform, ok, skipped, total))

    print(f"\nDone -> {base_out.name}/")
    for platform, ok, skipped, total in summary:
        line = f"   - {platform:<8}: {ok}/{total} clip(s)"
        if skipped:
            line += f"  ({skipped} skipped)"
        print(line)
    if keep_clips:
        print("   (raw clips kept in .clips_<platform>/)")
    return base_out
