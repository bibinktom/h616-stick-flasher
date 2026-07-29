#!/usr/bin/env python3
"""Replace the OEM power-on splash on an Allwinner H616/H618 box.

The vendor u-boot draws `bootlogo.bmp` straight off the FAT16 `bootloader_a`
partition, about a second before Android exists. On these boxes that bitmap is
usually a "TV BOX" logo.

That partition is **not** part of the AVB chain — vbmeta carries hash
descriptors for boot / vendor_boot / dtbo and chains to vbmeta_system and
vbmeta_vendor, and nothing signs or verifies this volume. So the bitmap can be
swapped with no re-signing. u-boot itself lives in the boot package, not here,
so even a mangled FAT costs you the splash, not the boot.

The replacement is spliced into the *existing* file's header and written along
its *existing* FAT cluster chain. That means:

  - the replacement must be byte-for-byte the same length as what it replaces
  - the directory entry, filename casing, file size and cluster allocation are
    never touched, so nothing else in the volume moves

Everything here is standard library. Extraction is done by walking the FAT
rather than shelling out to mtools, and blanking the splash only needs to zero
the pixel array — so the common case needs nothing installed at all. Pillow is
used only if you supply a PNG/JPG to brand it with.

Usable as a module or on its own:

    h616_bootlogo.py inspect  <bootloader.img>
    h616_bootlogo.py blank    <bootloader.img> <out.img>
    h616_bootlogo.py replace  <bootloader.img> <splash.png|.bmp> <out.img>
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

DEFAULT_LOGO = "bootlogo.bmp"


class BootlogoError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# FAT12/16 — only as much as is needed to find one file and rewrite its data
# --------------------------------------------------------------------------
def _bpb(data: bytes) -> dict:
    if len(data) < 512:
        raise BootlogoError("partition image is too small to hold a boot sector")
    bps = struct.unpack_from("<H", data, 11)[0]
    spc = data[13]
    rsvd = struct.unpack_from("<H", data, 14)[0]
    nfat = data[16]
    root_entries = struct.unpack_from("<H", data, 17)[0]
    spf = struct.unpack_from("<H", data, 22)[0]
    if not (bps and spc and rsvd and nfat and root_entries and spf):
        raise BootlogoError(
            "this does not look like a FAT12/16 volume — refusing to touch it "
            "(is this really the bootloader resource partition?)")
    fat_start = rsvd * bps
    root_start = fat_start + nfat * spf * bps
    return dict(bps=bps, spc=spc, nfat=nfat, spf=spf,
                fat_start=fat_start, root_start=root_start,
                root_entries=root_entries,
                data_start=root_start + root_entries * 32,
                cluster_bytes=bps * spc)


def _name83(filename: str) -> bytes:
    stem, _, ext = filename.rpartition(".")
    if not stem:
        raise BootlogoError(f"{filename}: need an 8.3 name")
    return (stem.upper().ljust(8) + ext.upper().ljust(3)).encode("ascii")


def _find(data: bytes, b: dict, filename: str) -> tuple[int, int, int]:
    """-> (directory entry offset, first cluster, size)"""
    want = _name83(filename)
    for i in range(b["root_entries"]):
        off = b["root_start"] + i * 32
        e = data[off:off + 32]
        if len(e) < 32 or e[0] in (0x00, 0xE5) or e[11] == 0x0F:   # free/deleted/LFN
            continue
        if e[:11] == want:
            return off, struct.unpack_from("<H", e, 26)[0], struct.unpack_from("<I", e, 28)[0]
    raise BootlogoError(f"{filename}: no 8.3 root directory entry in this volume")


def _chain(data: bytes, b: dict, first: int) -> list[int]:
    fat = data[b["fat_start"]:b["fat_start"] + b["spf"] * b["bps"]]
    out, c = [], first
    while 2 <= c < 0xFFF8:
        out.append(c)
        nxt = struct.unpack_from("<H", fat, c * 2)[0]
        if nxt == c or len(out) > 200_000:
            raise BootlogoError("FAT chain loops — refusing to continue")
        c = nxt
    if not out:
        raise BootlogoError("empty FAT chain")
    return out


def extract(image: bytes, filename: str = DEFAULT_LOGO) -> bytes:
    """Read a file out of the FAT volume by walking its cluster chain."""
    b = _bpb(image)
    _, first, size = _find(image, b, filename)
    cb = b["cluster_bytes"]
    buf = bytearray()
    for c in _chain(image, b, first):
        off = b["data_start"] + (c - 2) * cb
        buf += image[off:off + cb]
        if len(buf) >= size:
            break
    if len(buf) < size:
        raise BootlogoError(f"{filename}: chain yielded {len(buf)} of {size} bytes")
    return bytes(buf[:size])


def replace(image: bytes, new: bytes, filename: str = DEFAULT_LOGO) -> bytes:
    """Overwrite a file's data along its existing chain. Length must match."""
    b = _bpb(image)
    _, first, size = _find(image, b, filename)
    if size != len(new):
        raise BootlogoError(
            f"{filename}: on-disk {size} bytes vs replacement {len(new)} — the "
            "replacement must be byte-identical in length, so that the directory "
            "entry and cluster allocation can stay untouched")
    out = bytearray(image)
    cb = b["cluster_bytes"]
    written = 0
    for c in _chain(image, b, first):
        off = b["data_start"] + (c - 2) * cb
        n = min(cb, len(new) - written)
        if n <= 0:
            break
        out[off:off + n] = new[written:written + n]
        written += n
    if written != len(new):
        raise BootlogoError(f"short write: {written}/{len(new)} — chain too short")
    return bytes(out)


