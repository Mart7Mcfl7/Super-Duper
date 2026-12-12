"""Sound fingerprint: which of the 12 musical notes are playing, over time.

Needs the optional packages av (decoding, bundles FFmpeg) and numpy.

How it works, in short:
  1. decode the first ANALYSIS_SECONDS (60 s) of a track to mono at 11.025 kHz
  2. every HOP samples (~0.25 s) take an FFT and add up the energy at every
     frequency that belongs to each pitch class (C, C#, D ... B): a "chroma"
     vector of 12 numbers. That is the tune, almost independent of bitrate,
     codec, volume or EQ.
  3. two tracks are the same tune when their chroma sequences line up
     (small time shifts are tolerated).
A cheap whole-track summary (8 time slices x 12 notes) finds candidate pairs
so a library of tens of thousands of tracks is never compared pair by pair.

This identifies the same RECORDING, not the same song: covers and different
mixes give different fingerprints, and that is intended.

Tracks shorter than MIN_SECONDS (20 s) never reach fingerprint matching at
all (find_matches filters them out before the coarse pass): 20 s is 80 chroma
frames, and even the largest tolerated time shift (MAX_LAG = 16 frames) then
leaves 64 overlapping frames - well above similarity()'s 40-frame floor. A
shorter track cannot line up even at zero shift with enough frames left, so
comparing it would only cost time.
"""

from __future__ import annotations

import bisect
import threading
from typing import Callable, Optional

import numpy as np

SR = 11025
N_FFT = 4096
HOP = 2756                    # 0.25 s
ANALYSIS_SECONDS = 60
VERSION = 1                   # bump when the algorithm changes: invalidates cached fingerprints
FMIN, FMAX = 110.0, 2200.0
SEGMENTS = 8
MIN_SECONDS = 20.0
MAX_LAG = 16                  # frames (4 s) of time shift tolerated
SILENCE_RMS = 0.002

_PROJECTION: Optional[np.ndarray] = None


class FingerprintError(Exception):
    """The file could not be decoded."""


def decode_mono(path: str, seconds: float = ANALYSIS_SECONDS, sr: int = SR) -> np.ndarray:
    """Decode up to `seconds` of audio to mono float32 at `sr` Hz."""
    import av

    av.logging.set_level(av.logging.FATAL)
    target = int(seconds * sr)
    chunks, count = [], 0
    try:
        with av.open(path) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise FingerprintError("no audio stream")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
            for frame in container.decode(stream):
                for out in resampler.resample(frame):
                    arr = out.to_ndarray().reshape(-1)
                    chunks.append(arr)
                    count += len(arr)
                if count >= target:
                    break
            if count < target:
                for out in resampler.resample(None):
                    arr = out.to_ndarray().reshape(-1)
                    chunks.append(arr)
                    count += len(arr)
    except FingerprintError:
        raise
    except Exception as exc:  # av.error.*, OSError, ...
        raise FingerprintError(str(exc)) from exc
    if not chunks:
        raise FingerprintError("no audio decoded")
    return np.concatenate(chunks)[:target].astype(np.float32)


def _projection() -> tuple[np.ndarray, np.ndarray]:
    """(bin mask, FFT-bin -> pitch-class matrix)."""
    global _PROJECTION
    if _PROJECTION is None:
        freqs = np.fft.rfftfreq(N_FFT, 1.0 / SR)
        mask = (freqs >= FMIN) & (freqs <= FMAX)
        pitch = np.round(12 * np.log2(freqs[mask] / 440.0)).astype(int)
        pitch_class = (pitch + 9) % 12            # 0 = C
        matrix = np.zeros((int(mask.sum()), 12), dtype=np.float32)
        matrix[np.arange(len(pitch_class)), pitch_class] = 1.0
        _PROJECTION = (mask, matrix)
    return _PROJECTION


