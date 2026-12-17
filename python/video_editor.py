#!/usr/bin/env python3
"""Reproducible, review-oriented advertising video pipeline (Python 3.12).

All media stays local. Transcription may download an explicitly selected public
Whisper model on its first use. Source files are never modified.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MEDIA_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mts"}
THREADS = 4


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def slug(text):
    value = re.sub(r"[^A-Za-z0-9_-]+", "-", str(text)).strip("-")
    if not value or value in {".", ".."}:
        raise ValueError("Use an id/name containing letters or numbers.")
    return value


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def run_ffmpeg(arguments, *, check=True, cwd=None):
    command = [ffmpeg(), "-hide_banner", "-nostdin", "-filter_threads", str(THREADS),
               "-threads", str(THREADS), *map(str, arguments)]
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", cwd=cwd)
    if check and result.returncode:
        raise RuntimeError("FFmpeg failed:\n" + result.stderr[-6000:])
    return result


def resolve_source(root, value):
    path = Path(value)
    path = (root / path).resolve() if not path.is_absolute() else path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Media not found: {path}")
    return path


def relative(path, root):
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(Path(path).resolve())


def inputs(root, args):
    selected = [resolve_source(root, value) for value in args.paths]
    if args.all is not None:
        directory = (root / args.all).resolve()
        if not directory.is_dir():
            raise FileNotFoundError(f"Input folder not found: {directory}")
        selected.extend(sorted(p for p in directory.rglob("*")
                               if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS))
    selected = list(dict.fromkeys(selected))
    if not selected:
        raise ValueError("No videos found. Add files to raw/ or supply a media path.")
    return selected


def numeric(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return str(value)


def probe(path, *, include_hash=True):
    import av
    result = {"path": str(Path(path).resolve()), "bytes": Path(path).stat().st_size}
    with av.open(str(path)) as container:
        video = next(iter(container.streams.video), None)
        if video is None:
            raise ValueError(f"No video stream: {path}")
        codec = video.codec_context
        duration = float(container.duration / av.time_base) if container.duration else None
        if duration is None and video.duration is not None:
            duration = float(video.duration * video.time_base)
        if not duration or duration <= 0:
            raise ValueError(f"Cannot determine positive video duration: {path}")
        rotation = float(video.metadata.get("rotate", 0))
        result.update(duration=duration, width=codec.width, height=codec.height,
                      fps=float(video.average_rate) if video.average_rate else None,
                      video_codec=codec.name, pixel_format=codec.format.name if codec.format else None,
                      color_primaries=numeric(codec.color_primaries),
                      color_transfer=numeric(codec.color_trc),
                      color_space=numeric(codec.colorspace),
                      color_range=numeric(codec.color_range), rotation=rotation,
                      audio=[])
        for stream in container.streams.audio:
            audio = stream.codec_context
            result["audio"].append({"index": stream.index, "codec": audio.name,
                                    "sample_rate": audio.sample_rate,
                                    "channels": audio.layout.nb_channels if audio.layout else None,
                                    "layout": audio.layout.name if audio.layout else None})
    # Display-matrix rotation is not exposed uniformly by all PyAV versions.
    diagnostic = run_ffmpeg(["-i", path], check=False).stderr
    rotation_match = re.search(r"(?:displaymatrix: )?rotation of ([+-]?[\d.]+) degrees", diagnostic)
    if rotation_match:
        result["rotation"] = float(rotation_match.group(1))
    result["display_width"], result["display_height"] = result["width"], result["height"]
    if round(abs(result["rotation"]) / 90) % 2:
        result["display_width"], result["display_height"] = result["height"], result["width"]
    result["orientation"] = ("portrait" if result["display_height"] > result["display_width"]
                             else "landscape" if result["display_height"] < result["display_width"] else "square")
    result["hdr"] = result["color_transfer"] in {16, 18}
    if include_hash:
        result["sha256"] = checksum(path)
    return result


def tone_map_filter(metadata, correction=None):
    correction = correction or {}
    if not metadata.get("hdr"):
        return ""
    operator = correction.get("tonemap", "mobius")
    if operator not in {"mobius", "hable", "reinhard", "clip", "linear", "gamma"}:
        raise ValueError("Unsupported tone map operator.")
    npl, desat = float(correction.get("npl", 100)), float(correction.get("desat", 0))
    peak = float(correction.get("peak", 0))
    if not (1 <= npl <= 1000 and 0 <= desat <= 10 and 0 <= peak <= 100):
        raise ValueError("Invalid tone map settings.")
    mapped = (f"zscale=t=linear:npl={npl},format=gbrpf32le,zscale=p=bt709,"
              f"tonemap=tonemap={operator}:desat={desat}:peak={peak},"
              "zscale=t=bt709:m=bt709:r=tv:dither=error_diffusion,format=yuv420p,")
    if "gamma" in correction or "saturation" in correction or "contrast" in correction:
        gamma, sat, contrast = (float(correction.get(k, 1)) for k in ("gamma", "saturation", "contrast"))
        if not (.5 <= gamma <= 2 and .1 <= sat <= 2 and .5 <= contrast <= 2):
            raise ValueError("Invalid SDR grade settings.")
        mapped += f"eq=gamma={gamma}:saturation={sat}:contrast={contrast},"
    return mapped


def srt_time(seconds):
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, milliseconds = divmod(milliseconds, 3600000)
    minutes, milliseconds = divmod(milliseconds, 60000)
    whole, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02}:{minutes:02}:{whole:02},{milliseconds:03}"


def ass_time(seconds):
    centiseconds = max(0, int(round(float(seconds) * 100)))
    hours, centiseconds = divmod(centiseconds, 360000)
    minutes, centiseconds = divmod(centiseconds, 6000)
    whole, centiseconds = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02}:{whole:02}.{centiseconds:02}"


def write_srt(path, captions):
    Path(path).write_text("\n\n".join(
        f"{index}\n{srt_time(item['start'])} --> {srt_time(item['end'])}\n{item['text']}"
        for index, item in enumerate(captions, 1)) + ("\n" if captions else ""), encoding="utf-8")


def font_for_sheet(size=18):
    from PIL import ImageFont
    for font in ["C:/Windows/Fonts/arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if Path(font).is_file():
            return ImageFont.truetype(font, size)
    return ImageFont.load_default()


def contact_sheets(path, metadata, destination, interval=5.0, times=None, prefix="contact"):
    from PIL import Image, ImageDraw
    destination.mkdir(parents=True, exist_ok=True)
    if times is None:
        times = [round(i * interval, 3) for i in range(max(1, math.ceil(metadata["duration"] / interval)))]
    times = sorted(set(max(0.0, min(float(t), max(0.0, metadata["duration"] - .12))) for t in times))
    pages, per_page, columns, cell_w, cell_h = [], 24, 4, 320, 212
    with tempfile.TemporaryDirectory(prefix="frames-", dir=destination) as temporary:
        for page_start in range(0, len(times), per_page):
            page_times = times[page_start:page_start + per_page]
            sheet = Image.new("RGB", (columns * cell_w, math.ceil(len(page_times) / columns) * cell_h), "#171717")
            draw = ImageDraw.Draw(sheet)
            for index, timestamp in enumerate(page_times):
                frame_path = Path(temporary) / "frame.png"
                filters = tone_map_filter(metadata) + "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2:black"
                run_ffmpeg(["-y", "-ss", timestamp, "-i", path, "-frames:v", "1", "-an",
                            "-vf", filters, "-threads", THREADS, frame_path])
                if not frame_path.is_file():
                    raise RuntimeError(f"No decoded QA frame at {timestamp}s in {path}")
                x, y = index % columns * cell_w, index // columns * cell_h
                with Image.open(frame_path) as frame:
                    sheet.paste(frame.convert("RGB"), (x, y))
                draw.text((x + 8, y + 185), f"{srt_time(timestamp)}", fill="white", font=font_for_sheet())
                frame_path.unlink()
            output = destination / f"{prefix}-{page_start // per_page + 1:03}.jpg"
            sheet.save(output, quality=92)
            pages.append(str(output))
    return pages


def audio_analysis(path, destination, has_audio):
    if not has_audio:
        return {"has_audio": False, "limitation": "No audio stream; listening/transcription unavailable."}
    result = run_ffmpeg(["-i", path, "-vn", "-af", "silencedetect=n=-35dB:d=0.35,volumedetect",
                         "-threads", THREADS, "-f", "null", "-"])
    destination.write_text(result.stderr, encoding="utf-8")
    values = {"has_audio": True, "log": str(destination), "silence_threshold_db": -35,
              "silence_min_seconds": .35, "silences": []}
    for label in ["mean_volume", "max_volume"]:
        match = re.search(label + r":\s*(-?[\d.]+|inf|-inf) dB", result.stderr)
        values[label + "_db"] = float(match.group(1)) if match and "inf" not in match.group(1) else None
    silence_start = None
    for line in result.stderr.splitlines():
        start = re.search(r"silence_start:\s*([\d.]+)", line)
        end = re.search(r"silence_end:\s*([\d.]+).*silence_duration:\s*([\d.]+)", line)
        if start:
            silence_start = float(start.group(1))
        if end:
            values["silences"].append({"start": silence_start, "end": float(end.group(1)), "duration": float(end.group(2))})
            silence_start = None
    values["review_required"] = "Listen for intelligibility, clipping, noise and room echo. Metrics do not establish perceived quality."
    return values


def analyze(root, args):
    for path in inputs(root, args):
        metadata = probe(path)
        destination = root / "reports" / "analysis" / f"{slug(path.stem)}-{metadata['sha256'][:8]}"
        destination.mkdir(parents=True, exist_ok=True)
        metadata["contact_sheets"] = [relative(p, root) for p in contact_sheets(path, metadata, destination)]
        metadata["audio_analysis"] = audio_analysis(path, destination / "audio-analysis.log", bool(metadata["audio"]))
        metadata["analyzed_at"] = now()
        metadata["source"] = relative(path, root)
        metadata["content_review_required"] = ["Subject, likely audience, offer, claims, proof and CTA",
                                                "Strong openings and moments; repeats, mistakes and pauses",
                                                "Inspect visual action and listen before selecting cuts"]
        write_json(destination / "analysis.json", metadata)
        print(f"Analysis: {destination / 'analysis.json'}", flush=True)


def transcribe(root, args):
    from faster_whisper import WhisperModel
    sources = inputs(root, args)
    os.environ.setdefault("HF_HOME", str(root / "cache" / "huggingface"))
    model_input, locked_revision = args.model, None
    lock_path = root / "model-lock.json"
    if lock_path.exists():
        locked = json.loads(lock_path.read_text(encoding="utf-8-sig")).get(args.model)
        if locked:
            from huggingface_hub import snapshot_download
            locked_revision = locked["revision"]
            model_input = snapshot_download(repo_id=locked["repo_id"], revision=locked_revision,
                cache_dir=str(root / "cache" / "models"), allow_patterns=["config.json", "model.bin", "tokenizer.json", "vocabulary.*"])
    model = WhisperModel(model_input, device="cpu", compute_type="int8", cpu_threads=THREADS,
                         num_workers=1, download_root=str(root / "cache" / "models"))
    destination = root / "transcripts"
    destination.mkdir(parents=True, exist_ok=True)
    for path in sources:
        metadata = probe(path)
        if not metadata["audio"]:
            raise ValueError(f"Cannot transcribe video without an audio stream: {path}")
        base = destination / f"{slug(path.stem)}-{metadata['sha256'][:8]}"
        if base.with_suffix(".json").exists() and not args.overwrite:
            print(f"Preserved existing transcript: {base.with_suffix('.json')}", flush=True)
            continue
        segments, info = model.transcribe(str(path), language=args.language, beam_size=5,
                                          word_timestamps=True, vad_filter=True,
                                          vad_parameters={"min_silence_duration_ms": 400})
        records = []
        for segment in segments:
            record = {"start": segment.start, "end": segment.end, "text": segment.text.strip(),
                      "avg_logprob": segment.avg_logprob, "no_speech_prob": segment.no_speech_prob,
                      "words": [{"start": word.start, "end": word.end, "word": word.word,
                                 "probability": word.probability} for word in (segment.words or [])]}
            records.append(record)
            print(f"{path.name} {srt_time(segment.start)} {record['text']}", flush=True)
        base = destination / f"{slug(path.stem)}-{metadata['sha256'][:8]}"
        write_json(base.with_suffix(".json"), {"source": relative(path, root), "sha256": metadata["sha256"],
                   "model": args.model, "model_revision": locked_revision, "language": info.language, "language_probability": info.language_probability,
                   "created_at": now(), "review_status": "machine_transcript_unreviewed", "segments": records})
        write_srt(base.with_suffix(".srt"), records)
        print(f"Transcript: {base.with_suffix('.json')}", flush=True)


def clip_speed(clip):
    speed = float(clip.get("speed", 1))
    if not .5 <= speed <= 2:
        raise ValueError("Clip speed must be between 0.5 and 2.")
    return speed


def collect_captions(sequence, explicit=None):
    duration, remapped = 0.0, []
    for clip in sequence:
        start, end = float(clip["start"]), float(clip["end"])
        speed = clip_speed(clip)
        if start < 0 or end <= start:
            raise ValueError("Each clip must have 0 <= start < end.")
        for caption in clip.get("captions", []):
            a, b = max(start, float(caption["start"])), min(end, float(caption["end"]))
            if b > a and str(caption["text"]).strip():
                item = {"start": duration + (a - start) / speed, "end": duration + (b - start) / speed,
                        "text": str(caption["text"]).strip()}
                if caption.get("highlight"):
                    item["highlight"] = caption["highlight"]
                if "font_size" in caption:
                    item["font_size"] = caption["font_size"]
                remapped.append(item)
        duration += (end - start) / speed
    if explicit is not None:
        remapped = [{**c, "start": float(c["start"]), "end": float(c["end"]), "text": str(c["text"]).strip()}
                    for c in explicit if str(c["text"]).strip()]
    remapped.sort(key=lambda item: item["start"])
    previous_end = 0.0
    for caption in remapped:
        if not (0 <= caption["start"] < caption["end"] <= duration + .001):
            raise ValueError(f"Caption outside output timeline: {caption}")
        if caption["start"] < previous_end - .001:
            raise ValueError("Overlapping captions require editorial correction before rendering.")
        previous_end = caption["end"]
    return remapped, duration


def _rounded_rect_ass(w, h, r):
    k = int(round(r * 0.55228))
    return (
        f"m {r} 0 l {w-r} 0 "
        f"b {w-r+k} 0 {w} {r-k} {w} {r} "
        f"l {w} {h-r} "
        f"b {w} {h-r+k} {w-r+k} {h} {w-r} {h} "
        f"l {r} {h} "
        f"b {r-k} {h} 0 {h-r+k} 0 {h-r} "
        f"l 0 {r} "
        f"b 0 {r-k} {r-k} 0 {r} 0"
    )


def _write_modern_stacked_ass(path, captions, style, width, height, overlays=None):
    from PIL import ImageFont
    font = str(style.get("font", "Montserrat Bold")).replace(",", "").replace("\n", "")
    spacing = float(style.get("spacing", -1.0))
    scale_x = int(style.get("scale_x", 102))
    target_w = int(style.get("target_width", 500))
    min_fs = int(style.get("min_size", 36))
    max_fs = int(style.get("max_size", 58))
    bottom_y = height - int(style.get("margin_v", 78))
    cx = int(style.get("center_x", width // 2))
    gap = int(style.get("line_gap", 7))
    fade_ms = min(120, max(0, int(style.get("fade_ms", 45))))
    accent = str(style.get("accent", "#F03B42")).lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", accent):
        raise ValueError("Caption accent must be #RRGGBB.")
    accent_bgr = accent[4:6] + accent[2:4] + accent[:2]
    text_alpha = f"{min(255, max(0, int(style.get('text_alpha', 0x28)))):02X}"
    accent_alpha = f"{min(255, max(0, int(style.get('accent_alpha', 0x1E)))):02X}"
    cushion_alpha = f"{min(255, max(0, int(style.get('cushion_alpha', 0x2C)))):02X}"

    root_dir = Path(__file__).resolve().parent.parent
    font_file = root_dir / str(style.get("font_file", "assets/fonts/Montserrat-Bold.ttf"))
    font_cache = {}

    def measure_line(txt, fs):
        if font_file.is_file():
            if fs not in font_cache:
                font_cache[fs] = ImageFont.truetype(str(font_file), fs)
            bbox = font_cache[fs].getbbox(txt)
            raw_w = bbox[2] - bbox[0]
        else:
            raw_w = int(len(txt) * fs * 0.62)
        return max(1, int(round((raw_w + max(0, len(txt) - 1) * spacing) * (scale_x / 100.0))))

    def escape(txt):
        return txt.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\r", "")

    top_accents = set("ÁÀÂÃÉÊÍÓÔÕÚÜ")
    header = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Box,{font},50,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
        f"Style: Modern,{font},50,&H{text_alpha}FFFFFF,&H{text_alpha}FFFFFF,&H{text_alpha}FFFFFF,&H00000000,-1,0,0,0,{scale_x},100,{spacing},0,1,0,0,5,0,0,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for idx_cue, caption in enumerate(captions):
        plain = caption["text"].upper() if style.get("uppercase", True) else caption["text"]
        raw_lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
        if not raw_lines:
            continue
        if len(raw_lines) == 1:
            w50 = measure_line(raw_lines[0], 50)
            fs0 = max(min_fs, min(max_fs - 4, int(round(50 * min(target_w, max(320, w50)) / w50))))
            sizes = [fs0]
        else:
            sizes = [max(min_fs, min(max_fs, int(round(50 * target_w / measure_line(ln, 50))))) for ln in raw_lines]
            lo = min(sizes)
            max_allowed = int(round(lo * 1.34))
            sizes = [min(s, max_allowed) for s in sizes]
        widths = [measure_line(ln, fs) for ln, fs in zip(raw_lines, sizes)]
        heights = [int(round(fs * (0.76 if any(ch in top_accents for ch in ln) else 0.70))) for ln, fs in zip(raw_lines, sizes)]
        total_h = sum(heights) + gap * (len(raw_lines) - 1)
        y_top = bottom_y - total_h
        cy_block = y_top + total_h // 2
        max_w = max(widths)

        prev_end = captions[idx_cue - 1]["end"] if idx_cue > 0 else -10.0
        next_start = captions[idx_cue + 1]["start"] if idx_cue + 1 < len(captions) else 1e9
        f_in = fade_ms if (caption["start"] - prev_end) > 0.04 else 0
        f_out = fade_ms if (next_start - caption["end"]) > 0.04 else 0
        fad_tag = f"\\fad({f_in},{f_out})" if (f_in or f_out) else ""

        t_start, t_end = ass_time(caption["start"]), ass_time(caption["end"])
        pad_w, pad_h = max_w + 130, total_h + 66
        cushion = _rounded_rect_ass(pad_w, pad_h, 38)
        x0_box, y0_box = cx - pad_w // 2, cy_block - pad_h // 2
        events.append(
            f"Dialogue: 0,{t_start},{t_end},Box,,0,0,0,,"
            f"{{\\an7\\pos({x0_box},{y0_box})\\p1\\bord0\\shad0\\1c&H060709&\\1a&H{cushion_alpha}&\\blur26{fad_tag}}}{cushion}{{\\p0}}"
        )

        terms = [t for t in ( [caption.get("highlight")] if isinstance(caption.get("highlight"), str) else caption.get("highlight", []) ) if t]
        pattern = "(?:" + "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)) + ")[,.:;?!]*" if terms else ""

        y_cur = y_top
        for ln, fs, lh in zip(raw_lines, sizes, heights):
            cy = y_cur + lh // 2
            esc_plain = escape(ln)
            events.append(
                f"Dialogue: 1,{t_start},{t_end},Modern,,0,0,0,,"
                f"{{\\an5\\pos({cx},{cy+3})\\fs{fs}\\bord2.5\\blur4.5\\1c&H000000&\\1a&H38&\\3c&H000000&\\3a&H50&{fad_tag}}}{esc_plain}"
            )
            base_tag = f"\\1c&HFFFFFF&\\3c&HFFFFFF&\\1a&H{text_alpha}&\\3a&H{text_alpha}&"
            hi_tag = f"\\1c&H{accent_bgr}&\\3c&H{accent_bgr}&\\1a&H{accent_alpha}&\\3a&H{accent_alpha}&"
            rendered, cursor = "", 0
            if pattern:
                for m in re.finditer(pattern, ln, re.I):
                    if m.start() > cursor:
                        rendered += escape(ln[cursor:m.start()])
                    rendered += f"{{{hi_tag}}}" + escape(m.group()) + f"{{{base_tag}}}"
                    cursor = m.end()
            rendered += escape(ln[cursor:])
            events.append(
                f"Dialogue: 2,{t_start},{t_end},Modern,,0,0,0,,"
                f"{{\\an5\\pos({cx},{cy})\\fs{fs}\\bord0.55\\shad0{base_tag}{fad_tag}}}{rendered}"
            )
            y_cur += lh + gap

    for overlay in overlays or []:
        text = str(overlay["text"]).replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\r", "").replace("\n", "\\N")
        x, y = round(float(overlay.get("x", .5)) * width), round(float(overlay.get("y", .35)) * height)
        size = int(overlay.get("size", 64))
        color = str(overlay.get("color", "FFFFFF")).lstrip("#").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", color) or not (0 <= x <= width and 0 <= y <= height and 12 <= size <= 150):
            raise ValueError("Overlay expects #RRGGBB color, normalized x/y in [0, 1], and size 12-150.")
        bgr = color[4:6] + color[2:4] + color[:2]
        overrides = f"{{\\an5\\pos({x},{y})\\fs{size}\\c&H{bgr}&}}"
        events.append(f"Dialogue: 3,{ass_time(overlay['start'])},{ass_time(overlay['end'])},Modern,,0,0,0,,{overrides}{text}")
    Path(path).write_text(header + "\n".join(events) + "\n", encoding="utf-8-sig")


def write_ass(path, captions, style, width, height, overlays=None):
    if style.get("mode") == "modern_stacked":
        return _write_modern_stacked_ass(path, captions, style, width, height, overlays)
    font = str(style.get("font", "Arial")).replace(",", "").replace("\n", "")
    size = int(style.get("size", 58))
    margin_h, margin_v = int(style.get("margin_h", 100)), int(style.get("margin_v", 720))
    if not (12 <= size <= 150 and 0 <= margin_h < width / 2 and 0 <= margin_v < height):
        raise ValueError("Invalid caption font size or margins.")
    outline, shadow, spacing = (float(style.get(k, default)) for k, default in (("outline", 3), ("shadow", 0), ("spacing", 0)))
    if not (0 <= outline <= 8 and 0 <= shadow <= 8 and -3 <= spacing <= 4):
        raise ValueError("Invalid caption outline/shadow/spacing.")
    accent = str(style.get("accent", "#D9F99D")).lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", accent):
        raise ValueError("Caption accent must be #RRGGBB.")
    accent_bgr = accent[4:6] + accent[2:4] + accent[:2]
    header = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
              "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
              f"Style: Default,{font},{size},&H00FFFFFF,&H0000FFFF,&H00151515,&H70000000,-1,0,0,0,100,100,{spacing},0,1,{outline},{shadow},2,{margin_h},{margin_h},{margin_v},1\n\n"
              "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    def escape(text):
        return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\r", "").replace("\n", "\\N")
    for caption in captions:
        plain = caption["text"].upper() if style.get("uppercase", False) else caption["text"]
        terms = [t for t in ( [caption.get("highlight")] if isinstance(caption.get("highlight"), str) else caption.get("highlight", []) ) if t]
        pattern = "(?:" + "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)) + ")[,.:;?!]*" if terms else ""
        text, cursor = "", 0
        if pattern:
            for match in re.finditer(pattern, plain, re.I):
                text += escape(plain[cursor:match.start()]) + f"{{\\c&H{accent_bgr}&}}" + escape(match.group()) + "{\\c&HFFFFFF&}"
                cursor = match.end()
        text += escape(plain[cursor:])
        if "font_size" in caption:
            cue_size = int(caption["font_size"])
            if not 12 <= cue_size <= 150:
                raise ValueError("Caption font_size must be between 12 and 150.")
            text = f"{{\\fs{cue_size}}}" + text
        fade_ms = min(150, max(0, int(style.get("fade_ms", 0))))
        if fade_ms:
            text = f"{{\\fad({fade_ms},{fade_ms})}}" + text
        lines.append(f"Dialogue: 0,{ass_time(caption['start'])},{ass_time(caption['end'])},Default,,0,0,0,,{text}")
    for overlay in overlays or []:
        text = str(overlay["text"]).replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\r", "").replace("\n", "\\N")
        x, y = round(float(overlay.get("x", .5)) * width), round(float(overlay.get("y", .35)) * height)
        size = int(overlay.get("size", 64))
        color = str(overlay.get("color", "FFFFFF")).lstrip("#").upper()
        if not re.fullmatch(r"[0-9A-F]{6}", color) or not (0 <= x <= width and 0 <= y <= height and 12 <= size <= 150):
            raise ValueError("Overlay expects #RRGGBB color, normalized x/y in [0, 1], and size 12-150.")
        bgr = color[4:6] + color[2:4] + color[:2]
        overrides = f"{{\\an5\\pos({x},{y})\\fs{size}\\c&H{bgr}&}}"
        lines.append(f"Dialogue: 1,{ass_time(overlay['start'])},{ass_time(overlay['end'])},Default,,0,0,0,,{overrides}{text}")
    Path(path).write_text(header + "\n".join(lines) + "\n", encoding="utf-8-sig")


def clip_filter(clip, metadata, width, height, fps):
    fit = clip.get("fit", "cover")
    if fit not in {"cover", "contain", "safe"}:
        raise ValueError("fit must be cover, contain or safe.")
    cx, cy = float(clip.get("cx", .5)), float(clip.get("cy", .5))
    if not (0 <= cx <= 1 and 0 <= cy <= 1):
        raise ValueError("cx and cy must be in [0, 1].")
    if fit in {"cover", "safe"}:
        same_dims = (
            fit == "cover"
            and metadata.get("display_width") == width
            and metadata.get("display_height") == height
            and round(abs(float(metadata.get("rotation", 0)))) % 360 == 0
        )
        if same_dims:
            framing = "null"
        else:
            framing = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                       f"crop={width}:{height}:x='max(0,min(iw-ow,iw*{cx}-ow/2))':y='max(0,min(ih-oh,ih*{cy}-oh/2))'")
    else:
        framing = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
    if fit == "safe":
        factor = float(clip.get("safe_scale", .85))
        if not .5 <= factor <= 1:
            raise ValueError("safe_scale must be between .5 and 1.")
        inset_w, inset_h = round(width * factor / 2) * 2, round(height * factor / 2) * 2
        framing += (f",split[softbg][person];[softbg]scale=270:480,boxblur=12:2,scale={width}:{height},eq=brightness=-0.08[soft];"
                    f"[person]scale={inset_w}:{inset_h}[inset];[soft][inset]overlay=(W-w)/2:0")
    source_duration = float(clip["end"]) - float(clip["start"])
    return (tone_map_filter(metadata, clip.get("color")) + framing +
            f",trim=duration={source_duration},setsar=1,setpts=(PTS-STARTPTS)/{clip_speed(clip)},fps={fps},format=yuv420p")


def parse_loudness(log):
    for block in reversed(re.findall(r"\{[^{}]*\}", log, flags=re.S)):
        try:
            value = json.loads(block)
        except json.JSONDecodeError:
            continue
        if "input_i" in value:
            return value
    raise RuntimeError("FFmpeg did not return loudness measurements.")


def normalize_filter(input_args, audio, log_path):
    denoise = "afftdn=nf=-25," if audio.get("denoise", False) else ""
    if not audio.get("normalize", True):
        return denoise.rstrip(",") or "anull", None
    i, tp, lra = float(audio.get("target_i", -16)), float(audio.get("target_tp", -1.5)), float(audio.get("target_lra", 11))
    base = f"loudnorm=I={i}:TP={tp}:LRA={lra}"
    first = run_ffmpeg([*input_args, "-vn", "-af", denoise + base + ":print_format=json", "-threads", THREADS, "-f", "null", "-"])
    log_path.write_text(first.stderr, encoding="utf-8")
    measured = parse_loudness(first.stderr)
    if any(not math.isfinite(float(measured[key])) for key in ["input_i", "input_tp", "input_lra", "input_thresh", "target_offset"]):
        raise ValueError("Audio is silent or cannot be normalized; set audio.normalize=false only after reviewing it.")
    second = (f"{base}:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
              f"measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}:"
              f"offset={measured['target_offset']}:linear=true:print_format=json")
    return denoise + second, measured


def shared_linear_filter(measurements, audio):
    """One gain for every variant; unlike loudnorm, never switches to dynamics."""
    reference_i = float(measurements[0]["input_i"])
    peak = max(float(measured["input_tp"]) for measured in measurements)
    target_i, target_tp = float(audio.get("target_i", -16)), float(audio.get("target_tp", -1.5))
    # Reserve headroom for AAC true-peak changes; no limiter/compressor changes
    # the common body. A crest-heavy source can therefore finish below target I.
    headroom = .25
    desired_gain, peak_safe_gain = target_i - reference_i, target_tp - peak - headroom
    gain = min(desired_gain, peak_safe_gain)
    return f"volume={gain:.8f}dB:precision=double", {
        "mode": "shared_fixed_linear_gain", "gain_db": gain,
        "reference_variant": 0, "reference_input_i": reference_i,
        "max_input_tp_across_variants": peak, "aac_headroom_db": headroom,
        "target_i": target_i, "target_tp": target_tp,
        "peak_limited": gain < desired_gain,
        "note": "Identical linear gain for every variant; integrated LUFS may differ with hooks. No dynamic fallback."}


def format_name(width, height):
    divisor = math.gcd(width, height)
    return f"{width // divisor}x{height // divisor}"


def mp4_layout(path):
    """Inspect container layout without loading video payloads into memory."""
    top_level, edit_lists = [], []
    containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
    with Path(path).open("rb") as handle:
        file_size = Path(path).stat().st_size

        def walk(start, end, depth=0):
            offset = start
            while offset + 8 <= end:
                handle.seek(offset)
                size, kind = struct.unpack(">I4s", handle.read(8))
                header_size = 8
                if size == 1:
                    extended = handle.read(8)
                    if len(extended) != 8:
                        raise ValueError("Truncated MP4 extended atom header.")
                    size, header_size = struct.unpack(">Q", extended)[0], 16
                elif size == 0:
                    size = end - offset
                if size < header_size or offset + size > end:
                    raise ValueError("Invalid MP4 atom size.")
                if depth == 0:
                    top_level.append(kind.decode("ascii", errors="replace"))
                if kind == b"elst":
                    edit_lists.append(offset)
                if kind in containers:
                    walk(offset + header_size, offset + size, depth + 1)
                offset += size

        walk(0, file_size)
    faststart = "moov" in top_level and "mdat" in top_level and top_level.index("moov") < top_level.index("mdat")
    return {"top_level_atoms": top_level, "faststart": faststart, "edit_list_count": len(edit_lists)}


def render(root, args):
    plan_path = resolve_source(root, args.plan)
    plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    plan_id = slug(plan["id"])
    target = root / "edited" / "exports" / plan_id
    if target.exists():
        raise FileExistsError(f"Export revision already exists: {target}. Use a new plan id for a new revision.")
    formatting = plan.get("format", {})
    width, height, fps = int(formatting.get("width", 1080)), int(formatting.get("height", 1920)), float(formatting.get("fps", 60))
    if width < 64 or height < 64 or width % 2 or height % 2 or not 1 <= fps <= 60:
        raise ValueError("Output dimensions must be positive even values; fps must be 1-60.")
    if fps <= 30:
        raise ValueError("30 fps (or lower) is strictly prohibited in agentic-video-editor. Always export at 60 fps.")
    variants = plan.get("variants", [])
    if not variants:
        raise ValueError("Plan must include at least one variant.")
    names = [slug(variant["name"]) for variant in variants]
    if len(set(names)) != len(names):
        raise ValueError("Variant names must be unique after filename sanitization.")
    source_metadata, prepared = {}, []
    filters = run_ffmpeg(["-filters"]).stdout
    if "subtitles" not in filters:
        raise RuntimeError("FFmpeg must include the subtitles/libass filter.")
    for variant, name in zip(variants, names):
        sequence = variant.get("hook", []) + plan.get("body", [])
        if not sequence:
            raise ValueError(f"Empty edit sequence in variant {name}.")
        captions, duration = collect_captions(sequence, variant.get("captions"))
        overlays = variant.get("overlays", plan.get("overlays", []))
        for overlay in overlays:
            if not (0 <= float(overlay["start"]) < float(overlay["end"]) <= duration + .001):
                raise ValueError(f"Overlay outside output timeline: {overlay}")
        for clip in sequence:
            source = resolve_source(root, clip["source"])
            key = str(source)
            if key not in source_metadata:
                source_metadata[key] = probe(source)
            metadata = source_metadata[key]
            if float(clip["end"]) > metadata["duration"] + .05:
                raise ValueError(f"Clip end exceeds source duration: {clip}")
            if metadata["hdr"] and "zscale" not in filters:
                raise RuntimeError("HDR source requires an FFmpeg build with zscale and tonemap.")
            clip_filter(clip, metadata, width, height, fps)
        prepared.append((variant, name, sequence, captions, duration, overlays))
    target.mkdir(parents=True)
    write_json(target / "plan.json", plan)
    manifest = {"created_at": now(), "status": "rendering", "id": plan_id,
                "source_metadata": source_metadata, "variants": [],
                "human_review": "required: watch/listen full exports, verify claims, captions, framing, UI overlays and cuts"}
    write_json(target / "manifest.json", manifest)
    cache = {}
    audio_settings = plan.get("audio", {})
    shared_audio = bool(audio_settings.get("shared_normalization") and audio_settings.get("normalize", True))
    normalize_settings = dict(audio_settings)
    if shared_audio:
        # Denoise shared clips once, so a preceding hook cannot change the
        # filter's state when the common body begins.
        normalize_settings["denoise"] = False
    try:
        with tempfile.TemporaryDirectory(prefix="render-", dir=root / "edited") as temporary:
            temporary = Path(temporary)
            jobs = []
            for variant, name, sequence, captions, duration, overlays in prepared:
                segments, cursor, cuts = [], 0.0, []
                for clip in sequence:
                    key = json.dumps({k: v for k, v in clip.items() if k != "captions"}, sort_keys=True)
                    source_duration = float(clip["end"]) - float(clip["start"])
                    speed = clip_speed(clip)
                    clip_duration = source_duration / speed
                    if key not in cache:
                        source = resolve_source(root, clip["source"])
                        metadata = source_metadata[str(source)]
                        intermediate = temporary / f"clip-{len(cache):03}.mkv"
                        input_args = ["-ss", clip["start"], "-i", source]
                        audio_stream = "0:a:0"
                        if not metadata["audio"]:
                            input_args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                            audio_stream = "1:a:0"
                        clip_denoise = "afftdn=nf=-25," if shared_audio and audio_settings.get("denoise", False) else ""
                        compression = ("highpass=f=70,acompressor=threshold=0.0630957:ratio=3:attack=5:release=120:knee=4:makeup=1,"
                                       if audio_settings.get("compress", False) else "")
                        graph = (f"[0:v:0]{clip_filter(clip, metadata, width, height, fps)}[v];"
                                 f"[{audio_stream}]asetpts=PTS-STARTPTS,aresample=48000,atrim=duration={source_duration},"
                                 f"{clip_denoise}{compression}atempo={speed},apad,atrim=duration={clip_duration}[a]")
                        run_ffmpeg(["-n", *input_args, "-filter_complex_threads", THREADS, "-filter_complex", graph,
                                    "-map", "[v]", "-map", "[a]", "-map_metadata", "-1",
                                    "-c:v", "libx264", "-preset", "fast", "-crf", "8", "-tune", "grain", "-threads", THREADS,
                                    "-x264-params", "no-mbtree=1:aq-mode=3:aq-strength=1.0:chroma-qp-offset=-2:deblock=-2,-2:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                                    "-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000", "-t", clip_duration,
                                    "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                                    "-color_range", "tv", intermediate])
                        cache[key] = intermediate
                    segments.append(cache[key])
                    cursor += clip_duration
                    cuts.append(round(cursor, 4))
                concat = temporary / f"concat-{name}.txt"
                concat.write_text("\n".join("file '" + p.as_posix().replace("'", "'\\''") + "'" for p in segments) + "\n", encoding="utf-8")
                concat_args = ["-f", "concat", "-safe", "0", "-i", concat]
                base = target / f"{plan_id}_{name}_{format_name(width, height)}"
                af, measured = normalize_filter(concat_args, normalize_settings, base.with_suffix(".loudnorm-pass1.log"))
                jobs.append((name, sequence, captions, duration, overlays, cuts, concat_args, base, af, measured))
            common_filter = None
            if shared_audio:
                common_filter, manifest["shared_audio_normalization"] = shared_linear_filter([job[-1] for job in jobs], audio_settings)
                write_json(target / "manifest.json", manifest)
            for name, sequence, captions, duration, overlays, cuts, concat_args, base, af, measured in jobs:
                af = common_filter or af
                content_duration = duration
                hold = float(plan.get("ending", {}).get("hold", 0))
                if not 0 <= hold <= 2:
                    raise ValueError("Ending hold must be between 0 and 2 seconds.")
                duration += hold
                write_srt(base.with_suffix(".srt"), captions)
                write_ass(base.with_suffix(".ass"), captions, plan.get("captions_style", {}), width, height, overlays)
                # A safe relative file name avoids Windows drive/colon escaping in libass.
                shutil.copy2(base.with_suffix(".ass"), temporary / "captions.ass")
                subtitle_filter = "subtitles=filename=captions.ass"
                font_directory = plan.get("captions_style", {}).get("fonts_dir")
                if font_directory:
                    font_source = (root / font_directory).resolve()
                    if not font_source.is_dir():
                        raise FileNotFoundError(f"Fonts directory not found: {font_source}")
                    shutil.copytree(font_source, temporary / "fonts", dirs_exist_ok=True)
                    subtitle_filter += ":fontsdir=fonts"
                vf = subtitle_filter if captions or overlays else "null"
                if hold:
                    # Extend only after all source content; captions keep their
                    # speech timing and the fade cannot eat the final word.
                    vf = f"tpad=stop_mode=clone:stop_duration={hold}," + vf
                    af += f",apad=pad_dur={hold}"
                fade_out = float(plan.get("ending", {}).get("fade_out", 0))
                if fade_out:
                    if not 0 < fade_out <= min(1, duration):
                        raise ValueError("Ending fade must be >0 and <=1 second.")
                    vf += f",fade=t=out:st={duration-fade_out}:d={fade_out}"
                    af += f",afade=t=out:st={duration-fade_out}:d={fade_out}"
                output = base.with_suffix(".mp4")
                final_args = ["-n", *concat_args, "-vf", vf,
                              "-af", af, "-map", "0:v:0", "-map", "0:a:0", "-map_metadata", "-1",
                              "-c:v", "libx264", "-preset", "medium", "-crf", "12", "-tune", "grain", "-threads", THREADS,
                              "-x264-params", "no-mbtree=1:aq-mode=3:aq-strength=1.0:chroma-qp-offset=-2:deblock=-2,-2:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                              "-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
                              "-pix_fmt", "yuv420p", "-r", fps, "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
                              "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
                              "-movflags", "+faststart", "-use_editlist", "0", "-t", duration, output]
                rendered = run_ffmpeg(final_args, cwd=temporary)
                base.with_suffix(".render.log").write_text(rendered.stderr, encoding="utf-8")
                validation = validate_one(root, output, cuts=cuts[:-1], expected={"width": width, "height": height,
                                                                               "fps": fps, "duration": duration})
                manifest["variants"].append({"name": name, "file": relative(output, root), "captions": relative(base.with_suffix('.srt'), root),
                    "duration": duration, "content_duration": content_duration, "ending_hold": hold,
                    "cuts": cuts[:-1], "normalization_measurement": measured, "overlays": overlays,
                    "sequence": sequence, "technical_validation": validation["technical_status"],
                    "validation_report": validation["report_path"], "caption_review": "human_required"})
                write_json(target / "manifest.json", manifest)
                print(f"Export: {output}", flush=True)
        for source, metadata in source_metadata.items():
            if checksum(source) != metadata["sha256"]:
                raise RuntimeError(f"Source changed during rendering: {source}. Review the affected edit.")
        manifest["status"] = "technically_validated_human_review_required"
        write_json(target / "manifest.json", manifest)
    except Exception as error:
        manifest["status"] = "failed"
        manifest["error"] = str(error)
        write_json(target / "manifest.json", manifest)
        raise


def validate_one(root, path, cuts=None, expected=None):
    metadata = probe(path)
    destination = root / "reports" / "validation" / f"{slug(path.stem)}-{metadata['sha256'][:8]}"
    destination.mkdir(parents=True, exist_ok=True)
    decoded = run_ffmpeg(["-v", "error", "-xerror", "-i", path, "-map", "0:v:0", "-map", "0:a?",
                          "-threads", THREADS, "-f", "null", "-"], check=False)
    (destination / "full-decode.log").write_text(decoded.stderr, encoding="utf-8")
    failures = []
    layout = mp4_layout(path) if Path(path).suffix.lower() in {".mp4", ".mov", ".m4v"} else None
    if layout is None or not layout["faststart"]:
        failures.append("Expected an MP4 container with moov before mdat (faststart).")
    if layout and layout["edit_list_count"]:
        failures.append("MP4 contains edit lists; export with -use_editlist 0.")
    if decoded.returncode != 0 or decoded.stderr.strip():
        failures.append("Full-file decoding reported errors; inspect full-decode.log.")
    if metadata["video_codec"] != "h264" or metadata["pixel_format"] != "yuv420p":
        failures.append("Expected H.264 video with yuv420p pixel format.")
    if metadata["color_transfer"] != 1 or metadata["color_primaries"] != 1 or metadata["color_space"] != 1:
        failures.append("Expected SDR BT.709 output color signaling.")
    if not metadata["audio"]:
        failures.append("Missing audio stream.")
    else:
        audio = metadata["audio"][0]
        if audio["codec"] != "aac" or audio["sample_rate"] != 48000 or audio["channels"] != 2:
            failures.append("Expected AAC stereo audio at 48000 Hz.")
    if metadata["fps"] is None or metadata["fps"] <= 30.5:
        failures.append(f"30 fps output is strictly prohibited (measured {metadata['fps']} fps). Always export at 60 fps.")
    if expected:
        for dimension in ["width", "height"]:
            if metadata[dimension] != expected[dimension]:
                failures.append(f"Unexpected {dimension}: {metadata[dimension]}.")
        if abs(metadata["duration"] - expected["duration"]) > .15:
            failures.append("Output duration differs by more than 150 ms from the plan.")
        if metadata["fps"] is None or abs(metadata["fps"] - expected["fps"]) > .02:
            failures.append("Output frame rate differs from the plan.")
    loudness = None
    if metadata["audio"]:
        measured = run_ffmpeg(["-i", path, "-vn", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                               "-threads", THREADS, "-f", "null", "-"])
        (destination / "loudness.log").write_text(measured.stderr, encoding="utf-8")
        loudness = parse_loudness(measured.stderr)
        if float(loudness["input_tp"]) > 0:
            failures.append("Measured true peak exceeds 0 dBTP.")
    times = [0, .5, metadata["duration"] / 2, max(0, metadata["duration"] - .3)]
    for cut in cuts or []:
        times.extend([float(cut) - .12, float(cut), float(cut) + .12])
    sheets = contact_sheets(path, metadata, destination, times=times, prefix="qa")
    report = {"validated_at": now(), "file": relative(path, root), "metadata": metadata,
              "technical_status": "passed" if not failures else "failed", "failures": failures,
              "full_decode_exit_code": decoded.returncode, "loudness": loudness, "container_layout": layout,
              "qa_sheets": [relative(sheet, root) for sheet in sheets],
              "human_review_status": "required",
              "human_review_checklist": ["Play the complete export with sound", "Compare captions with speech and verify sync",
                    "Check beginnings, every cut and ending", "Inspect framing, HDR-to-SDR appearance and UI-safe placement",
                    "Confirm claims and CTA match the approved source and briefing"],
              "report_path": relative(destination / "validation.json", root)}
    write_json(destination / "validation.json", report)
    print(f"Validation ({report['technical_status']}): {destination / 'validation.json'}", flush=True)
    if failures:
        raise RuntimeError("Technical validation failed: " + "; ".join(failures))
    return report


def doctor(root, args):
    packages = {}
    for name in ["av", "faster-whisper", "Pillow", "imageio-ffmpeg", "PyYAML"]:
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = "MISSING"
    binary = ffmpeg()
    version = run_ffmpeg(["-version"]).stdout.splitlines()[0]
    filters = run_ffmpeg(["-filters"]).stdout
    encoders = run_ffmpeg(["-encoders"]).stdout
    capabilities = {name: name in filters for name in ["subtitles", "zscale", "tonemap", "loudnorm", "afftdn", "silencedetect"]}
    capabilities.update({name: name in encoders for name in ["libx264", "aac", "pcm_s16le"]})
    result = {"python": sys.version, "executable": sys.executable, "root": str(root), "packages": packages,
              "ffmpeg": binary, "ffmpeg_version": version, "capabilities": capabilities,
              "raw_videos": [relative(p, root) for p in (root / "raw").rglob("*") if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS],
              "network_note": "Transcription downloads the selected model on first use; media is processed locally."}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    write_json(root / "reports" / "environment.json", result)
    if "MISSING" in packages.values() or not all(capabilities.values()):
        raise RuntimeError("Environment is incomplete; inspect packages/capabilities above.")


def self_test():
    assert srt_time(59.9996) == "00:01:00,000"
    assert ass_time(59.996) == "0:01:00.00"
    seq = [{"start": 10, "end": 13, "captions": [{"start": 9, "end": 11, "text": "A"}]},
           {"start": 20, "end": 22, "captions": [{"start": 21, "end": 23, "text": "B"}]}]
    captions, duration = collect_captions(seq)
    assert duration == 5 and captions == [{"start": 0, "end": 1, "text": "A"}, {"start": 4, "end": 5, "text": "B"}]
    sped, sped_duration = collect_captions([{"start": 10, "end": 16, "speed": 1.2,
        "captions": [{"start": 11.2, "end": 12.4, "text": "Voz", "highlight": ["Voz"]}]}])
    assert abs(sped_duration - 5) < 1e-9
    assert abs(sped[0]["start"] - 1) < 1e-9 and abs(sped[0]["end"] - 2) < 1e-9
    assert sped[0]["highlight"] == ["Voz"]
    for bad in [[{"start": 0, "end": 6, "text": "outside"}],
                [{"start": 0, "end": 2, "text": "A"}, {"start": 1, "end": 3, "text": "B"}]]:
        try:
            collect_captions(seq, bad)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid caption sequence was accepted.")
    assert format_name(1080, 1920) == "9x16"
    fixed_filter, fixed = shared_linear_filter([{"input_i": "-20", "input_tp": "-7"},
                                                {"input_i": "-18", "input_tp": "-3"}], {})
    assert fixed["gain_db"] == 1.25 and fixed["peak_limited"] is True
    assert fixed_filter == "volume=1.25000000dB:precision=double"
    print("Self-test passed: timestamps, caption remapping/range/overlap, aspect naming, shared linear gain/peak ceiling.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("doctor", help="Check dependencies and FFmpeg capabilities")
    subcommands.add_parser("self-test", help="Run small invariant tests without processing media")
    for command in ["analyze", "transcribe", "validate"]:
        command_parser = subcommands.add_parser(command)
        command_parser.add_argument("paths", nargs="*")
        command_parser.add_argument("--all", nargs="?", const="raw", metavar="DIRECTORY", help="Select all videos below a folder (default: raw)")
        if command == "transcribe":
            command_parser.add_argument("--model", default="small")
            command_parser.add_argument("--language", default="en")
            command_parser.add_argument("--overwrite", action="store_true", help="Replace the existing machine transcript for this source hash; back up manual corrections first")
    render_parser = subcommands.add_parser("render", help="Render a new export revision from an editorial JSON plan")
    render_parser.add_argument("plan")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.command == "self-test":
            self_test()
        elif args.command == "validate":
            for path in inputs(root, args):
                validate_one(root, path)
        else:
            {"doctor": doctor, "analyze": analyze, "transcribe": transcribe, "render": render}[args.command](root, args)
    except (ValueError, RuntimeError, FileNotFoundError, FileExistsError, ImportError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
