/**
 * Standalone CLI for rendering vertical 9:16 framed videos (1080x1920 @ 60fps)
 * with a centered 16:9 horizontal video slot (1080x608 at y=656..1264),
 * Chromium-rendered Inter HUD + proof card, and a 3-panel QA contact sheet.
 */
setTimeout(() => {
  console.error('Watchdog timeout reached (600s)');
  process.exit(124);
}, 600_000).unref();

import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdir, readFile, unlink } from 'node:fs/promises';
import { basename, dirname, extname, resolve } from 'node:path';
import { promisify } from 'node:util';
import { chromium } from 'playwright-core';

const execFileAsync = promisify(execFile);

interface CliOptions {
  input: string;
  output: string;
  handle: string;
  tag: string;
  avatar?: string;
  font?: string;
  accentColor: string;
  headline1: string;
  headline2: string;
  subcaption: string;
  cardTitle: string;
  cardBadge: string;
  cardSubtitle: string;
  cta: string;
  start?: number;
  end?: number;
  speed: number;
  crf: number;
  qaSheet?: string;
  keepFramePng: boolean;
}

function printHelp() {
  console.log(
    `
render-vertical-framed.ts - Convert 16:9 landscape video into 9:16 vertical framed MP4

Usage:
  npx tsx cli/render-vertical-framed.ts --input=<mp4> --output=<mp4> [options]

Required:
  --input=<path>          Source 16:9 horizontal MP4 video
  --output=<path>         Output 9:16 vertical MP4 path (1080x1920, 60fps)

Branding & Copy (zero em-dashes or en-dashes allowed):
  --handle=<str>          Account handle without @ (default: creator)
  --tag=<str>             Pill tag next to handle (default: AI & DEV)
  --avatar=<path>         Optional avatar image path (renders initials badge if omitted)
  --font=<path>           Optional local Inter TTF/WOFF2 font file path
  --accentColor=<hex>     Highlight color (default: #F472B6)
  --headline1=<str>       First headline line (wrap accent words in *asterisks*)
  --headline2=<str>       Second headline line (wrap accent words in *asterisks*)
  --subcaption=<str>      Subcaption below headline
  --cardTitle=<str>       Lower glass card main title
  --cardBadge=<str>       Lower glass card right emerald pill
  --cardSubtitle=<str>    Lower glass card second row
  --cta=<str>             Micro-CTA below glass card

Timing & Encoding:
  --start=<sec>           Start trim in seconds (optional)
  --end=<sec>             End trim in seconds in source timeline (optional)
  --speed=<float>         Playback speed 0.90..1.08 (default: 1.0)
  --crf=<int>             x264 CRF quality 12..24 (default: 18)
  --qaSheet=<path>        Output 3-panel QA contact sheet JPG (default: <output>-qa.jpg)
  --keepFramePng          Keep intermediate 1080x1920 frame PNG next to output
  --help                  Show this help
`.trim(),
  );
}

function parseArgs(argv: string[]): { help: boolean; opts: Partial<CliOptions> } {
  const map = new Map<string, string>();
  let help = false;
  let keepFramePng = false;

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') {
      help = true;
      continue;
    }
    if (arg === '--keepFramePng') {
      keepFramePng = true;
      continue;
    }
    if (!arg.startsWith('--')) continue;
    const eqIdx = arg.indexOf('=');
    if (eqIdx !== -1) {
      map.set(arg.slice(2, eqIdx), arg.slice(eqIdx + 1));
    } else if (i + 1 < argv.length && !argv[i + 1].startsWith('--')) {
      map.set(arg.slice(2), argv[++i]);
    }
  }

  return {
    help,
    opts: {
      input: map.get('input'),
      output: map.get('output'),
      handle: (map.get('handle') || 'creator').replace(/^@+/, ''),
      tag: map.get('tag') || 'AI & DEV',
      avatar: map.get('avatar'),
      font: map.get('font') || process.env.FONT_PATH,
      accentColor: map.get('accentColor') || '#F472B6',
      headline1: map.get('headline1') || 'Your LLM ceiling is the',
      headline2: map.get('headline2') || '*environment*, not the model',
      subcaption: map.get('subcaption') || '',
      cardTitle: map.get('cardTitle') || '',
      cardBadge: map.get('cardBadge') || '',
      cardSubtitle: map.get('cardSubtitle') || '',
      cta: map.get('cta') || '',
      start: map.has('start') ? Number(map.get('start')) : undefined,
      end: map.has('end') ? Number(map.get('end')) : undefined,
      speed: map.has('speed') ? Number(map.get('speed')) : 1.0,
      crf: map.has('crf') ? Number(map.get('crf')) : 18,
      qaSheet: map.get('qaSheet'),
      keepFramePng,
    },
  };
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function formatHeadlineLine(line: string): string {
  const escaped = escapeHtml(line);
  return escaped.replace(/\*([^*]+)\*/g, '<span class="accent">$1</span>');
}