def chroma_sequence(samples: np.ndarray) -> np.ndarray:
    """(frames, 12) uint8 chroma: note energy per ~0.25 s, scaled 0..255 per frame."""
    mask, matrix = _projection()
    if len(samples) < N_FFT:
        samples = np.pad(samples, (0, N_FFT - len(samples)))
    frames = np.lib.stride_tricks.sliding_window_view(samples, N_FFT)[::HOP]
    rms = np.sqrt((frames.astype(np.float32) ** 2).mean(axis=1))
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(N_FFT).astype(np.float32), axis=1))[:, mask]
    chroma = np.log1p(30.0 * spectrum) @ matrix
    peak = chroma.max(axis=1, keepdims=True)
    chroma = chroma / np.maximum(peak, 1e-9)
    chroma[rms < SILENCE_RMS] = 0.0
    return np.round(chroma * 255).astype(np.uint8)


def fingerprint(path: str) -> np.ndarray:
    """Fingerprint of a file: its chroma sequence (frames, 12) uint8."""
    return chroma_sequence(decode_mono(path))


def analyse(path: str) -> tuple[np.ndarray, float]:
    """(fingerprint, seconds actually decoded). Seconds < ANALYSIS_SECONDS means the
    whole track was decoded, so it is also the track's true length."""
    samples = decode_mono(path)
    return chroma_sequence(samples), len(samples) / SR


def _centered(chroma_u8: np.ndarray) -> np.ndarray:
    """Float chroma with the track's average note profile removed, unit length per frame."""
    x = chroma_u8.astype(np.float32) / 255.0
    live = x.sum(axis=1) > 0
    if live.any():
        x[live] -= x[live].mean(axis=0)
    norm = np.linalg.norm(x, axis=1, keepdims=True)
    return np.where(norm > 1e-6, x / np.maximum(norm, 1e-6), 0.0).astype(np.float32)


def coarse_vector(chroma_u8: np.ndarray) -> np.ndarray:
    """Whole-track summary (SEGMENTS x 12 note profile), unit length."""
    x = _centered(chroma_u8)
    parts = np.array_split(x, SEGMENTS)
    v = np.concatenate([p.mean(axis=0) if len(p) else np.zeros(12, np.float32) for p in parts])
    n = np.linalg.norm(v)
    return (v / n if n > 1e-6 else v).astype(np.float32)


def similarity(a_u8: np.ndarray, b_u8: np.ndarray, max_lag: int = MAX_LAG) -> float:
    """How well two chroma sequences line up, -1..1 (about 0 = unrelated, 1 = same).

    Tries every time shift up to +-max_lag frames and keeps the best average
    frame-to-frame correlation.
    """
    a, b = _centered(a_u8), _centered(b_u8)
    best = -1.0
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            x, y = a[lag:], b[: len(a) - lag] if len(a) - lag <= len(b) else b
        else:
            x, y = a[: len(b) + lag] if len(b) + lag <= len(a) else a, b[-lag:]
        n = min(len(x), len(y))
        if n < 40:
            continue
        score = float(np.einsum("ij,ij->i", x[:n], y[:n]).mean())
        best = max(best, score)
    return best


def duration_tolerance(seconds: float) -> float:
    return max(3.0, 0.03 * seconds)


