"""Audio awareness for the duplicate file finder.

  * which files are music, and are the optional packages installed?
  * tags / duration / bitrate (mutagen, optional)
  * "same audio, ignore tags": an exact hash of just the audio data, so a
    retagged, renamed or re-art'd copy of the same file is still found
  * which copy to keep (lossless > higher bitrate > tagged > ...)

Importing this module never fails: the optional packages (av, numpy, mutagen)
are only imported when needed. See requirements-audio.txt.
"""

from __future__ import annotations

import os
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import blake3

INSTALL_HINT = "pip install -r requirements-audio.txt"

AUDIO_EXTS = {
    ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wma",
    ".wav", ".aif", ".aiff", ".wv", ".ape",
}
LOSSLESS_EXTS = {".flac", ".wav", ".aif", ".aiff", ".wv", ".ape"}
CHUNK = 1024 * 1024


def is_audio(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in AUDIO_EXTS


def audio_support() -> tuple[bool, list[str]]:
    """(all optional packages present, names of the missing ones)."""
    missing = []
    for module, package in (("av", "av"), ("numpy", "numpy"), ("mutagen", "mutagen")):
        try:
            __import__(module)
        except Exception:
            missing.append(package)
    return not missing, missing


# --- tags, duration, bitrate ---------------------------------------------------

def _first(tags, *keys) -> str:
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:
            continue
        if value:
            if isinstance(value, (list, tuple)):
                value = value[0] if value else ""
            text = str(getattr(value, "value", value)).strip()
            if text:
                return text
    return ""


def read_info(path: str) -> dict:
    """Format, duration (s), bitrate (kbps), lossless flag and artist/title/album.

    Never raises: unreadable or tag-less files just give empty fields.
    """
    ext = os.path.splitext(path)[1].lower()
    info = {
        "format": ext[1:].upper(), "duration": 0.0, "bitrate": 0,
        "lossless": ext in LOSSLESS_EXTS, "artist": "", "title": "", "album": "",
    }
    try:
        import mutagen

        mf = mutagen.File(path, easy=True) or mutagen.File(path)
        if mf is None:
            return info
        meta = getattr(mf, "info", None)
        if meta is not None:
            info["duration"] = float(getattr(meta, "length", 0) or 0)
            info["bitrate"] = int((getattr(meta, "bitrate", 0) or 0) // 1000)
            if str(getattr(meta, "codec", "")).lower().startswith("alac"):
                info["lossless"] = True
            if info["lossless"] and not info["bitrate"] and info["duration"] > 0:
                info["bitrate"] = int(os.path.getsize(path) * 8 / info["duration"] / 1000)
        tags = mf.tags
        if tags is not None:
            info["artist"] = _first(tags, "artist", "Author", "TPE1", "\xa9ART")
            info["title"] = _first(tags, "title", "Title", "TIT2", "\xa9nam")
            info["album"] = _first(tags, "album", "WM/AlbumTitle", "TALB", "\xa9alb")
    except Exception:
        pass
    return info


# --- exact audio hash, ignoring tags -------------------------------------------

def _syncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _skip_id3v2(f, pos: int) -> int:
    """Position after any ID3v2 tag(s) starting at pos."""
    while True:
        f.seek(pos)
        head = f.read(10)
        if len(head) < 10 or head[:3] != b"ID3":
            return pos
        size = _syncsafe(head[6:10]) + 10
        if head[5] & 0x10:  # footer present
            size += 10
        pos += size


def payload_span(path: str) -> Optional[tuple[str, int, int]]:
    """Locate just the audio data of a file: (kind, start, end), or None.

    mp3: between the ID3v2 tag and the trailing ID3v1 / APEv2 tags.
    flac: after the metadata blocks. m4a: the mdat atom. wav: the data chunk.
    Other formats return None (they are handled by the sound fingerprint).
    """
    ext = os.path.splitext(path)[1].lower()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if ext == ".mp3":
                start = _skip_id3v2(f, 0)
                end = size
                # One read of the last 160 bytes holds an ID3v1 tag (128) and
                # the footer (32) of an APEv2 tag: one disk seek, not two.
                f.seek(max(0, size - 160))
                tail = f.read(160)
                if end - start >= 128 and len(tail) >= 128 and tail[-128:-125] == b"TAG":
                    end -= 128
                    tail = tail[:-128]
                if end - start >= 32 and len(tail) >= 32 and tail[-32:-24] == b"APETAGEX":
                    foot = tail[-32:]
                    tag_size = struct.unpack("<I", foot[12:16])[0]
                    flags = struct.unpack("<I", foot[20:24])[0]
                    end -= tag_size + (32 if flags & 0x80000000 else 0)
                return ("mp3", start, end) if end > start else None
            if ext == ".flac":
                pos = _skip_id3v2(f, 0)
                f.seek(pos)
                if f.read(4) != b"fLaC":
                    return None
                pos += 4
                while True:
                    f.seek(pos)
                    block = f.read(4)
                    if len(block) < 4:
                        return None
                    length = int.from_bytes(block[1:4], "big")
                    pos += 4 + length
                    if block[0] & 0x80:
                        break
                return ("flac", pos, size) if size > pos else None
            if ext == ".m4a":
                pos = 0
                while pos + 8 <= size:
                    f.seek(pos)
                    head = f.read(16)
                    atom = struct.unpack(">I", head[:4])[0]
                    kind = head[4:8]
                    header = 8
                    if atom == 1:
                        atom = struct.unpack(">Q", head[8:16])[0]
                        header = 16
                    elif atom == 0:
                        atom = size - pos
                    if atom < header:
                        return None
                    if kind == b"mdat":
                        return ("m4a", pos + header, min(pos + atom, size))
                    pos += atom
                return None
            if ext == ".wav":
                f.seek(0)
                if f.read(4) != b"RIFF":
                    return None
                f.seek(12)
                pos = 12
                while pos + 8 <= size:
                    f.seek(pos)
                    head = f.read(8)
                    if len(head) < 8:
                        return None
                    length = struct.unpack("<I", head[4:8])[0]
                    if head[:4] == b"data":
                        return ("wav", pos + 8, min(pos + 8 + length, size))
                    pos += 8 + length + (length & 1)
                return None
    except (OSError, struct.error):
        return None
    return None


def hash_span(path: str, start: int, end: int) -> str:
    h = blake3.blake3()
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start
        while remaining > 0:
            chunk = f.read(min(CHUNK, remaining))
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
    return h.hexdigest()


def exact_audio_groups(
    entries,
    workers: int = 4,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
    layout_progress_cb: Optional[Callable[[int, int], None]] = None,
) -> list[list]:
    """Group files whose audio data is byte-identical, ignoring tags.

    Only files whose audio part has the same length are hashed, so most of a
    big library is never read. Hard links of one file are not duplicates.
    Returns lists of FileEntry (2+ each). Formats without a known layout
    (ogg, wma, ...) are skipped here.
    """
    def cancelled() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    spans = {}
    total_files = len(entries)
    for n, e in enumerate(entries, start=1):
        if cancelled():
            return []
        span = payload_span(e.path) if is_audio(e.name) else None
        if span:
            spans[e.path] = (e, span)
        if layout_progress_cb is not None and (n % 200 == 0 or n == total_files):
            layout_progress_cb(n, total_files)
    buckets: dict[tuple, list] = {}
    for e, (kind, start, end) in spans.values():
        buckets.setdefault((kind, end - start), []).append(e)
    todo = [e for members in buckets.values() if len(members) >= 2 for e in members]
    total, done = len(todo), 0
    digests: dict[str, str] = {}

    def work(e):
        kind, start, end = spans[e.path][1]
        return e, hash_span(e.path, start, end)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for e, digest in pool.map(lambda x: _safe(work, x), todo):
            done += 1
            if digest:
                digests[e.path] = digest
            if progress_cb is not None:
                progress_cb(done, total, e.path)
            if cancelled():
                pool.shutdown(cancel_futures=True)
                return []
    by_hash: dict[tuple, list] = {}
    for e, (kind, start, end) in spans.values():
        if e.path in digests:
            by_hash.setdefault((kind, end - start, digests[e.path]), []).append(e)
    groups = []
    for members in by_hash.values():
        seen, unique = set(), []
        for e in members:  # drop hard links of the same file
            try:
                st = os.stat(e.path)
                key = (st.st_dev, st.st_ino)
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                unique.append(e)
        if len(unique) >= 2:
            groups.append(unique)
    return groups


def _safe(fn, arg):
    try:
        return fn(arg)
    except OSError:
        return arg, None


# --- which copy to keep -------------------------------------------------------

def keeper_key(info: dict, mtime: float, path: str) -> tuple:
    """Sort key: the smallest is the suggested keeper.

    Lossless first; WITHIN a class the better encode wins - for lossy files
    that is the higher bitrate. Bitrate is deliberately NOT compared between
    two lossless files: there it only measures how hard the compressor worked
    (a 1200 kbps FLAC is the same music, less compressed), so two FLACs fall
    through to the criteria below instead of letting the compression level
    decide. Then: properly tagged, then longer, then the older file, then path
    (so the choice is deterministic).
    """
    lossless = bool(info.get("lossless"))
    tagged = bool(info.get("artist") and info.get("title"))
    return (
        not lossless,
        -int(info.get("bitrate") or 0) if not lossless else 0,
        not tagged,
        -round(float(info.get("duration") or 0)),
        mtime,
        path,
    )


def suggest_keeper(files: list[dict]) -> int:
    """Index of the file to keep, for dicts with keys info, mtime, path."""
    best = min(range(len(files)), key=lambda i: keeper_key(files[i]["info"], files[i]["mtime"], files[i]["path"]))
    return best


if __name__ == "__main__":
    import shutil
    import sys
    import tempfile

    from scanner import scan

    ok, missing = audio_support()
    assert ok, f"audio extras missing: {missing} ({INSTALL_HINT})"
    import mutagen
    from mutagen.id3 import ID3, TIT2, TPE1

    import audiotest

    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        def folder(name):
            p = os.path.join(tmp, name)
            os.makedirs(p)
            return p

        tune = audiotest.synth_melody(1, 12)
        other = audiotest.synth_melody(2, 12)
        a = audiotest.make(os.path.join(folder("a"), "Song One.mp3"), tune, kind="mp3", kbps=192)
        b = os.path.join(folder("b"), "completely different name.mp3")
        shutil.copy(a, b)
        # retag b: new ID3v2 tag text, plus an ID3v1 tag appended
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Renamed " * 30))
        tags.add(TPE1(encoding=3, text="Some Artist"))
        tags.save(b, v2_version=3)
        with open(b, "ab") as fh:
            fh.write(b"TAG" + b"\0" * 125)
        c = audiotest.make(os.path.join(folder("c"), "other tune.mp3"), other, kind="mp3", kbps=192)
        d = audiotest.make(os.path.join(folder("d"), "same tune re-encoded 128.mp3"), tune, kind="mp3", kbps=128)
        f1 = audiotest.make(os.path.join(folder("e"), "lossless.flac"), tune, kind="flac")
        f2 = os.path.join(folder("f"), "lossless copy.flac")
        shutil.copy(f1, f2)
        mf = mutagen.File(f2)
        mf["title"] = "Different tag text " * 20
        mf.save()
        m1 = audiotest.make(os.path.join(folder("g"), "x.m4a"), tune, kind="m4a", kbps=128)
        m2 = os.path.join(folder("h"), "y.m4a")
        shutil.copy(m1, m2)
        mm = mutagen.File(m2)
        mm["\xa9nam"] = ["A long new title " * 10]
        mm.save()
        w1 = audiotest.make(os.path.join(folder("i"), "w.wav"), tune, kind="wav")
        w2 = os.path.join(folder("j"), "w copy.wav")
        shutil.copy(w1, w2)
        lone = audiotest.make(os.path.join(folder("k"), "lonely.mp3"), audiotest.synth_melody(9, 9), kind="mp3")

        assert os.path.getsize(a) != os.path.getsize(b), "retagging must change the file size"
        for path, kind in ((a, "mp3"), (b, "mp3"), (f1, "flac"), (f2, "flac"), (m1, "m4a"), (m2, "m4a"), (w1, "wav")):
            span = payload_span(path)
            assert span and span[0] == kind and span[2] > span[1], (path, span)
        sa, sb = payload_span(a), payload_span(b)
        assert sa[2] - sa[1] == sb[2] - sb[1], "audio length must not depend on the tags"
        assert hash_span(a, sa[1], sa[2]) == hash_span(b, sb[1], sb[2])
        assert payload_span(os.path.join(tmp, "nope.mp3")) is None
        # APEv2 footer (no header, no items) and APEv2 + ID3v1 together are tags too
        ape = b"APETAGEX" + struct.pack("<IIII", 2000, 32, 0, 0) + b"\0" * 8
        for suffix in (ape, ape + b"TAG" + b"\0" * 125):
            c_ = os.path.join(tmp, "a", "with_ape.mp3")
            shutil.copy(a, c_)
            with open(c_, "ab") as fh:
                fh.write(suffix)
            sc = payload_span(c_)
            assert hash_span(c_, sc[1], sc[2]) == hash_span(a, sa[1], sa[2]), "APEv2 / ID3v1 tail must be ignored"
            os.remove(c_)
        tiny = os.path.join(tmp, "a", "tiny.mp3")
        open(tiny, "wb").write(b"\xff\xfb" * 20)      # shorter than any tag: must not crash
        assert payload_span(tiny) == ("mp3", 0, 40)
        os.remove(tiny)

        entries, _ = scan([tmp], set())
        events = []
        groups = exact_audio_groups(entries, progress_cb=lambda d_, t, p: events.append((d_, t)))
        sets = sorted(sorted(os.path.basename(e.path) for e in g) for g in groups)
        print("exact groups:", sets)
        assert sets == sorted(sorted(g) for g in [
            ["Song One.mp3", "completely different name.mp3"],
            ["lossless.flac", "lossless copy.flac"],
            ["x.m4a", "y.m4a"],
            ["w.wav", "w copy.wav"],
        ]), sets
        names = {os.path.basename(e.path) for g in groups for e in g}
        assert "other tune.mp3" not in names and "same tune re-encoded 128.mp3" not in names and "lonely.mp3" not in names
        assert events and events[-1][0] == events[-1][1]
        # hard links are not duplicates
        os.link(a, os.path.join(tmp, "a", "hardlink.mp3"))
        entries2, _ = scan([tmp], set())
        g2 = [sorted(os.path.basename(e.path) for e in g) for g in exact_audio_groups(entries2)]
        assert ["Song One.mp3", "completely different name.mp3"] in g2 or ["completely different name.mp3", "hardlink.mp3"] in g2, g2
        assert not any(set(("Song One.mp3", "hardlink.mp3")) <= set(g) for g in g2), "hard links are one file"

        # info
        i1, i2 = read_info(a), read_info(b)
        assert i1["format"] == "MP3" and i1["duration"] > 11 and i1["bitrate"] > 150, i1
        assert i2["title"].startswith("Renamed") and i2["artist"] == "Some Artist", i2
        assert read_info(f1)["lossless"] and read_info(m1)["format"] == "M4A"
        assert read_info(os.path.join(tmp, "nope.mp3"))["duration"] == 0.0     # never raises

        # keeper ranking: lossless beats mp3; 192k beats 128k; tagged beats untagged
        files = [
            {"info": read_info(d), "mtime": 1.0, "path": d},
            {"info": read_info(f1), "mtime": 5.0, "path": f1},
            {"info": read_info(a), "mtime": 0.5, "path": a},
        ]
        assert files[suggest_keeper(files)]["path"] == f1
        sub = [files[0], files[2]]   # 128k mp3 vs 192k mp3
        assert sub[suggest_keeper(sub)]["path"] == a
        # between two lossless files the compression level must NOT decide: a
        # "higher bitrate" FLAC is just less compressed, so the tagged copy wins
        pair = [
            {"info": {"lossless": True, "bitrate": 1200, "artist": "", "title": "",
                      "duration": 10.0}, "mtime": 1.0, "path": "/x/heavy.flac"},
            {"info": {"lossless": True, "bitrate": 700, "artist": "A", "title": "T",
                      "duration": 10.0}, "mtime": 2.0, "path": "/x/light.flac"},
        ]
        assert pair[suggest_keeper(pair)]["path"] == "/x/light.flac"
        assert is_audio("X.MP3") and not is_audio("x.jpg") and not is_audio("x.old")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("AUDIO SELFTEST OK")
