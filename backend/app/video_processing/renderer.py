"""Steps 9-11: EditProjectState -> deterministic FFmpeg filter_complex -> MP4.

Layers: accurate-seek cut -> fit/scale -> background canvas (blur/color/image)
-> EQ -> .ASS subtitles -> timed text overlays -> audio mix (gain/music/fades).

Design notes:
- The actual cut uses `-ss` BEFORE `-i` (fast + frame-accurate with re-encode),
  so all filter-side timestamps are RELATIVE to the cut start (0..out_dur).
- build_filter_complex() is a pure function of (state, source metadata) so each
  layer can be unit-tested without executing FFmpeg.
"""
import re
import subprocess
from pathlib import Path

from ..config import EXPORTS_DIR, FFMPEG_BIN


class RenderError(RuntimeError):
    pass


ASPECT_SIZES = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
}
QUALITY_SIZES = {
    "720p": {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (720, 720)},
}
QUALITY_CRF = {"1080p": 20, "720p": 23}


# --------------------------------------------------------------------------- #
# small helpers (pure)
# --------------------------------------------------------------------------- #
def _esc_drawtext(s: str) -> str:
    return (s.replace("\\", "").replace(":", "\\:").replace("'", "’")
             .replace("%", "\\%").replace(",", "\\,"))


def _hex_to_ass(color: str) -> str:
    c = (color or "#ffffff").lstrip("#")
    if len(c) != 6:
        c = "ffffff"
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H00{b.upper()}{g.upper()}{r.upper()}&"


def _even(n: float) -> int:
    v = int(round(n))
    return v if v % 2 == 0 else v - 1


def _speed_of(state: dict) -> float:
    s = float(state.get("filters", {}).get("speed", 1.0))
    return min(max(s, 0.5), 2.0)


