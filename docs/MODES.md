# Clip-selection modes: `--foot` and `--highlights`

By default `split` cuts a whole video into evenly-sized clips. Two optional modes
change **what** gets cut and **which** moments are kept. Both are plain flags on
the `split` command (and on `download --process`), so everything else — face
tracking, subtitles, the web UI — keeps working unchanged.

| Mode | Use it for | What it does | Subtitles |
|------|-----------|--------------|-----------|
| *(default)* | any video | evenly-sized clips back to back | yes (karaoke) |
| `--foot` | football montages / matches | one clip per **action** (goal), play kept in view | no |
| `--highlights N` | talks, streams, podcasts | only the **N most engaging** moments | yes (karaoke) |

`--foot` and `--highlights` are mutually exclusive — pick one.

---

## `--foot` — football mode

Turns a football montage or match into one vertical clip **per action**, with no
commentary subtitles, and keeps the play centred in the 9:16 crop.

```bash
python3 -m smartsplit split match.mp4 --foot
```

**How the cuts are chosen**

1. **Caption-driven (preferred).** Montages show a lower-third caption naming each
   goal (e.g. `Pogba vs Russie - 2018`). When that text changes, it is a new
   action → one clip per goal. The caption band is then **moved to the top** of
   the vertical clip and erased from the bottom.
2. **Scene-driven (fallback).** If no caption band is found (a live match), it
   falls back to broadcast camera cuts.

The mode is picked automatically and printed at the start:

```
[foot] caption band found (52 actions, text on 99% of frames) -> cutting on caption changes
```

**What it produces** — `…_final/foot/<title>_NN.mp4`, one file per action, 9:16,
no subtitles. The crop follows on-pitch motion (players + ball), not a face, so
**no Whisper model and no face model are needed**.

**Tuning** (in `smartsplit/config.py`)

| Constant | Default | Effect |
|----------|---------|--------|
| `FOOT_CAPTION_CHANGE` | `0.03` | sensitivity to a caption change — lower = more clips |
| `FOOT_CAPTION_TOP_MARGIN` | `40` | where the caption band sits at the top (px) |
| `FOOT_MIN_CLIP` / `FOOT_MAX_CLIP` | `1.5` / `60` | shortest / longest action (s) |
| `FOOT_SCENE_THRESHOLD` | `0.35` | scene-cut threshold used in the fallback |

> The caption detector is tuned to montages with a **white** lower-third caption
> on a dark band. A differently-styled banner may need the `FOOT_CAPTION_*`
> values adjusted; without a usable caption the fallback still produces clips.

---

## `--highlights N` — smart highlights (local LLM)

Instead of cutting the whole video, keep only the **N most engaging moments** —
the parts most likely to hook a viewer. Best for **talking** content (talks,
interviews, streams, podcasts).

```bash
python3 -m smartsplit split talk.mp4 --highlights 8
python3 -m smartsplit split talk.mp4 --highlights      # default 8
```

**Keep all good moments, not a fixed count** — use `--min-score S` to keep *every*
moment whose final (blended) score is at least `S`, instead of the top-N. A quiet
video yields a few clips, a great one yields many:

```bash
python3 -m smartsplit split talk.mp4 --min-score 75    # all clips scoring >= 75
python3 -m smartsplit split talk.mp4 --min-score       # default threshold 75
python3 -m smartsplit split talk.mp4 --highlights 10 --min-score 75   # >=75, max 10
```

`--min-score` implies highlights mode. On its own it keeps up to `HL_MAX_KEEP`
(30) clips; combine it with `--highlights N` to also cap the count at `N`.

**How it works**

1. Transcribe the whole video locally (faster-whisper).
2. A **local LLM (Ollama)** scores the transcript on a virality framework: hook,
   emotional peak, bold opinion, revelation, conflict, quotable line, payoff.
3. An **audio-energy boost** re-ranks the candidates: the LLM only reads the
   *words*, so it misses moments that are viral but not textual — a burst of
   laughter, applause, a crowd reaction, a voice suddenly raised. The loudness
   envelope of the whole video is measured locally and blended into each score
   (`score = llm × 0.75 + energy × 0.25` by default).
4. Keep the top-N non-overlapping moments (clamped to 15–60s), each rendered with
   the usual face tracking + karaoke subtitles.

Everything runs on your machine — **no data leaves the computer**. Each clip
prints its blended score (with the LLM and energy parts) and opening hook:

```
[2/8] talk_02.mp4  (612-639s, score 88, llm 84, energy 99)
   hook: La plus grosse erreur que j'ai faite m'a coûté 40 000 euros en une nuit.
```

> The energy boost is **best-effort**: a source with no audio track (or a build
> of ffmpeg that can't decode it) simply falls back to LLM-only ranking, and the
> `llm`/`energy` parts are omitted from the log line. Set `HL_ENERGY_WEIGHT = 0`
> to turn it off entirely.

**What it produces** — `…_final/highlights/<title>_NN.mp4`, the best moments in
chronological order.

### Setup (one time)

`--highlights` needs a running Ollama server with a model pulled:

```bash
brew install ollama          # macOS (or see https://ollama.com/download)
ollama serve                 # leave running (or: brew services start ollama)
ollama pull qwen2.5:7b       # ~4.7 GB, the default model
```

If Ollama is not reachable the command fails fast with the exact commands to run.

**Tuning** (in `smartsplit/config.py`)

| Constant | Default | Effect |
|----------|---------|--------|
| `HL_MODEL` | `qwen2.5:7b` | Ollama model used for scoring |
| `HL_DEFAULT_N` | `8` | clips kept when `N` is omitted |
| `HL_MIN_CLIP` / `HL_MAX_CLIP` | `15` / `60` | shortest / longest highlight (s) |
| `HL_HOST` | `http://localhost:11434` | Ollama server URL |
| `HL_ENERGY_WEIGHT` | `0.25` | loudness weight in the blended score (`0` disables) |
| `HL_ENERGY_WINDOW` | `0.5` | loudness measured per this many seconds |
| `HL_MIN_SCORE` | `75` | default threshold used by a bare `--min-score` |
| `HL_MAX_KEEP` | `30` | hard cap on clips kept in threshold mode |

> **Quality vs. cost.** A 7B local model is good but not perfect (it can keep a
> filler line or miss a great quote). For better selection use a bigger local
> model (`ollama pull qwen2.5:14b`, then set `HL_MODEL`), at the cost of more RAM
> and time. A cloud model (e.g. the Claude API) would rank best but is not local.

---

## Notes

- Both modes also work through `download --process` (e.g.
  `download youtube <channel> --process --highlights 6`) and via the web UI.
- `--reframe center` / `--reframe none` work in both modes; `--reframe track`
  follows the action (`--foot`) or the face (`--highlights`).
- These modes change *clip selection*; the rendered output format (1080×1920,
  encoding) is identical to the default pipeline.
