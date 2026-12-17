---
name: agentic-video-editor
description: Orchestrate reproducible, local-first video editing and A/B ad variant rendering via JSON plans and FFmpeg.
---

# Agentic Video Editing Workflow

1. **Preflight (`doctor`)**:
   Verify Python packages (`faster-whisper`, `av`, `Pillow`, `imageio-ffmpeg`) and FFmpeg filters (`subtitles`, `zscale`, `tonemap`, `loudnorm`):
   `python python/video_editor.py doctor`

2. **Analyze Media (`analyze`)**:
   Generate contact sheets, rotation/HDR metadata, and silence/volume logs under `reports/analysis/`:
   `python python/video_editor.py analyze --all`

3. **Transcribe with Word Timestamps (`transcribe`)**:
   Run local `faster-whisper` with VAD filtering to generate `.json` (word-level timestamps) and `.srt` drafts under `transcripts/`:
   `python python/video_editor.py transcribe --all --model small --language en`

4. **Author Declarative `plan.json`**:
   Define `format` (`1080x1920`, `60fps`), `audio` (`shared_normalization: true` for consistent `-16 LUFS` loudness across hooks), `captions_style` (`modern_stacked` or `Default`), shared `body` clips, and A/B `variants`.

5. **Render & Validate (`render`)**:
   `render` automatically exports MP4 + SRT + ASS + `manifest.json`, runs full-decode checks, inspects MP4 `moov/mdat` faststart layout, measures true-peak loudness, and emits 3-panel QA contact sheets:
   `python python/video_editor.py render examples/sample-plan.json`

6. **Repurpose 16:9 to 9:16 (`render-vertical-framed.ts`)**:
   For horizontal YouTube/screen-recording clips, compose a crisp `1080x1920` vertical frame with Playwright + Chromium HUD and centered `1080x608` video slot:
   `npx tsx cli/render-vertical-framed.ts --input=raw/talk.mp4 --output=edited/short.mp4 --headline1="Stop guessing" --headline2="*Agentic* workflows"`