function assertNoForbiddenDashes(fields: Array<[string, string]>) {
  for (const [name, val] of fields) {
    if (/[\u2014\u2013]/.test(val)) {
      throw new Error(
        `Forbidden em-dash or en-dash detected in --${name}. Replace with '.', ':', ',' or '(...)'.`,
      );
    }
  }
}

async function resolveFontCss(explicitFontPath?: string): Promise<string> {
  if (explicitFontPath) {
    const abs = resolve(explicitFontPath);
    if (!existsSync(abs)) {
      throw new Error(`Font file not found: ${abs}`);
    }
    const buf = await readFile(abs);
    const dataUrl = `data:font/ttf;base64,${buf.toString('base64')}`;
    return `@font-face { font-family: 'Inter'; src: url('${dataUrl}') format('truetype'); font-weight: 100 900; font-style: normal; font-display: swap; }`;
  }
  return `@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');`;
}

function buildFrameHtml(params: {
  fontCss: string;
  avatarDataUrl?: string;
  opts: CliOptions;
}): string {
  const { fontCss, avatarDataUrl, opts } = params;
  const hasCard = Boolean(opts.cardTitle || opts.cardSubtitle || opts.cardBadge);
  const initials = (opts.handle.replace(/[^a-zA-Z0-9]/g, '').slice(0, 2) || 'AI').toUpperCase();

  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  ${fontCss}
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 1080px;
    height: 1920px;
    overflow: hidden;
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    background: #07070C;
    color: #F8FAFC;
    position: relative;
  }
  .bg-canvas {
    position: absolute;
    inset: 0;
    background:
      radial-gradient(ellipse 820px 640px at 22% 38%, rgba(236, 72, 153, 0.20), transparent 70%),
      radial-gradient(ellipse 780px 620px at 82% 62%, rgba(99, 102, 241, 0.16), transparent 72%),
      linear-gradient(180deg, #07070C 0%, #150A1F 50%, #07070C 100%);
  }
  .bg-grid {
    position: absolute;
    inset: 0;
    background-image:
      linear-gradient(to right, rgba(255, 255, 255, 0.025) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(255, 255, 255, 0.025) 1px, transparent 1px);
    background-size: 54px 54px;
    mask-image: linear-gradient(180deg, rgba(0,0,0,0.45) 0%, rgba(0,0,0,0.85) 50%, rgba(0,0,0,0.45) 100%);
  }
  .upper-zone {
    position: absolute;
    top: 264px;
    left: 64px;
    right: 64px;
    height: 360px;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    justify-content: flex-end;
    padding-bottom: 18px;
  }
  .creator-pill {
    display: inline-flex;
    align-items: center;
    gap: 12px;
    padding: 8px 18px 8px 8px;
    border-radius: 9999px;
    background: rgba(255, 255, 255, 0.07);
    border: 1px solid rgba(255, 255, 255, 0.14);
    margin-bottom: 24px;
  }
  .creator-pill img, .creator-avatar-fallback {
    width: 36px;
    height: 36px;
    border-radius: 9999px;
    object-fit: cover;
    border: 1.5px solid rgba(244, 114, 182, 0.75);
  }
  .creator-avatar-fallback {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    background: rgba(244, 114, 182, 0.18);
    color: #F8FAFC;
    font-size: 14px;
    font-weight: 700;
  }
  .creator-handle {
    font-size: 21px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: #F8FAFC;
  }
  .creator-tag {
    font-size: 18px;
    font-weight: 500;
    color: #CBD5E1;
    letter-spacing: 0.02em;
  }
  .headline {
    font-size: 54px;
    font-weight: 650;
    line-height: 1.12;
    letter-spacing: -0.035em;
    color: #F8FAFC;
    max-width: 952px;
  }
  .headline .accent { color: ${escapeHtml(opts.accentColor)}; }
  .subcaption {
    margin-top: 16px;
    font-size: 25px;
    font-weight: 500;
    line-height: 1.32;
    letter-spacing: -0.015em;
    color: #CBD5E1;
  }
  .video-glow {
    position: absolute;
    left: 0;
    top: 656px;
    width: 1080px;
    height: 608px;
    box-shadow:
      0 -24px 70px rgba(236, 72, 153, 0.20),
      0 24px 70px rgba(99, 102, 241, 0.22);
    background: #050509;
  }
  .hairline-top, .hairline-bottom {
    position: absolute;
    left: 0;
    width: 1080px;
    height: 2px;
    background: linear-gradient(90deg, #ec4899, #8b5cf6, #38bdf8);
    z-index: 5;
  }
  .hairline-top { top: 654px; }
  .hairline-bottom { top: 1264px; }
  .lower-zone {
    position: absolute;
    top: 1296px;
    left: 48px;
    width: 790px;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
  }
  .proof-card {
    width: 100%;
    background: rgba(15, 23, 42, 0.78);
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 16px;
    padding: 16px 24px;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.42);
  }
  .proof-row-1 { display: flex; align-items: center; gap: 12px; }
  .proof-title {
    font-size: 26px;
    font-weight: 650;
    letter-spacing: -0.025em;
    color: #F8FAFC;
  }
  .proof-pill {
    display: inline-flex;
    align-items: center;
    padding: 5px 12px;
    border-radius: 9999px;
    background: rgba(16, 185, 129, 0.16);
    border: 1px solid rgba(52, 211, 153, 0.40);
    color: #6EE7B7;
    font-size: 16px;
    font-weight: 650;
    letter-spacing: 0.03em;
    margin-left: auto;
    white-space: nowrap;
  }
  .proof-row-2 {
    margin-top: 8px;
    font-size: 20px;
    font-weight: 500;
    letter-spacing: -0.01em;
    color: #94A3B8;
  }
  .micro-cta {
    margin-top: 14px;
    margin-left: 4px;
    font-size: 21px;
    font-weight: 500;
    color: #CBD5E1;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .cta-dot {
    width: 8px;
    height: 8px;
    border-radius: 9999px;
    background: ${escapeHtml(opts.accentColor)};
    display: inline-block;
  }
</style>
</head>
<body>
  <div class="bg-canvas"></div>
  <div class="bg-grid"></div>

  <div class="upper-zone">
    <div class="creator-pill">
      ${
        avatarDataUrl
          ? `<img src="${avatarDataUrl}" alt="@${escapeHtml(opts.handle)}" />`
          : `<span class="creator-avatar-fallback">${escapeHtml(initials)}</span>`
      }
      <span class="creator-handle">@${escapeHtml(opts.handle)}</span>
      <span class="creator-tag">· ${escapeHtml(opts.tag)}</span>
    </div>
    <h1 class="headline">
      ${formatHeadlineLine(opts.headline1)}<br />
      ${formatHeadlineLine(opts.headline2)}
    </h1>
    ${opts.subcaption ? `<p class="subcaption">${escapeHtml(opts.subcaption)}</p>` : ''}
  </div>

  <div class="hairline-top"></div>
  <div class="video-glow"></div>
  <div class="hairline-bottom"></div>

  <div class="lower-zone">
    ${
      hasCard
        ? `<div class="proof-card">
      <div class="proof-row-1">
        <span class="proof-title">${escapeHtml(opts.cardTitle)}</span>
        ${opts.cardBadge ? `<span class="proof-pill">${escapeHtml(opts.cardBadge)}</span>` : ''}
      </div>
      ${opts.cardSubtitle ? `<div class="proof-row-2">${escapeHtml(opts.cardSubtitle)}</div>` : ''}
    </div>`
        : ''
    }
    ${
      opts.cta
        ? `<div class="micro-cta"><span class="cta-dot"></span><span>${escapeHtml(opts.cta)}</span></div>`
        : ''
    }
  </div>
</body>
</html>`;
}

async function main() {
  const { help, opts: raw } = parseArgs(process.argv.slice(2));
  if (help) {
    printHelp();
    process.exit(0);
  }
  if (!raw.input || !raw.output) {
    printHelp();
    throw new Error('--input and --output are required');
  }
  if (!Number.isFinite(raw.speed) || raw.speed! < 0.9 || raw.speed! > 1.08) {
    throw new Error(`Invalid --speed=${raw.speed}. Must be between 0.90 and 1.08.`);
  }
  if (!Number.isFinite(raw.crf) || raw.crf! < 12 || raw.crf! > 24) {
    throw new Error(`Invalid --crf=${raw.crf}. Must be between 12 and 24.`);
  }

  const opts: CliOptions = {
    input: resolve(raw.input),
    output: resolve(raw.output),
    handle: raw.handle!,
    tag: raw.tag!,
    avatar: raw.avatar,
    font: raw.font,
    accentColor: raw.accentColor!,
    headline1: raw.headline1!,
    headline2: raw.headline2!,
    subcaption: raw.subcaption!,
    cardTitle: raw.cardTitle!,
    cardBadge: raw.cardBadge!,
    cardSubtitle: raw.cardSubtitle!,
    cta: raw.cta!,
    start: raw.start,
    end: raw.end,
    speed: raw.speed!,
    crf: raw.crf!,
    qaSheet: raw.qaSheet,
    keepFramePng: Boolean(raw.keepFramePng),
  };

  if (!existsSync(opts.input)) {
    throw new Error(`Input video not found: ${opts.input}`);
  }

  assertNoForbiddenDashes([
    ['handle', opts.handle],
    ['tag', opts.tag],
    ['headline1', opts.headline1],
    ['headline2', opts.headline2],
    ['subcaption', opts.subcaption],
    ['cardTitle', opts.cardTitle],
    ['cardBadge', opts.cardBadge],
    ['cardSubtitle', opts.cardSubtitle],
    ['cta', opts.cta],
  ]);

  let avatarDataUrl: string | undefined;
  if (opts.avatar) {
    const avatarPath = resolve(opts.avatar);
    if (!existsSync(avatarPath)) {
      throw new Error(`Avatar image not found: ${avatarPath}`);
    }
    const avatarBuf = await readFile(avatarPath);
    const avatarMime = extname(avatarPath).toLowerCase() === '.png' ? 'image/png' : 'image/jpeg';
    avatarDataUrl = `data:${avatarMime};base64,${avatarBuf.toString('base64')}`;
  }

  const fontCss = await resolveFontCss(opts.font);
  const outDir = dirname(opts.output);
  await mkdir(outDir, { recursive: true });
  const baseName = basename(opts.output, extname(opts.output));
  const framePng = resolve(outDir, `${baseName}-frame.png`);
  const qaPath = opts.qaSheet ? resolve(opts.qaSheet) : resolve(outDir, `${baseName}-qa.jpg`);

  console.log('[1/4] Rendering 1080x1920 vertical frame via Playwright Chromium...');
  const html = buildFrameHtml({ fontCss, avatarDataUrl, opts });
  const browser = await chromium
    .launch({ channel: 'chrome', headless: true })
    .catch(() => chromium.launch({ channel: 'msedge', headless: true }))
    .catch(() => chromium.launch({ headless: true }));
  try {
    const context = await browser.newContext({ deviceScaleFactor: 1 });
    const page = await context.newPage();
    await page.setViewportSize({ width: 1080, height: 1920 });
    await page.setContent(html, { waitUntil: 'load' });
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({ path: framePng, type: 'png' });
  } finally {
    await browser.close();
  }

  console.log('[2/4] Compositing 60fps 1080x1920 MP4 via FFmpeg...');
  const ffmpegArgs: string[] = ['-y', '-v', 'warning', '-loop', '1', '-i', framePng];
  if (opts.start !== undefined && Number.isFinite(opts.start) && opts.start > 0) {
    ffmpegArgs.push('-ss', String(opts.start));
  }
  if (opts.end !== undefined && Number.isFinite(opts.end) && opts.end > 0) {
    ffmpegArgs.push('-to', String(opts.end));
  }
  ffmpegArgs.push('-i', opts.input);

  const speedFactor = opts.speed;
  const vFilter =
    speedFactor !== 1.0
      ? `[1:v]setpts=(PTS-STARTPTS)/${speedFactor},scale=1080:608:flags=lanczos,setsar=1[fg];[0:v][fg]overlay=0:656:shortest=1,format=yuv420p[vout]`
      : `[1:v]scale=1080:608:flags=lanczos,setsar=1[fg];[0:v][fg]overlay=0:656:shortest=1,format=yuv420p[vout]`;
  const aFilter =
    speedFactor !== 1.0
      ? `[1:a]atempo=${speedFactor},aresample=48000[aout]`
      : `[1:a]aresample=48000[aout]`;

  ffmpegArgs.push(
    '-filter_complex',
    `${vFilter};${aFilter}`,
    '-map',
    '[vout]',
    '-map',
    '[aout]',
    '-r',
    '60',
    '-c:v',
    'libx264',
    '-preset',
    'medium',
    '-crf',
    String(opts.crf),
    '-profile:v',
    'high',
    '-level',
    '4.2',
    '-pix_fmt',
    'yuv420p',
    '-c:a',
    'aac',
    '-b:a',
    '192k',
    '-ar',
    '48000',
    '-ac',
    '2',
    '-movflags',
    '+faststart',
    '-shortest',
    opts.output,
  );

  await execFileAsync('ffmpeg', ffmpegArgs, { timeout: 480_000, maxBuffer: 10 * 1024 * 1024 });

  console.log('[3/4] Running ffprobe verification...');
  const { stdout: probeRaw } = await execFileAsync(
    'ffprobe',
    [
      '-v',
      'error',
      '-show_entries',
      'format=duration,size',
      '-show_entries',
      'stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate',
      '-of',
      'json',
      opts.output,
    ],
    { timeout: 30_000 },
  );
  const probe = JSON.parse(probeRaw);
  const durationSec = Number(probe?.format?.duration || 0);
  const sizeMb = Number(probe?.format?.size || 0) / (1024 * 1024);
  const vStream = (probe?.streams || []).find((s: any) => s.codec_type === 'video');
  const aStream = (probe?.streams || []).find((s: any) => s.codec_type === 'audio');

  if (!vStream || vStream.width !== 1080 || vStream.height !== 1920 || vStream.pix_fmt !== 'yuv420p') {
    throw new Error(`Invalid output stream geometry: ${JSON.stringify(vStream)}`);
  }
  if (!aStream || aStream.codec_name !== 'aac') {
    throw new Error(`Missing AAC audio stream: ${JSON.stringify(aStream)}`);
  }

  console.log(
    `[QA] Verified ${vStream.width}x${vStream.height} @ ${vStream.r_frame_rate} | ${vStream.codec_name}+${aStream.codec_name} | ${durationSec.toFixed(2)}s | ${sizeMb.toFixed(1)} MB`,
  );

  console.log('[4/4] Generating 3-panel QA contact sheet...');
  const t1 = Math.min(Math.max(1, durationSec * 0.08), Math.max(1, durationSec - 2));
  const t2 = Math.min(Math.max(t1 + 1, durationSec * 0.5), Math.max(2, durationSec - 1));
  const t3 = Math.max(t2 + 0.5, durationSec - 2.0);
  await execFileAsync(
    'ffmpeg',
    [
      '-y',
      '-v',
      'error',
      '-ss',
      t1.toFixed(2),
      '-i',
      opts.output,
      '-ss',
      t2.toFixed(2),
      '-i',
      opts.output,
      '-ss',
      t3.toFixed(2),
      '-i',
      opts.output,
      '-filter_complex',
      '[0:v]scale=360:640[a];[1:v]scale=360:640[b];[2:v]scale=360:640[c];[a][b][c]hstack=inputs=3[out]',
      '-map',
      '[out]',
      '-frames:v',
      '1',
      '-q:v',
      '3',
      qaPath,
    ],
    { timeout: 60_000 },
  );

  if (!opts.keepFramePng) {
    await unlink(framePng).catch(() => {});
  }

  console.log(`OUTPUT_MP4=${opts.output}`);
  console.log(`QA_SHEET=${qaPath}`);
  process.exit(0);
}

main().catch((err) => {
  console.error('[render-vertical-framed] ERROR:', err);
  process.exit(1);
});
