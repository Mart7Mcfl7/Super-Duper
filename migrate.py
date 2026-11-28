"""One-time migration of data from the old "Duplicate File Finder" locations.

Before the rename to Super Duper the app never set its application name, so
Qt stored its data in ``~/.local/share/gui.py/`` (Undo log, music cache, crash
log) and its settings in ``~/.config/DupeFinder/DuplicateFileFinder.conf``.

Migration is copy-only and never overwrites: the old files stay where they are
as a backup, and anything already present in the new location wins.
"""
from __future__ import annotations

import os
import shutil

DATA_FILES = ("trash-log.txt", "audio-cache.sqlite", "crash.log")


def migrate_data(old_dir: str, new_dir: str) -> list[str]:
    """Copy the old app data files into new_dir. Returns the names copied."""
    copied: list[str] = []
    if not os.path.isdir(old_dir) or os.path.abspath(old_dir) == os.path.abspath(new_dir):
        return copied
    for name in DATA_FILES:
        src = os.path.join(old_dir, name)
        dst = os.path.join(new_dir, name)
        if os.path.isfile(src) and not os.path.lexists(dst):
            os.makedirs(new_dir, exist_ok=True)
            tmp = dst + ".migrating"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)  # a half-copied file never appears under the real name
            copied.append(name)
    return copied


def migrate_settings(old_conf: str, new_conf: str) -> bool:
    """Copy the old settings file if there is no new one yet."""
    if not os.path.isfile(old_conf) or os.path.lexists(new_conf):
        return False
    os.makedirs(os.path.dirname(new_conf), exist_ok=True)
    tmp = new_conf + ".migrating"
    shutil.copy2(old_conf, tmp)
    os.replace(tmp, new_conf)
    return True


def migrate_legacy(home: str | None = None) -> list[str]:
    """Run both migrations for the real user directories. Returns what moved."""
    home = home or os.path.expanduser("~")
    share = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    conf = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    done = [f"data:{n}" for n in migrate_data(
        os.path.join(share, "gui.py"), os.path.join(share, "super-duper"))]
    if migrate_settings(os.path.join(conf, "DupeFinder", "DuplicateFileFinder.conf"),
                        os.path.join(conf, "SuperDuper", "SuperDuper.conf")):
        done.append("settings")
    return done


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        home = os.path.join(td, "home")
        old = os.path.join(home, ".local", "share", "gui.py")
        os.makedirs(old)
        os.makedirs(os.path.join(home, ".config", "DupeFinder"))
        for n, body in (("trash-log.txt", "undo"), ("audio-cache.sqlite", "cache")):
            with open(os.path.join(old, n), "w") as f:
                f.write(body)
        oldconf = os.path.join(home, ".config", "DupeFinder", "DuplicateFileFinder.conf")
        with open(oldconf, "w") as f:
            f.write("[General]\nfolders=a\n")
        env = {k: os.environ.pop(k) for k in ("XDG_DATA_HOME", "XDG_CONFIG_HOME") if k in os.environ}
        try:
            r = migrate_legacy(home)
            assert sorted(r) == ["data:audio-cache.sqlite", "data:trash-log.txt", "settings"], r
            new = os.path.join(home, ".local", "share", "super-duper")
            assert open(os.path.join(new, "trash-log.txt")).read() == "undo"
            assert os.path.isfile(os.path.join(old, "trash-log.txt")), "old copy must remain"
            # Second run: nothing to do, and existing new data is never overwritten.
            with open(os.path.join(new, "trash-log.txt"), "w") as f:
                f.write("newer")
            assert migrate_legacy(home) == []
            assert open(os.path.join(new, "trash-log.txt")).read() == "newer"
            assert not [n for n in os.listdir(new) if n.endswith(".migrating")]
            # Nothing old at all: no-op, no directories created.
            assert migrate_legacy(os.path.join(td, "empty")) == []
            assert not os.path.exists(os.path.join(td, "empty", ".local"))
        finally:
            os.environ.update(env)
    print("migrate self-test OK")
