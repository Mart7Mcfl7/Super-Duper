"""Helpers that generate test audio (synthetic melodies, re-encodes).

Used by the self-tests of audio.py / fingerprint.py / music.py. Needs the audio
extras (av, numpy). Not imported by the application itself.
"""

from __future__ import annotations

from fractions import Fraction

import av
import numpy as np

av.logging.set_level(av.logging.FATAL)

_SCALE = [0, 2, 4, 5, 7, 9, 11]  # major scale degrees


def synth_melody(seed: int, seconds: float = 30.0, sr: int = 44100) -> np.ndarray:
    """A reproducible "tune": notes of a random melody with harmonics, as float32 mono.

    Different seeds give different melodies (different notes, rhythm and key).
    """
    rng = np.random.default_rng(seed)
    key = int(rng.integers(0, 12))
    samples = np.zeros(int(seconds * sr), dtype=np.float64)
    t = 0.0
    while t < seconds:
        length = float(rng.choice([0.25, 0.375, 0.5, 0.75]))
        degree = int(rng.choice(_SCALE))
        octave = int(rng.integers(0, 3))
        midi = 57 + key + degree + 12 * octave          # around A3..A5
        freq = 440.0 * 2 ** ((midi - 69) / 12)
        n0, n1 = int(t * sr), min(int((t + length) * sr), len(samples))
        if n1 > n0:
            x = np.arange(n1 - n0) / sr
            env = np.minimum(1.0, x * 40) * np.exp(-x * 2.5)
            tone = sum(a * np.sin(2 * np.pi * freq * k * x) for k, a in ((1, 1.0), (2, 0.5), (3, 0.25)))
            samples[n0:n1] += env * tone
        t += length
    samples /= max(np.abs(samples).max(), 1e-9)
    return (0.8 * samples).astype(np.float32)


def encode(samples: np.ndarray, sr: int, path: str, codec: str = "libmp3lame",
           bit_rate: int | None = None, container: str | None = None) -> None:
    """Encode float32 mono samples to a file with PyAV (mp3/flac/aac/wma/wav)."""
    with av.open(path, "w", format=container) as out:
        stream = out.add_stream(codec, rate=sr)
        stream.layout = "mono"
        if bit_rate:
            stream.bit_rate = bit_rate
        ctx = stream.codec_context
        resampler = av.AudioResampler(format=ctx.format, layout="mono", rate=sr)
        frame_size = ctx.frame_size or 4096
        pcm = np.clip(samples, -1.0, 1.0)
        for i in range(0, len(pcm), frame_size):
            frame = av.AudioFrame.from_ndarray(
                pcm[i:i + frame_size].reshape(1, -1).astype(np.float32), format="flt", layout="mono"
            )
            frame.sample_rate = sr
            frame.pts = i
            frame.time_base = Fraction(1, sr)
            for rf in resampler.resample(frame):
                for packet in stream.encode(rf):
                    out.mux(packet)
        for rf in resampler.resample(None):
            for packet in stream.encode(rf):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)


def make(path: str, samples: np.ndarray, sr: int = 44100, kind: str = "mp3", kbps: int = 192) -> str:
    """Write samples as mp3 / flac / m4a / wma / wav, choosing codec and container."""
    spec = {
        "mp3": ("libmp3lame", "mp3", kbps * 1000),
        "flac": ("flac", "flac", None),
        "m4a": ("aac", "mp4", kbps * 1000),
        "wma": ("wmav2", "asf", kbps * 1000),
        "wav": ("pcm_s16le", "wav", None),
    }[kind]
    encode(samples, sr, path, codec=spec[0], bit_rate=spec[2], container=spec[1])
    return path