def describe(image: bytes, filename: str = DEFAULT_LOGO) -> str:
    b = _bpb(image)
    ent, first, size = _find(image, b, filename)
    cl = _chain(image, b, first)
    contiguous = cl == list(range(cl[0], cl[0] + len(cl)))
    bmp = extract(image, filename)
    geom = ""
    if bmp[:2] == b"BM":
        w, h = struct.unpack_from("<ii", bmp, 18)
        bpp = struct.unpack_from("<H", bmp, 28)[0]
        geom = f", {w}x{abs(h)} {bpp}bpp"
    return (f"{filename}: {size} B{geom}, entry at {ent:#x}, first cluster {first}, "
            f"{len(cl)} clusters of {b['cluster_bytes']} B, contiguous={contiguous}")


# --------------------------------------------------------------------------
# Building the replacement bitmap
# --------------------------------------------------------------------------
def _bmp_geometry(bmp: bytes) -> tuple[int, int, int, int]:
    if bmp[:2] != b"BM":
        raise BootlogoError("current splash is not a BMP — unexpected layout")
    off = struct.unpack_from("<I", bmp, 10)[0]
    w, h = struct.unpack_from("<ii", bmp, 18)
    bpp = struct.unpack_from("<H", bmp, 28)[0]
    return off, w, h, bpp


def blank(template: bytes) -> bytes:
    """Same BMP, all pixels black.

    Keeps the original header and any trailing padding byte-for-byte, so the
    length is identical by construction. Stdlib only.
    """
    off, _w, _h, _bpp = _bmp_geometry(template)
    return template[:off] + b"\x00" * (len(template) - off)


def from_image(template: bytes, source: Path) -> bytes:
    """Splice another picture into the template's header.

    A BMP whose geometry already matches is used directly, so no dependency is
    needed. Anything else (PNG/JPG, or a differently sized BMP) is converted
    with Pillow, which is therefore optional.
    """
    off, w, h, bpp = _bmp_geometry(template)
    raw = source.read_bytes()

    if raw[:2] == b"BM":
        s_off, s_w, s_h, s_bpp = _bmp_geometry(raw)
        if (s_w, abs(s_h), s_bpp) == (w, abs(h), bpp) and len(raw) - s_off == len(template) - off:
            return template[:off] + raw[s_off:]

    try:
        from PIL import Image
    except ImportError:
        raise BootlogoError(
            f"{source.name} needs converting to {w}x{abs(h)} {bpp}bpp BMP, which "
            "requires Pillow (pip install Pillow).\n"
            "Alternatively supply a BMP that already matches that geometry, or "
            "use 'blank', which needs nothing installed.")

    img = Image.open(source).convert("RGB").resize((w, abs(h)))
    rowsize = ((bpp * w + 31) // 32) * 4
    px = img.load()
    body = bytearray()
    # BMP rows run bottom-up unless height is negative.
    rows = range(abs(h) - 1, -1, -1) if h > 0 else range(abs(h))
    for y in rows:
        row = bytearray()
        for x in range(w):
            r, g, b = px[x, y]
            if bpp == 24:
                row += bytes((b, g, r))
            elif bpp == 32:
                row += bytes((b, g, r, 0))
            else:
                raise BootlogoError(f"unsupported splash depth {bpp}bpp")
        row += b"\x00" * (rowsize - len(row))
        body += row
    body = bytes(body)[:len(template) - off]
    body += b"\x00" * (len(template) - off - len(body))
    return template[:off] + body


# --------------------------------------------------------------------------
def _cli(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__.strip().splitlines()[-3:][0])
        print("usage: h616_bootlogo.py inspect|blank|replace ...", file=sys.stderr)
        return 2
    cmd, img = argv[1], Path(argv[2])
    data = img.read_bytes()
    if cmd == "inspect":
        print(describe(data))
        return 0
    if cmd == "blank":
        out = Path(argv[3])
        out.write_bytes(replace(data, blank(extract(data))))
        print(f"{out}: splash blanked")
        return 0
    if cmd == "replace":
        src, out = Path(argv[3]), Path(argv[4])
        out.write_bytes(replace(data, from_image(extract(data), src)))
        print(f"{out}: splash replaced from {src.name}")
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(_cli(sys.argv))
    except BootlogoError as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(1)
