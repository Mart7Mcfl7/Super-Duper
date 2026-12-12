"""Network shares and removable drives as ordinary folders. Standard library only.

On Linux a desktop mounts a network share (SMB, SFTP, ...) as a folder under
/run/user/<id>/gvfs/, and removable drives under /run/media/<user>/. This module
helps people reach them from the folder pickers: shortcuts for the sidebar, and a
way to turn the address a file manager shows (smb://nas.local/share/folder) into
the folder path where that share is mounted. It never sees or stores a password.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import Optional
from urllib.parse import unquote, urlsplit, urlunsplit


def gvfs_root(uid: Optional[int] = None) -> str:
    return f"/run/user/{os.getuid() if uid is None else uid}/gvfs"


def shortcut_paths(gvfs: Optional[str] = None) -> list[str]:
    """Existing folders worth a sidebar shortcut: mounted shares, removable drives, /mnt, /media."""
    if not sys.platform.startswith("linux"):
        return []
    gvfs = gvfs_root() if gvfs is None else gvfs
    out = []
    if os.path.isdir(gvfs):
        out.append(gvfs)
        try:
            out.extend(os.path.join(gvfs, n) for n in sorted(os.listdir(gvfs))
                       if os.path.isdir(os.path.join(gvfs, n)))
        except OSError:
            pass
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    for base in (f"/run/media/{user}" if user else "", "/media", "/mnt"):
        if base and os.path.isdir(base):
            out.append(base)
    return out


_NETWORK_FS = ("cifs", "smb3", "smbfs", "nfs", "nfs4", "afs", "ncpfs", "fuse.sshfs", "fuse.gvfsd-fuse",
               "fuse.rclone", "davfs", "fuse.davfs2", "9p")

# The mount table is read from /proc and cached, but NOT frozen forever: a
# share mounted after the first use must become visible (it used to need an
# app restart). Invalidation is a TTL — cheap (one /proc/self/mounts read per
# TTL at most) and it also catches mounts done OUTSIDE the app (file manager)
# — plus an explicit refresh right after try_mount, so a share mounted through
# the app is seen immediately.
MOUNT_CACHE_TTL = 30.0  # seconds
_mounts_cache: Optional[list] = None
_mounts_cached_at: float = 0.0


def _invalidate_mounts() -> None:
    """Drop the cached mount table (call after anything that could mount)."""
    global _mounts_cache, _mounts_cached_at
    _mounts_cache = None
    _mounts_cached_at = 0.0


def _mount_table() -> list:
    """[(mount point, filesystem type)], longest mount point first (cached)."""
    global _mounts_cache, _mounts_cached_at
    now = time.monotonic()
    if _mounts_cache is None or now - _mounts_cached_at >= MOUNT_CACHE_TTL:
        rows = []
        try:
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    f = line.split()
                    if len(f) >= 3:
                        rows.append((f[1].replace("\\040", " "), f[2]))
        except OSError:
            pass
        _mounts_cache = sorted(rows, key=lambda r: -len(r[0]))
        _mounts_cached_at = now
    return _mounts_cache


def is_network_path(path: str) -> bool:
    """True when the file lives on a network share (reading it is slow and costs bandwidth)."""
    if not sys.platform.startswith("linux"):
        return False
    real = os.path.abspath(path)
    if real.startswith(gvfs_root() + os.sep):
        return True
    for mount, fstype in _mount_table():
        if real == mount or real.startswith(mount.rstrip("/") + "/"):
            return fstype in _NETWORK_FS
    return False


def _parse_entry(name: str) -> dict:
    """'smb-share:server=nas,share=disk1,user=bob' -> {'kind': 'smb-share', 'server': 'nas', ...}"""
    kind, _, rest = name.partition(":")
    info = {"kind": kind}
    for part in rest.split(","):
        key, _, value = part.partition("=")
        if key:
            info[key] = unquote(value)
    return info


def clean_url(url: str) -> str:
    """The address without any password (a password in a command line is visible to other users)."""
    parts = urlsplit(url.strip())
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        netloc = f"{userinfo.split(':', 1)[0]}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def resolve_location(text: str, gvfs: Optional[str] = None) -> tuple:
    """(folder path or None, message). Maps smb://host/share/sub/folder to where it is mounted."""
    gvfs = gvfs_root() if gvfs is None else gvfs
    text = text.strip()
    if not text:
        return None, "Type or paste an address such as smb://nas.local/share/Folder"
    if text.startswith("/"):
        return (text, "") if os.path.isdir(text) else (None, f"That folder does not exist: {text}")
    parts = urlsplit(text)
    if parts.scheme not in ("smb", "sftp"):
        return None, ("Only smb:// and sftp:// addresses can be used here. "
                      "Open anything else in your file manager and add its folder with Add Folder.")
    host = (parts.hostname or "").lower()
    segments = [unquote(s) for s in parts.path.split("/") if s]
    if not host or (parts.scheme == "smb" and not segments):
        return None, "The address needs a server and, for smb://, a share name: smb://server/share/folder"
    if parts.scheme == "smb":
        share, rest = segments[0], segments[1:]
    else:
        share, rest = None, segments
    try:
        entries = sorted(os.listdir(gvfs))
    except OSError:
        entries = []
    for name in entries:
        info = _parse_entry(name)
        if parts.scheme == "smb" and info.get("kind") == "smb-share":
            same = info.get("server", "").lower() == host and info.get("share", "").lower() == share.lower()
        elif parts.scheme == "sftp" and info.get("kind") == "sftp":
            same = info.get("host", "").lower() == host
        else:
            same = False
        if same:
            path = os.path.join(gvfs, name, *rest)
            if os.path.isdir(path):
                return path, ""
            return None, f"{text} is mounted, but that folder was not found inside it."
    return None, (f"{host} is not mounted yet. Open it once in your file manager (it asks for the "
                  f"password there), or run:  gio mount {clean_url(text)}")


