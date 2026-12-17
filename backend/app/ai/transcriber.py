"""Steps 3-4: audio extraction (16kHz mono WAV) + speech-to-text.

Preference order:
  1. faster-whisper (int8 CPU) -> word/segment timestamps
  2. RMS energy envelope (1s buckets) if Whisper unavailable/silent/fails
Results are cached in SQLite by video_id so re-generation never re-runs Whisper.
"""
import gc
import json
import subprocess
import wave
from pathlib import Path

import numpy as np

from ..config import FFMPEG_BIN, WHISPER_MODEL_SIZE, UPLOADS_DIR
from ..models import db

_model = None
_model_tried = False


def _patch_pyav_compat() -> None:
    """PyAV 19 removed av.open(..., metadata_errors=...) but faster-whisper still passes it.
    Wrap av.open to silently drop the kwarg (behavior otherwise identical)."""
    try:
        import av
        if getattr(av, "_clipgenius_patched", False):
            return
        _orig_open = av.open

        def _open(*args, **kwargs):
            kwargs.pop("metadata_errors", None)
            return _orig_open(*args, **kwargs)

        av.open = _open
        av._clipgenius_patched = True
    except Exception:  # noqa: BLE001 - av may be absent entirely
        pass


def extract_wav(video_id: str, src: Path) -> Path | None:
    """Mono 16kHz WAV for transcription. Returns None if no audio stream."""
    if not FFMPEG_BIN:
        return None
    out = UPLOADS_DIR / f"{video_id}.wav"
    cmd = [FFMPEG_BIN, "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(out)]
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    if r.returncode != 0 or not out.exists() or out.stat().st_size < 1024:
        out.unlink(missing_ok=True)
        return None
    return out


def _get_model():
    """Lazy-load faster-whisper once; None means unavailable."""
    global _model, _model_tried
    if _model_tried:
        return _model
    _model_tried = True
    try:
        _patch_pyav_compat()
        from faster_whisper import WhisperModel
        _model = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8",
                              cpu_threads=2,  # bounded buffers (512 MB Render limit)
                              download_root=str(UPLOADS_DIR / "whisper_models"))
    except Exception as e:  # noqa: BLE001 - any import/download failure -> fallback
        print(f"[transcriber] Whisper unavailable ({e}); using RMS fallback")
        _model = None
    return _model


def transcribe_whisper(wav: Path) -> list[dict] | None:
    global _model, _model_tried
    model = _get_model()
    if model is None:
        return None
    try:
        segments, _info = model.transcribe(str(wav), vad_filter=True, beam_size=1)
        out = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
               for s in segments if s.text.strip()]
        return out or None
    except Exception as e:  # noqa: BLE001
        print(f"[transcriber] Whisper failed ({e}); using RMS fallback")
        return None
    finally:
        # Release the model between jobs: a resident Whisper model (200-400 MB)
        # plus the next FFmpeg/analysis spike exceeded Render's 512 MB limit.
        # Resetting the flags makes the next cache miss reload it from the
        # baked-in local copy (no download, ~1-2 s).
        _model = None
        _model_tried = False
        del model
        gc.collect()


def rms_envelope(wav: Path) -> list[dict]:
    """1-second RMS energy buckets: [{'t': sec, 'v': 0..1}].

    Streamed in <=30 s blocks. The previous whole-file load + float32 copy
    peaked at ~3x the WAV size (345 MB for a 1-hour video) on top of the
    resident Whisper model — a major contributor to the Render OOM restarts.
    """
    with wave.open(str(wav), "rb") as w:
        rate, total, sw = w.getframerate(), w.getnframes(), w.getsampwidth()
        if rate <= 0 or total <= 0 or sw <= 0:
            return []
        peak = 1e-6
        buckets: list[tuple[float, int]] = []  # (sum of squares, frames)
        carry = np.empty(0, dtype=np.float32)
        done = 0
        while done < total:
            raw = w.readframes(min(rate * 30, total - done))
            if not raw:
                break
            done += len(raw) // sw
            block = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
            if not block.size:
                continue
            peak = max(peak, float(np.abs(block).max()))
            if carry.size:
                block = np.concatenate((carry, block))
            nfull = block.size // rate
            if nfull:
                secs = block[:nfull * rate].reshape(nfull, rate)
                buckets.extend((float(s), rate)
                               for s in np.einsum("ij,ij->i", secs, secs))
            carry = block[nfull * rate:]
        if carry.size:  # trailing partial second (matches old ceil() behaviour)
            buckets.append((float(np.sum(carry * carry)), int(carry.size)))
        return [{"t": i, "v": round((sq / n) ** 0.5 / peak, 4)}
                for i, (sq, n) in enumerate(buckets)]


def get_transcript(video_id: str) -> dict | None:
    """Cached: {'segments': [...], 'rms': [...], 'mode': 'whisper'|'rms'}"""
    row = db.get("transcripts", "video_id", video_id)
    if row:
        return {"segments": json.loads(row["segments"] or "[]"),
                "rms": json.loads(row["rms"] or "[]"),
                "mode": row["mode"]}
    return None


def analyze_audio(video_id: str, src: Path, has_audio: bool) -> dict:
    """Full Steps 3-4. Cached. Never raises — silent videos get rms=None/[] gracefully."""
    cached = get_transcript(video_id)
    if cached:
        return cached

    segments: list[dict] | None = None
    rms: list[dict] = []
    mode = "rms"

    if has_audio:
        wav = extract_wav(video_id, src)
        if wav:
            segments = transcribe_whisper(wav)
            if segments:
                mode = "whisper"
            rms = rms_envelope(wav)
            wav.unlink(missing_ok=True)  # keep disk small
        if not segments:
            # Speech detected? If RMS is near-flat, transcript stays empty.
            segments = []

    db.insert("transcripts", {
        "video_id": video_id,
        "segments": json.dumps(segments or []),
        "rms": json.dumps(rms),
        "mode": mode,
    })
    return {"segments": segments or [], "rms": rms, "mode": mode}
