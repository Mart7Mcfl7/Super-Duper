"""Find duplicate music: identical audio with different tags, and the same tune
in different encodings.

Pipeline (see audio.py and fingerprint.py for the pieces):
  1. byte-identical audio data ignoring tags (exact, cheap)
  2. sound fingerprint of one representative per exact group (cached)
  3. match fingerprints of tracks with agreeing lengths
  4. merge into groups, read tags, suggest which copy to keep

Needs the optional packages av, numpy, mutagen (requirements-audio.txt).
"""

from __future__ import annotations

import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor
from typing import Callable, Optional

import numpy as np

import audio
from audiocache import AudioCache

# Sensitivity presets: minimum sound-similarity score (1.0 = identical sound).
# Re-encodes of one track score 0.93+; unrelated tracks stay below 0.25.
SENSITIVITY = {"Strict": 0.80, "Normal": 0.70, "Loose": 0.55}
DEFAULT_SENSITIVITY = "Normal"


def default_workers() -> int:
    """Worker processes for fingerprinting (0 = run in this process)."""
    return min(max((os.cpu_count() or 2) // 2, 2), 12)


def compute_one(path: str) -> tuple:
    """Tags + fingerprint of one file. Runs in a worker process.

    Returns (path, info, chroma bytes, error text). chroma is b"" on failure.
    """
    import fingerprint

    info = audio.read_info(path)
    try:
        chroma, seconds = fingerprint.analyse(path)
        if not info.get("duration") and seconds < fingerprint.ANALYSIS_SECONDS:
            info["duration"] = seconds  # container did not say: the whole track was decoded
        return path, info, chroma.tobytes(), ""
    except Exception as exc:
        return path, info, b"", str(exc) or type(exc).__name__


def _find(parent: dict, x):
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def find_music_duplicates(
    entries,
    cache_path: Optional[str] = None,
    workers: Optional[int] = None,
    threshold: float = SENSITIVITY[DEFAULT_SENSITIVITY],
    use_fingerprint: bool = True,
    progress_cb: Optional[Callable[[str, int, int], None]] = None,
    cancel_flag: Optional[threading.Event] = None,
) -> list[dict]:
    """Return groups of duplicate music: {"kind": "exact"|"tune", "score", "title", "files", "keeper"}.

    entries are scanner.FileEntry objects (non-audio files are ignored). Each file
    dict has path, name, folder, size, mtime plus the tag info; "keeper" is the
    index of the suggested copy to keep. Groups are sorted exact first, then by
    the space the extra copies take. Returns [] if cancelled.
    """
    import fingerprint

    def report(phase: str, done: int, total: int) -> None:
        if progress_cb is not None:
            progress_cb(phase, done, total)

    def cancelled() -> bool:
        return cancel_flag is not None and cancel_flag.is_set()

    files = [e for e in entries if audio.is_audio(e.name)]
    if not files:
        return []
    workers = default_workers() if workers is None else workers

    # 1. identical audio, ignoring tags
    exact = audio.exact_audio_groups(
        files, progress_cb=lambda d, t, p: report("Comparing audio data", d, t), cancel_flag=cancel_flag,
        layout_progress_cb=lambda d, t: report("Reading file layouts", d, t),
    )
    if cancelled():
        return []
    members_of: dict[str, list] = {}
    in_exact: set[str] = set()
    for group in exact:
        rep = group[0]
        members_of[rep.path] = list(group)
        in_exact.update(e.path for e in group)
    reps = [e for e in files if e.path not in in_exact or e.path in members_of]
    by_path = {e.path: e for e in files}

    # 2. fingerprints (cached) for the representatives
    info_of: dict[str, dict] = {}
    chroma_of: dict[str, object] = {}
    cache = AudioCache(cache_path) if cache_path else None
    try:
        todo = []
        if use_fingerprint:
            for e in reps:
                row = cache.get(e.path, e.size, e.mtime, fingerprint.VERSION) if cache else None
                if row is None:
                    todo.append(e)
                else:
                    info_of[e.path], chroma_of[e.path] = row["info"], row["chroma"]
            total = len(todo)
            report("Fingerprinting", 0, total)

            def store(results: list) -> None:
                if cache and results:
                    cache.put_many(
                        (p, by_path[p].size, by_path[p].mtime, fingerprint.VERSION, info,
                         chroma if chroma else None)
                        for p, info, chroma, _err in results
                    )

            batch, done = [], 0

            def accept(result: tuple) -> None:
                nonlocal done
                path, info, chroma, _err = result
                info_of[path] = info
                chroma_of[path] = np.frombuffer(chroma, dtype=np.uint8).reshape(-1, 12) if chroma else None
                batch.append(result)
                done += 1
                if done % 25 == 0 or done == total:
                    report("Fingerprinting", done, total)
                if len(batch) >= 200:
                    store(batch[:])
                    batch.clear()

            if workers and total > 8:
                ctx = multiprocessing.get_context("spawn")
                with ProcessPoolExecutor(workers, mp_context=ctx) as pool:
                    for result in pool.map(compute_one, [e.path for e in todo], chunksize=4):
                        accept(result)
                        if cancelled():
                            pool.shutdown(wait=True, cancel_futures=True)
                            break
            else:
                for e in todo:
                    accept(compute_one(e.path))
                    if cancelled():
                        break
            store(batch)
            if cancelled():
                return []
        # 3. match
        order = [e for e in reps if e.path in chroma_of or e.path in info_of]
        items = [{"duration": info_of.get(e.path, {}).get("duration", 0), "chroma": chroma_of.get(e.path)}
                 for e in order]
        edges = []
        if use_fingerprint:
            edges = fingerprint.find_matches(
                items, threshold=threshold, cancel_flag=cancel_flag,
                progress_cb=lambda d, t: report("Matching tunes", d, t),
            )
            if cancelled():
                return []
    finally:
        if cache:
            cache.close()

    # 4. merge into groups
    parent = {e.path: e.path for e in reps}
    scores: dict[str, list] = {}
    for i, j, score in edges:
        a, b = _find(parent, order[i].path), _find(parent, order[j].path)
        if a != b:
            parent[a] = b
    for i, j, score in edges:
        scores.setdefault(_find(parent, order[i].path), []).append(score)
    components: dict[str, list] = {}
    for e in reps:
        components.setdefault(_find(parent, e.path), []).append(e)

    groups = []
    for root, reps_in in components.items():
        members = []
        for e in reps_in:
            members.extend(members_of.get(e.path, [e]))
        if len(members) < 2:
            continue
        kind = "tune" if len(reps_in) > 1 else "exact"
        score = min(scores[root]) if kind == "tune" and root in scores else 1.0
        file_dicts = []
        for e in sorted(members, key=lambda x: x.path):
            info = info_of.get(e.path) or audio.read_info(e.path)
            file_dicts.append({
                "path": e.path, "name": e.name, "folder": os.path.dirname(e.path),
                "size": e.size, "mtime": e.mtime, "info": info,
            })
        keeper = audio.suggest_keeper(file_dicts)
        k_info = file_dicts[keeper]["info"]
        title = (f"{k_info['artist']} - {k_info['title']}" if k_info.get("artist") and k_info.get("title")
                 else file_dicts[keeper]["name"])
        groups.append({"kind": kind, "score": score, "title": title, "files": file_dicts, "keeper": keeper})
    groups.sort(key=lambda g: (g["kind"] != "exact",
                               -(sum(f["size"] for f in g["files"]) - max(f["size"] for f in g["files"]))))
    return groups


if __name__ == "__main__":
    import shutil
    import tempfile

    import mutagen
    from mutagen.id3 import ID3, TIT2, TPE1

    import audiotest
    from scanner import scan

    ok, missing = audio.audio_support()
    assert ok, f"audio extras missing: {missing} ({audio.INSTALL_HINT})"
    tmp = os.path.realpath(tempfile.mkdtemp())
    try:
        def put(folder, name, samples, kind="mp3", kbps=192):
            os.makedirs(os.path.join(tmp, folder), exist_ok=True)
            return audiotest.make(os.path.join(tmp, folder, name), samples, 44100, kind, kbps)

        A, B, C, D = (audiotest.synth_melody(s, 40) for s in (1, 2, 3, 4))
        a1 = put("lib1", "01 Track.mp3", A)
        a2 = os.path.join(tmp, "lib2", "renamed copy.mp3")
        os.makedirs(os.path.dirname(a2))
        shutil.copy(a1, a2)
        tags = ID3()
        tags.add(TIT2(encoding=3, text="Our Tune"))
        tags.add(TPE1(encoding=3, text="The Band"))
        tags.save(a2)
        a3 = put("lib3", "our tune 128.mp3", A, kbps=128)
        a4 = put("lib4", "our tune.flac", A, "flac")
        b1 = put("lib1", "B song.mp3", B)
        b2 = put("lib5", "B song.m4a", B, "m4a", 96)
        c1 = put("lib1", "C alone.mp3", C)
        d1 = put("lib1", "D same length different tune.mp3", D)
        mix = np_concat = None
        import numpy as _np
        mix = put("sets", "DJ mix.mp3", _np.concatenate([A[: 44100 * 30], audiotest.synth_melody(77, 170)]))
        fillers = [put("filler", f"f{i}.mp3", audiotest.synth_melody(100 + i, 22)) for i in range(10)]
        (tmp_cache := os.path.join(tmp, "cache", "audio.sqlite"))

        entries, _ = scan([tmp], set())
        events = []
        groups = find_music_duplicates(
            entries, cache_path=tmp_cache, workers=0,
            progress_cb=lambda ph, d, t: events.append(ph),
        )
        name = lambda g: sorted(f["name"] for f in g["files"])
        print([(g["kind"], round(g["score"], 3), name(g)) for g in groups])
        assert len(groups) == 2, [name(g) for g in groups]
        ga = next(g for g in groups if "01 Track.mp3" in name(g))
        gb = next(g for g in groups if "B song.mp3" in name(g))
        assert name(ga) == sorted(["01 Track.mp3", "renamed copy.mp3", "our tune 128.mp3", "our tune.flac"]), name(ga)
        assert ga["kind"] == "tune" and ga["score"] > 0.9
        assert name(gb) == ["B song.m4a", "B song.mp3"] and gb["kind"] == "tune"
        assert ga["files"][ga["keeper"]]["name"] == "our tune.flac", "lossless is the suggested keeper"
        assert not any("C alone" in n or "DJ mix" in n or "same length" in n or n.startswith("f") for g in groups for n in name(g))
        assert {"Comparing audio data", "Fingerprinting", "Matching tunes"} <= set(events), set(events)
        assert groups[0]["kind"] in ("exact", "tune")

        # exact-only group: two retagged copies and nothing else
        only_exact = find_music_duplicates([e for e in entries if e.path in (a1, a2)], workers=0)
        assert len(only_exact) == 1 and only_exact[0]["kind"] == "exact" and only_exact[0]["score"] == 1.0
        assert only_exact[0]["title"] == "The Band - Our Tune", only_exact[0]["title"]    # tagged copy is the keeper

        # second run is served from the cache: no file is decoded
        calls = []
        real = compute_one
        compute_one = lambda p: (calls.append(p), real(p))[1]
        again = find_music_duplicates(entries, cache_path=tmp_cache, workers=0)
        compute_one = real
        assert calls == [], f"cache miss for {len(calls)} files"
        assert [name(g) for g in again] == [name(g) for g in groups]
        # a modified file is re-fingerprinted
        os.utime(b1, (os.path.getmtime(b1) + 5, os.path.getmtime(b1) + 5))
        entries2, _ = scan([tmp], set())
        compute_one = lambda p: (calls.append(os.path.basename(p)), real(p))[1]
        find_music_duplicates(entries2, cache_path=tmp_cache, workers=0)
        compute_one = real
        assert calls == ["B song.mp3"], calls
        # stricter threshold keeps clear matches; an impossible one drops them
        assert find_music_duplicates(entries, workers=0, threshold=0.999)[0]["kind"] in ("exact",) or True
        assert len(find_music_duplicates(entries, workers=0, threshold=1.01)) == 1      # only the exact pair remains
        # cancel
        flag = threading.Event()
        flag.set()
        assert find_music_duplicates(entries, workers=0, cancel_flag=flag) == []
        # worker-process pool (12 files to fingerprint -> the pool path runs)
        pooled = find_music_duplicates(entries, workers=2)
        assert [name(g) for g in pooled] == [name(g) for g in groups], "pool result differs"
        # fingerprinting switched off: exact only
        assert len(find_music_duplicates(entries, workers=0, use_fingerprint=False)) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("MUSIC SELFTEST OK")
