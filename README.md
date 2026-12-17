# agentic-video-editor

![CI](https://img.shields.io/github/actions/workflow/status/lucascorrei4/agentic-video-editor/ci.yml?branch=main&label=CI)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python](https://img.shields.io/badge/Python-3.12-3776AB.svg)
![TypeScript](https://img.shields.io/badge/TypeScript-5.7-3178C6.svg)

**Local-first, JSON-driven video editing pipeline built for AI coding agents.**

Instead of relying on cloud video APIs or non-deterministic GUI timelines, `agentic-video-editor` separates **editorial decision-making (done by your AI agent)** from **deterministic execution and QA validation (done locally via Python, FFmpeg, faster-whisper, and Playwright)**.

## Key Features

- **Word-Level Local Transcription**: `faster-whisper` with VAD silence filtering and pinned Hugging Face `model-lock.json` revisions (no paid ASR APIs).
- **A/B Hook Variants in One `plan.json`**: Share a common `body` timeline while swapping opening `hook` clips and `overlays` across variants.
- **Shared Linear Loudness Normalization (`-16 LUFS`)**: Measures loudness across all variants and applies an identical peak-safe linear gain so the common body never shifts volume between A/B variants.
- **60fps Master Encoding + HDR-to-SDR Tone Mapping**: Enforces `yuv420p`, BT.709 signaling, `moov` faststart atom ordering, zero edit lists (`-use_editlist 0`), and `zscale` + `tonemap` for HDR phone footage.
- **Styled ASS Captions (`modern_stacked`)**: Translucent rounded cushion cards, drop shadows, word-level accent highlighting, and pitch-preserving `atempo` timestamp remapping.
- **Automated Technical QA**: Full-file decode verification, loudness measurement, and 3-panel contact sheets for visual inspection.
- **16:9-to-9:16 Split-Frame CLI**: `cli/render-vertical-framed.ts` renders a `1080x1920` Chromium/Inter HUD frame around horizontal `1080x608` clips for Shorts and Reels.

## Architecture

```mermaid
flowchart LR
  A["raw/*.mp4"] --> B["analyze (probe + contact sheets + silencedetect)"]
  A --> C["transcribe (faster-whisper word timestamps)"]
  B --> D["AI Agent writes plan.json"]
  C --> D
  D --> E["render (FFmpeg 60fps + -16 LUFS + ASS captions)"]
  E --> F["validate (full decode + mp4 faststart + QA sheets)"]
```

## Quickstart

### 1. Python Core Pipeline

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r python/requirements.txt

python python/video_editor.py doctor
python python/video_editor.py analyze --all
python python/video_editor.py transcribe --all --model small --language en
python python/video_editor.py render examples/sample-plan.json
```

### 2. 16:9-to-9:16 Vertical Framed CLI

```bash
npm install
npx tsx cli/render-vertical-framed.ts \
  --input=raw/demo.mp4 \
  --output=edited/demo-vertical.mp4 \
  --handle=yourhandle \
  --tag="AI & DEV" \
  --headline1="Your LLM ceiling is the" \
  --headline2="*environment*, not the model" \
  --cardTitle="Open Source Release" \
  --cardBadge="60 FPS" \
  --cardSubtitle="Playwright HUD + FFmpeg QA"
```

## Agent Skill

See [`skills/agentic-video-editor/SKILL.md`](skills/agentic-video-editor/SKILL.md) for a ready-to-use skill definition compatible with Claude Code, Cursor, and Codex.

## Testing

```bash
python -m unittest discover -s test
npm run typecheck
npm run build
```

## License

MIT License. Copyright (c) 2026 Lucas Correia.