def find_matches(
    items: list[dict],
    threshold: float = 0.8,
    coarse_threshold: float = 0.55,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> list[tuple[int, int, float]]:
    """Return (i, j, score) for every pair of items that sound like the same tune.

    items: dicts with "duration" (seconds) and "chroma" (uint8 array). Only
    tracks whose lengths agree (3 s or 3 %) are compared, which both speeds
    the search up and keeps a long DJ mix from matching its own first track.

    Two thresholds, coupled on purpose: `coarse_threshold` gates the cheap
    whole-track summary, `threshold` the fine per-frame alignment. music.py's
    loosest preset passes threshold=0.55 (its "Loose" sensitivity) while
    leaving coarse_threshold at its 0.55 default, so the cheap filter is
    never stricter than the final criterion: at "Loose" every pair the fine
    matcher could accept survives the coarse pass. Raising one without the
    other re-couples them.
    """
    usable = [k for k, it in enumerate(items)
              if it.get("chroma") is not None and len(it["chroma"]) >= 40
              and it.get("duration", 0) >= MIN_SECONDS]   # short tracks can never line up (docstring)
    order = sorted(usable, key=lambda k: items[k]["duration"])
    durations = [items[k]["duration"] for k in order]
    coarse = np.stack([coarse_vector(items[k]["chroma"]) for k in order]) if order else np.zeros((0, 1))
    edges: list[tuple[int, int, float]] = []
    for pos, k in enumerate(order):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        hi = bisect.bisect_right(durations, durations[pos] + duration_tolerance(durations[pos]))
        if hi > pos + 1:
            sims = coarse[pos + 1:hi] @ coarse[pos]
            for off in np.nonzero(sims >= coarse_threshold)[0]:
                other = order[pos + 1 + int(off)]
                score = similarity(items[k]["chroma"], items[other]["chroma"])
                if score >= threshold:
                    edges.append((min(k, other), max(k, other), score))
        if progress_cb is not None and pos % 200 == 0:
            progress_cb(pos, len(order))
    if progress_cb is not None:
        progress_cb(len(order), len(order))
    return edges


if __name__ == "__main__":
    import os
    import shutil
    import tempfile

    import audio  # for audio_support() only: the extras gate below

    ok, missing = audio.audio_support()
    assert ok, f"audio extras missing: {missing} ({audio.INSTALL_HINT})"
    import numpy as np

    import audiotest

    td = os.path.realpath(tempfile.mkdtemp())
    try:
        tune = audiotest.synth_melody(5, 30)      # 30 s: over MIN_SECONDS
        other = audiotest.synth_melody(6, 30)
        short = audiotest.synth_melody(5, 10)     # same tune, under MIN_SECONDS
        a = audiotest.make(os.path.join(td, "a.mp3"), tune, kind="mp3", kbps=192)
        b = audiotest.make(os.path.join(td, "b.mp3"), tune, kind="mp3", kbps=128)
        c = audiotest.make(os.path.join(td, "c.mp3"), other, kind="mp3", kbps=192)
        s = audiotest.make(os.path.join(td, "s.mp3"), short, kind="mp3", kbps=192)

        fa, fb, fc = fingerprint(a), fingerprint(b), fingerprint(c)
        assert fa.dtype == np.uint8 and fa.shape[1] == 12, (fa.dtype, fa.shape)
        # same tune, different encoding: high; different tune: low
        assert similarity(fa, fb) > 0.8, similarity(fa, fb)
        assert similarity(fa, fc) < 0.5, similarity(fa, fc)
        # the coarse summary must not drop what the fine matcher would accept
        assert float(coarse_vector(fa) @ coarse_vector(fb)) > 0.55
        # duration window: 3 s or 3 %, whichever is bigger
        assert duration_tolerance(10.0) == 3.0 and duration_tolerance(300.0) == 9.0

        items = []
        for p in (a, b, c, s):
            chroma, seconds = analyse(p)
            items.append({"duration": seconds, "chroma": chroma})
        edges = find_matches(items, threshold=0.8)
        pairs = {(i, j) for i, j, _s in edges}
        assert all(i < j for i, j, _s in edges), edges
        assert (0, 1) in pairs, pairs             # the re-encode pair matches
        assert (0, 2) not in pairs, pairs         # an unrelated tune does not
        assert not any(3 in (i, j) for i, j in pairs), pairs   # the 10 s track never participates
        assert all(_s >= 0.8 for _i, _j, _s in edges), edges

        # a pre-set cancel flag stops the search before any pair is compared
        flag = threading.Event()
        flag.set()
        assert find_matches(items, threshold=0.8, cancel_flag=flag) == []
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print("fingerprint self-test OK")
