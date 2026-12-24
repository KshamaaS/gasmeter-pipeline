"""
Where clips come from: plain .mp4 files, or .mp4 files inside .tar / .zip archives (read in place,
nothing is unpacked to disk).

A clip is identified by a text id:
  plain file            /Volumes/DRIVE/footage/2026-05-01/1777644001000-60000-allday.mp4
  inside an archive     /Volumes/DRIVE/2026-05-04.tar::2026-05-04/1777915897264-60000-allday.mp4@1536+15268810
                        (archive :: member name @ byte offset + size; "@zip" for compressed zip members)

ffmpeg reads an archive member directly with its "subfile" protocol (a byte range of the archive is read as
if it were a separate file). Compressed zip members are copied to a temporary file first.
"""
import json
import os
import re
import shutil
import struct
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

SEP = "::"
ARCHIVE_EXT = (".tar", ".zip")


# ------------------------------------------------------------------ ids

def is_member(cid):
    return SEP in str(cid)


def parts(cid):
    """(archive path, member name, offset, size, kind) for an archive member; kind = 'raw' or 'zip'."""
    archive, rest = str(cid).split(SEP, 1)
    member, _, loc = rest.rpartition("@")
    if loc == "zip":
        return archive, member, None, None, "zip"
    off, _, size = loc.partition("+")
    return archive, member, int(off), int(size), "raw"


def name(cid):
    """File name of the clip (no folders), e.g. 1777644001000-60000-allday.mp4."""
    if is_member(cid):
        return parts(cid)[1].rsplit("/", 1)[-1]
    return Path(cid).name


def stem(cid):
    n = name(cid)
    return n[:-4] if n.lower().endswith(".mp4") else n


def folder(cid):
    """Name of the folder the clip sits in (inside the archive for members)."""
    if is_member(cid):
        archive, member = parts(cid)[:2]
        bits = member.split("/")
        return bits[-2] if len(bits) > 1 else Path(archive).stem
    return Path(cid).parent.name


def size_bytes(cid):
    if is_member(cid):
        p = parts(cid)
        if p[4] == "raw":
            return p[3]
        with zipfile.ZipFile(p[0]) as z:
            return z.getinfo(p[1]).file_size
    return Path(cid).stat().st_size


def short(cid):
    """Readable name for messages: archive file name and clip name."""
    if is_member(cid):
        return f"{Path(parts(cid)[0]).name} > {name(cid)}"
    return str(cid)


# ------------------------------------------------------------------ reading

@contextmanager
def ffmpeg_input(cid):
    """What to pass to ffmpeg -i for this clip (use inside a with block)."""
    if not is_member(cid):
        yield str(cid)
        return
    archive, member, off, size, kind = parts(cid)
    if kind == "raw":
        yield f"subfile,,start,{off},end,{off + size},,:{archive}"
        return
    tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    try:
        with zipfile.ZipFile(archive) as z, z.open(member) as src:
            shutil.copyfileobj(src, tmp, 1 << 20)
        tmp.close()
        yield tmp.name
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


# ------------------------------------------------------------------ finding clips

def _scan_tar(path):
    """Members of a tar archive without reading their data. Returns (clips, problems)."""
    clips, problems = [], []
    total = path.stat().st_size
    n = 0
    try:
        with tarfile.open(path, "r:") as tf:
            while True:
                try:
                    m = tf.next()
                except tarfile.ReadError as e:
                    problems.append(f"archive ends unexpectedly after {n} files ({e}); anything after this point "
                                    f"is missing from this copy")
                    break
                if m is None:
                    break
                n += 1
                if not m.isfile() or not m.name.lower().endswith(".mp4"):
                    continue
                if m.offset_data + m.size > total:
                    have = max(0, total - m.offset_data)
                    problems.append(f"{m.name}: cut off at the end of the archive (only {have / 1e6:.1f} of "
                                    f"{m.size / 1e6:.1f} MB present); the archive is incomplete")
                clips.append(f"{path}{SEP}{m.name}@{m.offset_data}+{m.size}")
    except (tarfile.ReadError, OSError) as e:
        problems.append(f"cannot be opened as a tar archive ({e})")
    return clips, problems


def _scan_zip(path):
    clips, problems = [], []
    try:
        with zipfile.ZipFile(path) as z, open(path, "rb") as fh:
            for info in z.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".mp4"):
                    continue
                if info.compress_type == zipfile.ZIP_STORED:
                    fh.seek(info.header_offset)
                    head = fh.read(30)
                    if len(head) < 30 or head[:4] != b"PK\x03\x04":
                        problems.append(f"{info.filename}: damaged entry in the archive")
                        continue
                    n_len, x_len = struct.unpack("<HH", head[26:30])
                    off = info.header_offset + 30 + n_len + x_len
                    clips.append(f"{path}{SEP}{info.filename}@{off}+{info.file_size}")
                else:
                    clips.append(f"{path}{SEP}{info.filename}@zip")
    except (zipfile.BadZipFile, OSError) as e:
        problems.append(f"cannot be opened as a zip archive ({e}); the file may be incomplete")
    return clips, problems


def scan_archive(path, cache_dir=None):
    """Clip ids inside one archive, and any problems found. Cached by path, size and date."""
    path = Path(path)
    st = path.stat()
    key = re.sub(r"[^A-Za-z0-9]+", "_", str(path)) + f"_{st.st_size}_{int(st.st_mtime)}.json"
    if cache_dir:
        cf = Path(cache_dir) / key
        if cf.exists():
            d = json.loads(cf.read_text())
            return d["clips"], d["problems"]
    clips, problems = (_scan_tar if path.suffix.lower() == ".tar" else _scan_zip)(path)
    if cache_dir:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        (Path(cache_dir) / key).write_text(json.dumps({"clips": clips, "problems": problems}))
    return clips, problems


def discover(roots, cache_dir=None, log=print):
    """All clips under the given folders / archives.
    Returns (list of (clip id, camera name)), list of (file, problem))."""
    found, problems, seen = [], [], set()
    dupes = 0
    for root in roots:
        root = Path(root)
        if root.is_file():
            items = [root] if root.suffix.lower() in ARCHIVE_EXT + (".mp4",) else []
            base = root.parent
        else:
            items = sorted(p for p in root.rglob("*")
                           if p.is_file() and p.suffix.lower() in ARCHIVE_EXT + (".mp4",)
                           and not p.name.startswith("._"))
            base = root
        for item in items:
            rel_dirs = list(item.relative_to(base).parts[:-1])
            if item.suffix.lower() == ".mp4":
                ids, probs = [str(item)], []
                inner = {str(item): []}
            else:
                log(f"Reading the list of clips inside {item.name} ...")
                ids, probs = scan_archive(item, cache_dir)
                problems += [(str(item), p) for p in probs]
                inner = {c: parts(c)[1].split("/")[:-1] for c in ids}
                if not ids and not probs:
                    problems.append((str(item), "archive contains no .mp4 clips"))
            for c in ids:
                n = name(c)
                if n in seen:
                    dupes += 1
                    continue
                seen.add(n)
                d = rel_dirs + inner[c]
                cam = d[0] if len(d) >= 2 else base.name
                found.append((c, cam))
    if dupes:
        log(f"Skipping {dupes} clip(s) found more than once (same file name in several places).")
    return found, problems