# --------------------------------------------------------------------------- #
# ASS subtitles
# --------------------------------------------------------------------------- #
def build_ass_subtitles(segments: list[dict], style: dict, trim_start: float,
                        trim_end: float, out_path: Path,
                        play_w: int = 1080, play_h: int = 1920) -> Path | None:
    """Styled captions as .ass (Windows-safe vs multi-line drawtext)."""
    if not segments:
        return None
    font = style.get("font", "Arial")
    size = int(style.get("size", 32))
    color = _hex_to_ass(style.get("color", "#ffffff"))
    outline = 2 if style.get("outline", True) else 0
    bold = 1 if style.get("bold", False) else 0

    def ts(t: float) -> str:
        t = max(0.0, t)
        h = int(t // 3600)
        m = int((t % 3600) // 60)
        s = t % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_w}",
        f"PlayResY: {play_h}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font},{size},{color},&H000000FF,&H00000000,&H96000000,"
        f"{bold},0,0,0,100,100,0,0,1,{outline},0,2,60,60,140,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for seg in segments:
        s, e = float(seg["start"]), float(seg["end"])
        if e <= trim_start or s >= trim_end:
            continue
        rel_s = max(s, trim_start) - trim_start
        rel_e = min(e, trim_end) - trim_start
        if rel_e - rel_s < 0.05:
            continue
        text = re.sub(r"\s+", " ", str(seg.get("text", ""))).replace("\n", " ")
        text = text.replace("{", "(").replace("}", ")")
        lines.append(f"Dialogue: 0,{ts(rel_s)},{ts(rel_e)},Default,,0,0,0,,{text}")

    out_path.write_text("\n".join(lines), encoding="utf-8-sig")
    return out_path


# --------------------------------------------------------------------------- #
# the filter graph builder (pure)
# --------------------------------------------------------------------------- #
def build_filter_complex(
    state: dict,
    src_w: int,
    src_h: int,
    out_dur: float,
    has_audio: bool,
    ass_path: Path | None,
    bg_input_idx: int | None = None,   # index of color/image input, if any
    music_input_idx: int | None = None,
) -> dict:
    """Returns {'filter', 'video_map', 'audio_map', 'size'}.

    All timestamps inside the graph are relative to the cut start (0..out_dur).
    """
    aspect = state.get("aspect", "16:9")
    W, H = ASPECT_SIZES.get(aspect, (1920, 1080))
    quality = state.get("quality", "1080p")
    if quality in QUALITY_SIZES and aspect in QUALITY_SIZES[quality]:
        W, H = QUALITY_SIZES[quality][aspect]

    filters = state.get("filters", {})
    speed = _speed_of(state)
    bg = state.get("background", {})
    bg_mode = bg.get("mode", "none")
    tf = state.get("transform", {})
    user_scale = min(max(float(tf.get("scale", 1.0)), 0.5), 3.0)
    x_off = float(tf.get("x_offset", 0.0))
    y_off = float(tf.get("y_offset", 0.0))

    f: list[str] = []
    video_map = "[vout]"

    # 1) base video chain (source already cut by -ss/-t at CLI level)
    f.append("[0:v]null[vbase]")  # anchor label; also normalizes nothing
    cur = "vbase"

    # 2) speed
    if abs(speed - 1.0) > 0.01:
        f.append(f"[{cur}]setpts=PTS/{speed:.3f}[vspd]")
        cur = "vspd"

    # 3) fit inside canvas at native aspect, then user zoom
    k = min(W / max(src_w, 1), H / max(src_h, 1))
    fw, fh = _even(src_w * k), _even(src_h * k)
    gw, gh = _even(fw * user_scale), _even(fh * user_scale)

    f.append(f"[{cur}]scale={gw}:{gh}[vzoom]")
    cur = "vzoom"

    # 4) background composition -------------------------------------------
    if bg_mode == "blur":
        blur = max(1, int(bg.get("blur", 24)))
        f.append(
            f"[{cur}]split=2[bgsrc][fgsrc];"
            f"[bgsrc]scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H},boxblur={blur}:2[bgblur]"
        )
        if gw <= W and gh <= H:
            f.append(
                f"[fgsrc]format=yuva420p,"
                f"pad={W}:{H}:(ow-iw)/2+{x_off * W:.0f}:(oh-ih)/2+{y_off * H:.0f}:"
                f"color=black@0.0[fgpad]"
            )
            f.append("[bgblur][fgpad]overlay=shortest=1[vcomp]")
        else:  # zoomed past canvas -> crop fg to canvas instead of padding
            cx = "(iw-ow)/2" if abs(x_off) < 1e-6 else f"(iw-ow)/2-{x_off * W:.0f}"
            cy = "(ih-oh)/2" if abs(y_off) < 1e-6 else f"(ih-oh)/2-{y_off * H:.0f}"
            f.append(
                f"[fgsrc]crop={min(gw, W)}:{min(gh, H)}:{cx}:{cy},"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black@0.0[fgpad]"
            )
            f.append("[bgblur][fgpad]overlay=shortest=1[vcomp]")
        cur = "vcomp"
    elif bg_mode == "color" and bg_input_idx is not None:
        color = (bg.get("color") or "#101014").lstrip("#")
        f.append(
            f"[{bg_input_idx}:v]scale={W}:{H},setsar=1[bgcol]"
        )
        if gw <= W and gh <= H:
            f.append(
                f"[{cur}]format=yuva420p,"
                f"pad={W}:{H}:(ow-iw)/2+{x_off * W:.0f}:(oh-ih)/2+{y_off * H:.0f}:"
                f"color=black@0.0[fgcol]"
            )
        else:
            f.append(
                f"[{cur}]crop={min(gw, W)}:{min(gh, H)}:"
                f"(iw-ow)/2:(ih-oh)/2[fgc]"
            )
            f.append(f"[fgc]pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black@0.0[fgcol]")
        f.append("[bgcol][fgcol]overlay=shortest=1[vcomp]")
        cur = "vcomp"
    elif bg_mode == "image" and bg_input_idx is not None:
        f.append(
            f"[{bg_input_idx}:v]scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H},setsar=1[bgimg]"
        )
        if gw <= W and gh <= H:
            f.append(
                f"[{cur}]format=yuva420p,"
                f"pad={W}:{H}:(ow-iw)/2+{x_off * W:.0f}:(oh-ih)/2+{y_off * H:.0f}:"
                f"color=black@0.0[fgimg]"
            )
        else:
            f.append(f"[{cur}]crop={min(gw, W)}:{min(gh, H)}:(iw-ow)/2:(ih-oh)/2[fgi]")
            f.append(f"[fgi]pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black@0.0[fgimg]")
        f.append("[bgimg][fgimg]overlay=shortest=1[vcomp]")
        cur = "vcomp"
    else:  # none -> opaque letterbox
        if gw <= W and gh <= H:
            f.append(
                f"[{cur}]pad={W}:{H}:(ow-iw)/2+{x_off * W:.0f}:(oh-ih)/2+{y_off * H:.0f}:"
                f"color=black,setsar=1[vpad]"
            )
        else:
            f.append(f"[{cur}]crop={min(gw, W)}:{min(gh, H)}:(iw-ow)/2:(ih-oh)/2[vcp]")
            f.append(f"[vcp]pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[vpad]")
        cur = "vpad"

    # 5) EQ + optional blur
    eq_parts = []
    brightness = float(filters.get("brightness", 0.0))
    contrast = float(filters.get("contrast", 1.0))
    saturation = float(filters.get("saturation", 1.0))
    if abs(brightness) > 0.001:
        eq_parts.append(f"brightness={brightness / 2:.3f}")
    if abs(contrast - 1.0) > 0.001:
        eq_parts.append(f"contrast={contrast:.3f}")
    if abs(saturation - 1.0) > 0.001:
        eq_parts.append(f"saturation={saturation:.3f}")
    if eq_parts:
        f.append(f"[{cur}]eq={':'.join(eq_parts)}[veq]")
        cur = "veq"
    extra_blur = float(filters.get("blur", 0.0))
    if extra_blur > 0:
        f.append(f"[{cur}]boxblur={max(1, int(extra_blur))}:1[vb]")
        cur = "vb"

    # 6) subtitles burn-in
    if ass_path and ass_path.exists():
        ass_esc = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        f.append(f"[{cur}]ass='{ass_esc}'[vass]")
        cur = "vass"

    # 7) timed text overlays (drawtext, relative enable windows)
    overlays = state.get("text_overlays", []) or []
    drawtexts = []
    for ov in overlays:
        text = str(ov.get("text", "")).strip()
        if not text:
            continue
        rel_s = max(0.0, float(ov.get("start", 0)))
        rel_e = float(ov.get("end", 1e9))
        if rel_e <= 0:
            continue
        x = min(max(float(ov.get("x", 0.5)), 0.0), 1.0)
        y = min(max(float(ov.get("y", 0.1)), 0.0), 1.0)
        size = int(ov.get("size", 48))
        color = str(ov.get("color") or "#ffffff").lstrip("#")
        safe = _esc_drawtext(text)
        drawtexts.append(
            f"drawtext=text='{safe}':fontsize={size}:fontcolor={color}:"
            f"x=({x})*(w-text_w):y=({y})*(h-text_h):"
            f"enable='between(t\\,{rel_s:.3f}\\,{rel_e:.3f})'"
        )
    if drawtexts:
        f.append(f"[{cur}]{','.join(drawtexts)}[vtxt]")
        cur = "vtxt"

    f.append(f"[{cur}]format=yuv420p,setsar=1[vout]")

    # 8) audio chain (relative timestamps)
    audio_map = None
    audio = state.get("audio", {})
    gain = 0.0 if audio.get("muted") else float(audio.get("original_gain", 1.0))
    fade_in = max(0.0, float(audio.get("fade_in", 0.0)))
    fade_out = max(0.0, float(audio.get("fade_out", 0.0)))
    music_gain = float(audio.get("music_gain", 0.5))
    music_offset = max(0.0, float(audio.get("music_offset", 0.0)))

    if has_audio or music_input_idx is not None:
        cur_a = None
        if has_audio:
            f.append(f"[0:a]atrim=0:{out_dur:.3f},asetpts=PTS-STARTPTS[a0]")
            cur_a = "a0"
            if abs(gain - 1.0) > 0.001:
                f.append(f"[{cur_a}]volume={gain:.3f}[avol]")
                cur_a = "avol"
            if abs(speed - 1.0) > 0.01:
                atempo = speed if speed <= 2.0 else 2.0
                f.append(f"[{cur_a}]atempo={atempo:.3f}[aspd]")
                cur_a = "aspd"

        if music_input_idx is not None:
            f.append(
                f"[{music_input_idx}:a]atrim=start={music_offset:.3f}:"
                f"end={music_offset + out_dur:.3f},asetpts=PTS-STARTPTS,"
                f"volume={music_gain:.3f}[m0]"
            )
            if cur_a is None:
                cur_a = "m0"  # music-only (source is silent or muted w/ music)
            else:
                f.append(f"[{cur_a}][m0]amix=inputs=2:duration=first:"
                         f"dropout_transition=0:normalize=0[amix]")
                cur_a = "amix"

        fades = []
        if fade_in > 0:
            fades.append(f"afade=t=in:st=0:d={fade_in:.2f}")
        if fade_out > 0:
            st = max(0.0, out_dur - fade_out)
            fades.append(f"afade=t=out:st={st:.2f}:d={fade_out:.2f}")
        if fades:
            f.append(f"[{cur_a}]{','.join(fades)}[afade]")
            cur_a = "afade"
        audio_map = f"[{cur_a}]"

    return {
        "filter": ";".join(f),
        "video_map": video_map,
        "audio_map": audio_map,
        "size": (W, H),
        "speed": speed,
    }


# --------------------------------------------------------------------------- #
# execution
# --------------------------------------------------------------------------- #
def _progress_cb(total: float, on_progress):
    def cb(line: str) -> None:
        m = re.search(r"time=(\d+):(\d+):(\d+\.?\d*)", line)
        if m and total > 0 and on_progress:
            t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            on_progress(max(0, min(99, int(t / total * 100))))
    return cb


def _load_segments(video_id: str | None) -> list[dict]:
    if not video_id:
        return []
    import json
    from ..models import db as _db
    row = _db.get("transcripts", "video_id", video_id)
    return json.loads(row["segments"]) if row and row.get("segments") else []


def run_export(state: dict, export_id: str, on_progress=None) -> Path:
    """Assemble command, run FFmpeg, return the exported MP4 path."""
    if not FFMPEG_BIN:
        raise RenderError("ffmpeg not found")

    from ..models import db as _db

    video_id = state.get("video_id")
    row = _db.get("videos", "id", video_id) if video_id else None
    src = Path(state.get("source", {}).get("path") or (row["path"] if row else ""))
    if not src or not src.exists():
        raise RenderError("source video not found")

    src_duration = float(row["duration"]) if row else float(
        state.get("source", {}).get("duration") or 0)
    has_audio = bool(row["has_audio"]) if row else True
    src_w = int(row["width"]) if row else 1920
    src_h = int(row["height"]) if row else 1080

    trim = state.get("trim", {})
    start = min(max(0.0, float(trim.get("start", 0))), max(0.0, src_duration - 0.1))
    end = min(src_duration, float(trim.get("end", src_duration)))
    if end - start < 0.1:
        raise RenderError("trim window is empty")
    speed = _speed_of(state)
    out_dur = (end - start) / speed

    # subtitles (absolute -> relative handled inside builder)
    ass_path = None
    subs = state.get("subtitles", {})
    if subs.get("enabled"):
        ass_path = EXPORTS_DIR / f"{export_id}.ass"
        built = build_ass_subtitles(_load_segments(video_id), subs.get("style", {}),
                                    start, end, ass_path)
        if built is None:
            ass_path = None

    # input layout: 0=src, then optional bg image, music, color lavfi
    bg = state.get("background", {})
    bg_mode = bg.get("mode", "none")
    music_path = state.get("audio", {}).get("music_path")
    music_path = str(music_path) if music_path and Path(music_path).exists() else None
    image_path = str(bg.get("image_path")) if (
        bg_mode == "image" and bg.get("image_path") and Path(str(bg.get("image_path"))).exists()) else None

    cmd = [FFMPEG_BIN, "-y", "-ss", f"{start:.3f}", "-i", str(src)]
    bg_idx = None
    music_idx = None
    if image_path:
        cmd += ["-i", image_path]
        bg_idx = cmd.count("-i") - 1
    if music_path:
        cmd += ["-i", music_path]
        music_idx = cmd.count("-i") - 1
    if bg_mode == "color":
        W, H = ASPECT_SIZES.get(state.get("aspect", "16:9"), (1920, 1080))
        q = state.get("quality", "1080p")
        if q in QUALITY_SIZES and state.get("aspect") in QUALITY_SIZES[q]:
            W, H = QUALITY_SIZES[q][state["aspect"]]
        color = str(bg.get("color") or "#101014").lstrip("#")
        cmd += ["-f", "lavfi", "-t", f"{out_dur:.3f}",
                "-i", f"color=c=0x{color}:s={W}x{H}:r=30"]
        bg_idx = cmd.count("-i") - 1

    # muted original + no music -> no audio stream at all.
    # muted original + music -> keep the chain (volume=0 on original does the mute).
    music_path_chk = state.get("audio", {}).get("music_path")
    has_music = bool(music_path_chk and Path(music_path_chk).exists())
    muted = (bool(state.get("audio", {}).get("muted")) or
             float(state.get("audio", {}).get("original_gain", 1.0)) <= 0.0) and not has_music
    plan = build_filter_complex(state, src_w, src_h, out_dur,
                                has_audio and not muted,
                                ass_path, bg_input_idx=bg_idx,
                                music_input_idx=music_idx)

    out_path = EXPORTS_DIR / f"{export_id}.mp4"
    crf = int(state.get("crf") or QUALITY_CRF.get(state.get("quality", "1080p"), 23))

    cmd += [
        "-filter_complex", plan["filter"],
        "-map", plan["video_map"],
    ]
    if plan["audio_map"]:
        cmd += ["-map", plan["audio_map"]]
    else:
        cmd += ["-an"]
    cmd += [
        # cap decoder/encoder threads: ffmpeg defaults to every visible core,
        # and frame-threaded x264 at 1080p can consume hundreds of MB.
        "-threads", "2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-t", f"{out_dur:.3f}",
        str(out_path),
    ]

    _run(cmd, out_dur, on_progress)

    if not out_path.exists() or out_path.stat().st_size < 1024:
        raise RenderError("export produced no output")
    if ass_path and ass_path.exists():
        ass_path.unlink(missing_ok=True)
    if on_progress:
        on_progress(100)
    return out_path


def _run(cmd: list[str], out_dur: float, on_progress=None, timeout: int = 1800) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="ignore", bufsize=1)
    cb = _progress_cb(out_dur, on_progress)
    lines: list[str] = []
    try:
        for line in proc.stderr:  # type: ignore[union-attr]
            lines.append(line)
            cb(line)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RenderError("render timed out")
    if proc.returncode != 0:
        tail = "".join(lines[-12:]) or "(no ffmpeg output)"
        raise RenderError(f"ffmpeg failed: {tail[:600]}")