def try_mount(url: str, timeout: float = 25.0) -> bool:
    """Ask GNOME/KDE's gio to mount the address. Works without a prompt only when the password
    is already saved by the desktop; otherwise it fails and the caller explains how to mount it."""
    gio = shutil.which("gio")
    if not gio:
        return False
    try:
        done = subprocess.run([gio, "mount", clean_url(url)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        # A mount attempt may have changed the world (success or failure):
        # refresh the cached mount table so is_network_path sees it at once.
        _invalidate_mounts()
    return done.returncode == 0


if __name__ == "__main__":
    import tempfile

    td = tempfile.mkdtemp()
    try:
        g = os.path.join(td, "gvfs")
        os.makedirs(os.path.join(g, "smb-share:server=nas.local,share=Disk 1,user=bob", "Stuff", "Models"))
        os.makedirs(os.path.join(g, "sftp:host=pi.local,user=pi", "home"))
        path, msg = resolve_location("smb://bob@NAS.local/Disk%201/Stuff/Models", gvfs=g)
        assert path and path.endswith(os.path.join("Stuff", "Models")) and not msg, (path, msg)
        assert resolve_location("smb://nas.local/disk 1", gvfs=g)[0], "share and host match ignoring case and user"
        assert resolve_location("sftp://pi.local/home", gvfs=g)[0].endswith("home")
        p, m = resolve_location("smb://other.local/share/x", gvfs=g)
        assert p is None and "not mounted" in m and "gio mount smb://other.local/share/x" in m, m
        p, m = resolve_location("smb://bob@nas.local/Disk%201/Missing", gvfs=g)
        assert p is None and "not found" in m, m
        assert resolve_location("ftp://x/y", gvfs=g)[0] is None
        assert resolve_location("smb://nas.local", gvfs=g)[0] is None, "an smb address needs a share"
        assert resolve_location("", gvfs=g)[0] is None
        assert resolve_location(td)[0] == td and resolve_location(td + "/nope")[0] is None
        assert clean_url("smb://bob:secret@nas.local/Disk 1?x=1") == "smb://bob@nas.local/Disk 1", "password removed"
        assert "secret" not in resolve_location("smb://bob:secret@other.local/s/x", gvfs=g)[1], "never echo a password"
        assert is_network_path(gvfs_root() + "/smb-share:server=x,share=y/a.stl"), "gvfs paths are network"
        assert not is_network_path(td + "/a.stl"), "a local temp file is not network"
        sc = shortcut_paths(gvfs=g)
        assert g in sc and any("smb-share" in s for s in sc), sc

        # the mount table is cached but NOT frozen: a fresh cache is reused,
        # an expired TTL and an explicit invalidation force a re-read, so a
        # share mounted later (by this app or the file manager) becomes seen.
        _mounts_cache = [("fake-mount", "ext4")]
        _mounts_cached_at = time.monotonic()
        assert _mount_table() == [("fake-mount", "ext4")], "fresh cache must be reused"
        _mounts_cached_at -= MOUNT_CACHE_TTL + 1
        assert ("fake-mount", "ext4") not in _mount_table(), "expired TTL must re-read"
        _mounts_cache = [("fake-mount", "ext4")]
        _mounts_cached_at = time.monotonic()
        _invalidate_mounts()
        assert ("fake-mount", "ext4") not in _mount_table(), "invalidation must re-read"
    finally:
        import shutil as _sh
        _sh.rmtree(td, ignore_errors=True)
    print("netfolders self-test OK")
