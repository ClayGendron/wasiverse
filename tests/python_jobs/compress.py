"""Golden job: bz2, lzma, zstd, tarfile and zipfile. Usage: compress.py <data dir> <out dir>.

Each output is round-tripped, and its length and SHA-256 are printed, so the compressed bytes
themselves must equal native's. libzstd's version is printed first: a different library would
change its hash. Working files go in the data directory; the output directory stays empty,
because every file there is compared byte for byte."""

import bz2
import hashlib
import io
import lzma
import os
import shutil
import sys
import tarfile
import zipfile

from compression import zstd

data_dir, out_dir = sys.argv[1], sys.argv[2]
print(f"versions python={sys.version_info[0]}.{sys.version_info[1]}")
print("libzstd", ".".join(map(str, zstd.zstd_version_info)))


def show(name, blob, original):
    print(name, len(blob), hashlib.sha256(blob).hexdigest()[:32], "round-trip", original)


with open(os.path.join(data_dir, "sales.csv"), "rb") as fh:
    csv = fh.read()
# Text that compresses well, then bytes that do not (a hash chain), so both coders' paths run.
noise = b"".join(hashlib.sha256(i.to_bytes(4, "little")).digest() for i in range(2048))
payload = csv * 40 + bytes(range(256)) * 32 + noise
print("payload", len(payload), hashlib.sha256(payload).hexdigest()[:32])

blob = bz2.compress(payload, 9)
show("bz2 level 9", blob, bz2.decompress(blob) == payload)
blob = lzma.compress(payload)
show("xz preset 6 crc64", blob, lzma.decompress(blob) == payload)
chain = [
    {"id": lzma.FILTER_DELTA, "dist": 4},
    {"id": lzma.FILTER_LZMA2, "preset": 6},
]
blob = lzma.compress(payload, format=lzma.FORMAT_RAW, filters=chain)
show(
    "raw delta+lzma2",
    blob,
    lzma.decompress(blob, format=lzma.FORMAT_RAW, filters=chain) == payload,
)

# A tar archive with fixed metadata, written to a file, read back and extracted.
members = {"a/sales.csv": csv, "a/b/noise.bin": noise, "a/empty.txt": b""}
path = os.path.join(data_dir, "archive.tar.xz")
with tarfile.open(path, "w:xz") as tar:
    for name, content in members.items():
        info = tarfile.TarInfo(name)
        info.size, info.mtime, info.mode = len(content), 1767225600, 0o644
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        tar.addfile(info, io.BytesIO(content))
with open(path, "rb") as fh:
    blob = fh.read()
target = os.path.join(data_dir, "extract")
with tarfile.open(path, "r:*") as tar:
    names = tar.getnames()
    tar.extractall(target, filter="data")
same = all(
    open(os.path.join(target, name), "rb").read() == content for name, content in members.items()
)
show("tar.xz", blob, same and names == list(members))
shutil.rmtree(target)
os.remove(path)

# zip members compressed with bzip2 and LZMA, with a fixed date.
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    for kind, method in (("bzip2", zipfile.ZIP_BZIP2), ("lzma", zipfile.ZIP_LZMA)):
        info = zipfile.ZipInfo(f"{kind}.bin", date_time=(2026, 1, 1, 0, 0, 0))
        info.compress_type = method
        z.writestr(info, payload)
with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
    same = all(z.read(n) == payload for n in ("bzip2.bin", "lzma.bin"))
show("zip bzip2+lzma", buf.getvalue(), same)

blob = zstd.compress(payload, level=3)
show("zstd level 3", blob, zstd.decompress(blob) == payload)
