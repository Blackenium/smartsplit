"""Shared configuration constants for SmartSplit.

All tunables live here so the editor pipeline and the CLI read the same values.
"""

from __future__ import annotations

from pathlib import Path

# Project root (the repo directory that holds models/ and input_videos/).
ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TIKTOK_DURATION = 90    # TikTok clips: should be longer than 60s
YOUTUBE_MAX_DURATION = 59       # YouTube Shorts: platform limit (59s or less)
DEFAULT_MODEL = "base"          # tiny | base | small | medium | large-v3
DEFAULT_LANGUAGE = "fr"         # ISO code (e.g. "fr", "en") or "auto"

PLATFORMS = ("tiktok", "youtube")

# A clip whose loudest moment is below this is treated as silent (dead air,
# "starting soon" screens, DMCA-muted sections). Used by --skip-silent.
SILENCE_DB = -50.0

# Where downloaded source videos land by default.
DEFAULT_INPUT_DIR = ROOT / "input_videos"

OUT_W, OUT_H = 1080, 1920       # vertical 9:16
DET_WIDTH = 640                 # face-detection width (downscale = faster)
SAMPLE_FPS = 5                  # face detections per second
SMOOTH_SECONDS = 0.6            # smoothing window for the face path

YUNET_MODEL = ROOT / "models" / "face_detection_yunet_2023mar.onnx"

# Vertical subtitles: karaoke ASS (the spoken word turns red), rendered on an
# explicit 1080x1920 canvas, so font size and margins are in output pixels.
ASS_FONT = "Arial"
ASS_FONTSIZE = 74           # font size on a PlayResY=1920 canvas
ASS_OUTLINE = 3             # black outline thickness
ASS_MARGIN_LR = 90          # left/right margins (px)
ASS_MARGIN_V = 350          # distance from the bottom (px)
HIGHLIGHT_COLOUR = "&H0000FF&"   # red - ASS \1c format is Blue,Green,Red
LANDSCAPE_STYLE = "FontName=Arial,FontSize=24,Outline=1,Shadow=0,MarginV=20"

# Football mode (--foot): cut a match action-by-action (broadcast camera cuts)
# and follow the on-pitch action in the 9:16 crop. No subtitles are burned.
FOOT_SCENE_THRESHOLD = 0.35   # ffmpeg scene score (0-1) that starts a new action
FOOT_MIN_CLIP = 1.5           # merge actions shorter than this (replay flashes)
FOOT_MAX_CLIP = 60.0          # hard-split an action longer than this (seconds)
FOOT_SAMPLE_FPS = 6           # motion samples per second for action tracking
FOOT_SMOOTH_SECONDS = 0.8     # smoothing window for the action path

# Montage caption detection (the black lower-third band naming each goal). When
# that text changes, it is a new action -> a far more reliable cut than camera
# changes. The same band is relocated to the top of the vertical clip.
FOOT_CAPTION_DETECT_TOP = 0.92  # analyse the bottom 8% (pure black bar + text)
FOOT_CAPTION_BAND_TOP = 0.90    # relocate the bottom 10% to the top (full text)
FOOT_CAPTION_BIN = 110          # gray level above which a pixel is "white text"
FOOT_CAPTION_CHANGE = 0.03      # fraction of band pixels that must flip = new text
FOOT_CAPTION_MIN_GAP = 3.0      # min seconds between two caption changes (debounce)
FOOT_CAPTION_SAMPLE_FPS = 4     # caption samples per second
FOOT_CAPTION_TOP_MARGIN = 40    # top margin (px) where the band is placed

# Subtitles are re-chunked into short captions so no more than two lines are
# ever shown on screen at once.
MAX_CAPTION_CHARS = 30      # max length of a caption (about two lines)
MAX_CAPTION_WORDS = 6
MAX_CAPTION_SECONDS = 3.5
LINE_MAX_CHARS = 15         # target length of a single line (two-line balancing)

# Smart highlights (--highlights N): a LOCAL LLM (Ollama) scores the transcript
# and we keep only the few most engaging moments. Nothing leaves the machine.
HL_HOST = "http://localhost:11434"   # Ollama server
HL_MODEL = "qwen2.5:7b"              # pulled with `ollama pull qwen2.5:7b`
HL_MIN_CLIP = 15.0                   # shortest highlight (seconds)
HL_MAX_CLIP = 60.0                   # longest highlight (seconds)
HL_PAD_BEFORE = 0.5                  # lead-in kept before the chosen start
HL_WINDOW_SECONDS = 1200.0           # transcript window per LLM call (~20 min)
HL_WINDOW_CHARS = 13000              # ...also split a window this many chars long,
                                     # so a dense transcript still fits HL_NUM_CTX
HL_NUM_CTX = 16384                   # Ollama context window (tokens). Must exceed
                                     # the transcript prompt or the model returns
                                     # nothing; a 20-min window needs ~10k tokens.
HL_DEFAULT_N = 8                     # highlights kept when N is not given

# Audio-energy boost: the text-only LLM cannot see laughter, applause or a voice
# suddenly raised, yet those are strong viral signals. Each candidate's LLM score
# is blended with how loud its peak is relative to the whole video, then the
# moments are re-ranked. Best-effort: skipped when the source has no audio.
HL_ENERGY_WEIGHT = 0.25              # 0 = LLM only, 1 = loudness only
HL_ENERGY_RATE = 8000                # mono samplerate used to measure loudness (Hz)
HL_ENERGY_WINDOW = 0.5               # loudness measured per this many seconds

# Threshold selection (--min-score S): keep EVERY non-overlapping moment whose
# final (blended) score is >= S, instead of a fixed count. HL_MAX_KEEP is a safety
# cap so a long video can't accidentally produce dozens of clips; HL_PER_WINDOW_MAX
# bounds how many candidates the LLM is asked for per transcript window.
HL_MIN_SCORE = 75.0                  # default threshold when --min-score is bare
HL_MAX_KEEP = 30                     # hard cap on clips kept in threshold mode
HL_PER_WINDOW_MAX = 15               # most candidates asked of the LLM per window

# Download quality. An anonymous download already gets the best resolution
# (yt-dlp uses the android_vr client, which serves up to 1080p/4K), so we do NOT
# use browser cookies by default: passing cookies makes yt-dlp switch to web/tv
# clients whose CDN URLs frequently return HTTP 403. Only set DOWNLOAD_BROWSER (or
# pass --browser) for videos that truly need a login (age-restricted, members-
# only). DOWNLOAD_MAX_HEIGHT caps the resolution (None = best available).
DOWNLOAD_BROWSER = None
DOWNLOAD_MAX_HEIGHT = None
