#!/usr/bin/env python3
"""Engine behind h616-flash.py (terminal) and h616-flash-gui.py (GUI).

Flashes the `super` and `vbmeta` partitions of an Allwinner H616/H618 Android
TV box by two routes:

  USB / FEL   for a box that will not boot. Sets the RTC boot-mode flag over
              FEL and warm-resets the stock bootloader into fastboot.
  Network     for a box that still boots and has adb over the LAN, with root.

Everything that decides whether a write is safe lives here, so the two front
ends cannot drift apart. Put no logic in the front ends.

Rules baked in, each learned by breaking something:

1. Never issue a second fastboot command while a flash is running — not even
   `fastboot devices`. Polling it mid-transfer wedges the session: the device
   stays *enumerated* but stops answering. Session._flashing enforces this.
2. `fastboot devices` proves only that USB enumeration works; it answers
   cheerfully on a dead session. To tell a live bootloader from a wedged one,
   use a command that round-trips (`getvar`, with a timeout).
3. A raw multi-GB image hangs this bootloader. It must be converted to sparse.
4. `/` IS system_a, and system_a lives inside `super`. If `/` is mounted rw the
   live ext4 flushes its journal into the bytes you are writing — the read-back
   hash then changes on every read and the old filesystem's metadata lands on
   top of the new image. Force `/` read-only and refuse to write if you cannot.
5. Do not pipe through `sha256sum` inside `adb shell su 0 sh -c` — it hangs.
   dd to a temp file, hash the file, delete it.
"""

from __future__ import annotations

import glob
import hashlib
import os
import re
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# Hardware constants. See docs/fel-recovery.md for where these come from.
# --------------------------------------------------------------------------
FEL_VID = "1f3a"
FEL_PID = "efe8"          # mask-ROM FEL
FASTBOOT_PID = "1010"     # Android fastboot

# Boot-mode command channel: an RTC general-purpose register the stock
# bootloader reads at start. addr = rtc_base + gpr_offset + 4*gpr_cur_pos
#                                 = 0x07000000 + 0x100 + 4*6
RTC_BOOTMODE_REG = 0x07000118
BOOTMODE_FASTBOOT = 0x5F   # 0x59 debug, 0x5A efex, 0x5C recovery, 0x5F fastboot

# watchdog@30090a0 — `xfel reset` is unsupported on H616, so drive it directly.
WDOG_CFG = 0x030090B4      # whole-system reset
WDOG_MODE = 0x030090B8     # enable -> fires in ~0.5 s

SPARSE_MAGIC = 0xED26FF3A

# Extents that carry the WiFi/BT stack. Identical bytes between an image and
# what is already on the box means the same driver set.
VENDOR_PARTS = ("vendor_a", "vendor_dlkm_a")

IMAGE_DIR = Path(os.environ.get("H616_IMAGE_DIR", Path.cwd()))

UDEV_RULE_PATH = "/etc/udev/rules.d/99-h616-flasher.rules"
UDEV_RULE = (
    "# Installed by h616-stick-flasher so FEL and fastboot work without sudo.\n"
    f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{FEL_VID}", ATTR{{idProduct}}=="{FEL_PID}", MODE="0666"\n'
    f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{FEL_VID}", ATTR{{idProduct}}=="{FASTBOOT_PID}", MODE="0666"\n'
)

REQUIRED_TOOLS = ["xfel", "sunxi-fel", "fastboot", "adb", "img2simg"]

# The OEM splash u-boot paints ~1 s before the boot animation. It lives on the
# bootloader_a FAT volume, NOT in super — so flashing super never changes it.
SPLASH_CHOICES = ("keep", "blank", "image")

TMP_ON_DEVICE = "/data/local/tmp"


class CommandError(RuntimeError):
    """Something went wrong in a way the operator needs to read."""


# --------------------------------------------------------------------------
# liblp (Android dynamic partitions) — just enough to locate an extent
# --------------------------------------------------------------------------
def lp_extents(path: Path) -> dict[str, tuple[int, int]]:
    """Map partition name -> (byte offset, byte size) inside a raw super image.

    Layout, all little-endian:
      0x0000  4096 reserved
      0x1000  geometry (magic 'gDla')
      0x3000  first metadata slot
    Extents are in 512-byte sectors; target_data is the start sector.
    """
    with open(path, "rb") as f:
        blob = f.read(0x3000 + 1024 * 1024)

    geo = blob[0x1000:0x2000]
    (magic,) = struct.unpack_from("<I", geo, 0)
    if magic != 0x616C4467:
        raise CommandError(f"{path.name} is not a super image (geometry magic {magic:#x})")

    m0 = 0x3000
    hdr = blob[m0:m0 + 256]
    (hmagic,) = struct.unpack_from("<I", hdr, 0)
    if hmagic != 0x414C5030:
        raise CommandError(f"{path.name}: bad liblp metadata magic {hmagic:#x}")
    (header_size,) = struct.unpack_from("<I", hdr, 8)

    # magic(4) major(2) minor(2) header_size(4) header_checksum(32)
    # tables_size(4) tables_checksum(32) then the descriptor table
    doff = 4 + 2 + 2 + 4 + 32 + 4 + 32
    part_off, part_num, part_esz = struct.unpack_from("<III", hdr, doff)
    ext_off, _ext_num, ext_esz = struct.unpack_from("<III", hdr, doff + 12)

    tables = blob[m0 + header_size: m0 + header_size + 1024 * 512]
    out: dict[str, tuple[int, int]] = {}
    for i in range(part_num):
        p = tables[part_off + i * part_esz: part_off + (i + 1) * part_esz]
        name = p[:36].split(b"\x00")[0].decode()
        _attr, first_ext, num_ext, _group = struct.unpack_from("<IIII", p, 36)
        if num_ext == 0:
            continue
        e = tables[ext_off + first_ext * ext_esz: ext_off + (first_ext + 1) * ext_esz]
        num_sectors, _ttype, target_data, _tsrc = struct.unpack_from("<QIQI", e, 0)
        out[name] = (target_data * 512, num_sectors * 512)
    return out


def sha256_file(path: Path, progress=None) -> str:
    h = hashlib.sha256()
    total = max(1, path.stat().st_size)
    done = 0
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return h.hexdigest()


def sha256_region(path: Path, offset: int, size: int) -> str:
    h = hashlib.sha256()
    left = size
    with open(path, "rb") as f:
        f.seek(offset)
        while left > 0:
            chunk = f.read(min(8 << 20, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
    return h.hexdigest()


def vendor_fingerprint(path: Path) -> str:
    """Hash of the WiFi-bearing extents, so two supers can be compared."""
    ext = lp_extents(path)
    h = hashlib.sha256()
    for name in VENDOR_PARTS:
        if name not in ext:
            raise CommandError(f"{path.name} has no {name} extent")
        off, size = ext[name]
        h.update(sha256_region(path, off, size).encode())
    return h.hexdigest()


def is_sparse(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(4)
    return len(head) == 4 and struct.unpack("<I", head)[0] == SPARSE_MAGIC


# --------------------------------------------------------------------------
# USB enumeration straight from sysfs — no pyusb, no lsusb parsing
# --------------------------------------------------------------------------
@dataclass
class UsbDev:
    vid: str
    pid: str
    manufacturer: str
    product: str
    bus: str
    dev: str
    syspath: str

    @property
    def ident(self) -> str:
        return f"{self.vid}:{self.pid}"

    @property
    def kind(self) -> str:
        if self.vid == FEL_VID and self.pid == FEL_PID:
            return "FEL"
        if self.vid == FEL_VID and self.pid == FASTBOOT_PID:
            return "fastboot"
        return ""

    def label(self) -> str:
        name = (self.product or self.manufacturer or "").strip()
        tag = f"  <-- {self.kind}" if self.kind else ""
        return f"{self.ident}  bus{self.bus}/dev{self.dev}  {name}{tag}"


def usb_devices() -> list[UsbDev]:
    out: list[UsbDev] = []
    for d in sorted(glob.glob("/sys/bus/usb/devices/*")):
        def rd(field, _d=d):
            try:
                with open(os.path.join(_d, field)) as f:
                    return f.read().strip()
            except OSError:
                return ""
        vid, pid = rd("idVendor"), rd("idProduct")
        if not vid or not pid:
            continue
        out.append(UsbDev(vid, pid, rd("manufacturer"), rd("product"),
                          rd("busnum"), rd("devnum"), d))
    out.sort(key=lambda u: (u.kind == "", u.bus, u.dev))
    return out


def find_usb(pid: str) -> UsbDev | None:
    for u in usb_devices():
        if u.vid == FEL_VID and u.pid == pid:
            return u
    return None


def usb_writable(dev: UsbDev | None) -> bool:
    if dev is None:
        return False
    try:
        node = f"/dev/bus/usb/{int(dev.bus):03d}/{int(dev.dev):03d}"
    except ValueError:
        return False
    return os.access(node, os.R_OK | os.W_OK)


# --------------------------------------------------------------------------
# Privilege handling. The real fix is the udev rule; sudo is the fallback.
# --------------------------------------------------------------------------
def sudo_n_ok() -> bool:
    try:
        return subprocess.run(["sudo", "-n", "true"], capture_output=True,
                              timeout=5).returncode == 0
    except Exception:
        return False


def priv_wrap(cmd: list[str], needed: bool) -> list[str]:
    if not needed or os.geteuid() == 0:
        return cmd
    if sudo_n_ok():
        return ["sudo", "-n"] + cmd
    if shutil.which("pkexec"):
        return ["pkexec"] + cmd
    return ["sudo"] + cmd


def udev_installed() -> bool:
    return os.path.exists(UDEV_RULE_PATH)


def install_udev(log) -> bool:
    tmp = Path("/tmp/99-h616-flasher.rules")
    tmp.write_text(UDEV_RULE)
    script = (f"cp {tmp} {UDEV_RULE_PATH} && chmod 644 {UDEV_RULE_PATH} && "
              f"udevadm control --reload-rules && udevadm trigger")
    rc, out = run(priv_wrap(["sh", "-c", script], True), timeout=60)
    if out.strip():
        log(out.strip())
    log(f"-- udev rule -> {UDEV_RULE_PATH}" if rc == 0 else f"!! udev install failed (rc={rc})")
    return rc == 0


# --------------------------------------------------------------------------
# Command runners
# --------------------------------------------------------------------------
def run(cmd: list[str], timeout: int | None = 60, priv: bool = False) -> tuple[int, str]:
    full = priv_wrap(cmd, priv)
    try:
        p = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"<timed out after {timeout}s>"
    except FileNotFoundError:
        return 127, f"<{cmd[0]} not found on PATH>"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def stream(cmd: list[str], on_line, priv: bool = False) -> int:
    """Run a command, delivering output a line at a time.

    Splits on \\r as well as \\n — fastboot and dd draw progress with carriage
    returns, so readline() would deliver nothing until the very end.
    """
    full = priv_wrap(cmd, priv)
    try:
        p = subprocess.Popen(full, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, bufsize=0)
    except FileNotFoundError:
        on_line(f"!! {cmd[0]} not found on PATH")
        return 127
    buf = bytearray()
    assert p.stdout is not None
    while True:
        ch = p.stdout.read(1)
        if not ch:
            break
        if ch in b"\r\n":
            if buf.strip():
                on_line(buf.decode(errors="replace").rstrip())
            buf.clear()
        else:
            buf += ch
    if buf.strip():
        on_line(buf.decode(errors="replace").rstrip())
    return p.wait()


def missing_tools() -> list[str]:
    return [t for t in REQUIRED_TOOLS if not shutil.which(t)]


# --------------------------------------------------------------------------
# The session: all state plus every operation
# --------------------------------------------------------------------------
@dataclass
class Session:
    mode: str = "usb"                 # "usb" (FEL/fastboot) or "net" (adb over LAN)
    ip: str = ""
    image: Path | None = None
    vbmeta: Path | None = None
    ref: Path | None = None           # this box's OWN stock super, for the vendor guard
    use_sudo: bool = field(default_factory=lambda: not udev_installed())
    backup: bool = False
    # What to do about the OEM power-on splash. Default "keep": this is a general
    # purpose flasher, so it does not touch anything you did not ask it to.
    splash: str = "keep"
    splash_source: Path | None = None
    backup_dir: Path = field(default_factory=lambda: IMAGE_DIR / "backups")
    allow_vendor_change: bool = False

    image_sha: str | None = None
    image_fp: str | None = None
    chip_ok: bool = False
    chip_reason: str = "no image selected"
    _flashing: bool = False
    # (path, mtime, size) of whatever image_sha/image_fp were computed from, so
    # toggling mode re-runs the guard without re-hashing a multi-GB image.
    _hashed: tuple[str, float, int] | None = None

    # ------------------------------------------------------------- adb
    @property
    def dev(self) -> str:
        return f"{self.ip}:5555" if ":" not in self.ip else self.ip

    def adb(self, *args: str, timeout: int = 60) -> tuple[int, str]:
        rc, out = run(["adb", "-s", self.dev, *args], timeout=timeout)
        return rc, out.replace("\r", "")

    def su(self, *args: str, timeout: int = 60) -> tuple[int, str]:
        """Run as root on the device.

        Args are passed through without a shell, deliberately: piping inside
        `su 0 sh -c` hangs on these boxes.
        """
        return self.adb("shell", "su", "0", *args, timeout=timeout)

    def prop(self, name: str) -> str:
        return self.adb("shell", "getprop", name, timeout=20)[1].strip()

    def connect(self, log) -> None:
        if not self.ip:
            raise CommandError("set the box's IP address first")
        run(["adb", "connect", self.dev], timeout=20)
        for _ in range(10):
            if self.adb("get-state", timeout=15)[1].strip() == "device":
                break
            time.sleep(2)
        if self.adb("get-state", timeout=15)[1].strip() != "device":
            raise CommandError(
                f"{self.dev} not reachable.\n"
                "Enable Developer options -> USB debugging / ADB over network on the box, "
                "and accept the RSA dialog on the TV.")
        if "uid=0" not in self.su("id", timeout=25)[1]:
            raise CommandError("root (su) is not available over adb.\n"
                               "These boxes normally ship userdebug; without root this "
                               "tool cannot write partitions.")
        log(f"-- {self.prop('ro.product.model')} / board={self.prop('ro.product.board')} "
            f"/ Android {self.prop('ro.build.version.release')}")

    def by_name(self, part: str) -> str:
        rc, out = self.su("readlink", "-f", f"/dev/block/by-name/{part}", timeout=25)
        path = out.strip()
        if rc != 0 or not path.startswith("/dev/"):
            raise CommandError(f"could not resolve partition '{part}' by name")
        return path

    def part_size(self, node: str) -> int:
        rc, out = self.su("blockdev", "--getsize64", node, timeout=25)
        try:
            return int(out.strip())
        except ValueError:
            raise CommandError(f"could not read the size of {node}: {out.strip()}")

    def device_region_sha(self, node: str, offset: int, size: int) -> str:
        """sha256 of a byte range of a device partition.

        dd to a temp file then hash it — piping into sha256sum under su hangs.
        """
        tmp = f"{TMP_ON_DEVICE}/.h616region"
        self.su("rm", "-f", tmp, timeout=20)
        rc, out = self.su("dd", f"if={node}", "bs=1M", f"skip={offset}", f"count={size}",
                          "iflag=skip_bytes,count_bytes", f"of={tmp}", timeout=300)
        if rc != 0:
            raise CommandError(f"reading {node} failed: {out.strip()}")
        rc, out = self.su("sha256sum", tmp, timeout=300)
        self.su("rm", "-f", tmp, timeout=20)
        digest = out.strip().split()[0] if out.strip() else ""
        if len(digest) != 64:
            raise CommandError(f"could not hash {node}: {out.strip()}")
        return digest

    def device_vendor_fingerprint(self, node: str, ext: dict[str, tuple[int, int]]) -> str:
        h = hashlib.sha256()
        for name in VENDOR_PARTS:
            off, size = ext[name]
            h.update(self.device_region_sha(node, off, size).encode())
        return h.hexdigest()

    # ------------------------------------------------------------- image
    def verify_image(self, log, prog=lambda p, t: None) -> None:
        """Hash the image, check its sidecar, then run the vendor guard."""
        if self.image is None or not self.image.is_file():
            raise CommandError("select a super image first")
        p = self.image

        st = p.stat()
        stamp = (str(p), st.st_mtime, st.st_size)
        if self._hashed == stamp and self.image_sha and self.image_fp:
            log(f"-- {p.name} already hashed ({self.image_sha[:12]}…)")
        else:
            prog(0, "hashing image…")
            self.image_sha = sha256_file(
                p, lambda d, t: prog(100 * d / t, f"hashing image… {100 * d // t}%"))
            log(f"-- {p.name} sha256 {self.image_sha}")

            sidecar = Path(str(p) + ".sha256")
            if sidecar.exists():
                want = sidecar.read_text().split()[0].strip()
                if want != self.image_sha:
                    self._hashed = None
                    raise CommandError(
                        f"{p.name} does not match its .sha256 sidecar!\n"
                        f"  on disk : {self.image_sha}\n  expected: {want}\n"
                        "Refusing to use it — re-download or rebuild the image.")
                log("-- sidecar .sha256 MATCHES")
            else:
                log("-- no .sha256 sidecar beside the image (integrity unverified)")

            prog(0, "reading the vendor stack…")
            self.image_fp = vendor_fingerprint(p)
            log(f"-- image vendor fingerprint {self.image_fp[:16]}…")
            self._hashed = stamp

        self.chip_ok, self.chip_reason = False, "not checked"

        if self.mode == "net":
            # Best possible check: compare against what is actually on the box.
            self.chip_ok = False
            self.chip_reason = "press Check / connect to compare against the box"
        elif self.ref is None or not str(self.ref):
            self.chip_reason = ("USB/FEL mode cannot ask a dead box what hardware it has — "
                                "select that box's OWN stock super dump as the reference")
        elif not Path(self.ref).is_file():
            self.chip_reason = f"reference dump not found: {self.ref}"
        else:
            ref_fp = vendor_fingerprint(Path(self.ref))
            if ref_fp == self.image_fp:
                self.chip_ok = True
                self.chip_reason = (f"vendor + vendor_dlkm identical to "
                                    f"{Path(self.ref).name} — same driver set")
                log("-- vendor guard: extents identical, safe to flash")
            else:
                self.chip_reason = (f"vendor extents DIFFER from {Path(self.ref).name} "
                                    f"({ref_fp[:12]}… vs {self.image_fp[:12]}…)")
                log("!! vendor guard: extents differ — BLOCKED")
        prog(0, "idle")

    def check_vendor_against_device(self, log) -> None:
        """Network mode's vendor guard: compare the image with the live box."""
        if self.image is None or self.image_fp is None:
            raise CommandError("verify an image first")
        self.connect(log)
        node = self.by_name("super")
        ext = lp_extents(self.image)
        log("-- reading the box's current vendor extents (a few seconds)…")
        dev_fp = self.device_vendor_fingerprint(node, ext)
        log(f"-- box vendor fingerprint   {dev_fp[:16]}…")
        _, mods = self.su("lsmod", timeout=30)
        drivers = " ".join(sorted({m.split()[0] for m in mods.splitlines()[1:] if m.strip()}))
        if drivers:
            log(f"-- loaded modules: {drivers[:120]}")
        if dev_fp == self.image_fp:
            self.chip_ok = True
            self.chip_reason = "vendor + vendor_dlkm identical to what is on the box"
            log("-- vendor guard: identical, safe to flash")
        else:
            self.chip_ok = bool(self.allow_vendor_change)
            self.chip_reason = (
                f"vendor extents DIFFER from the box ({dev_fp[:12]}… vs "
                f"{self.image_fp[:12]}…)"
                + (" — overridden by allow_vendor_change" if self.chip_ok else ""))
            log(("!! " if not self.chip_ok else "-- ") + self.chip_reason)

    def guard_or_die(self) -> None:
        if self.image is None or not self.image.is_file():
            raise CommandError("select a super image first")
        if self.image_sha is None:
            raise CommandError("image not verified yet — verify it first")
        if not self.chip_ok:
            raise CommandError(
                "Vendor guard: " + self.chip_reason + "\n\n"
                "Refusing to flash. `super` contains vendor and vendor_dlkm, which hold "
                "the WiFi/BT drivers. Writing an image built for different hardware "
                "leaves the box with no WiFi — and since the USB ports on these boxes "
                "are host-mode only, no network adb means no way back in short of FEL.\n\n"
                "If you know the change is intended, set allow_vendor_change.")

    # ---------------------------------------------------------- fastboot
    def fastboot(self, args: list[str], timeout: int | None = 60) -> tuple[int, str]:
        if self._flashing:
            raise CommandError("refusing to run a fastboot command during a flash — "
                               "that is what wedges the USB session")
        return run(["fastboot"] + args, timeout=timeout, priv=self.use_sudo)

    def check_unlock(self, log) -> str:
        """Return 'LOCKED', 'UNLOCKED' or 'WEDGED'."""
        if not find_usb(FASTBOOT_PID):
            raise CommandError("no fastboot device on the bus — run FEL → fastboot first")
        rc, out = self.fastboot(["getvar", "unlocked"], timeout=25)
        log(f"-- getvar unlocked -> rc={rc}\n{out.strip()}")
        if "secure mode" in out and "fastboot limited" in out:
            return "LOCKED"
        if rc == 124 or "timed out" in out:
            return "WEDGED"
        return "UNLOCKED"

    def unlock(self, log) -> None:
        if not find_usb(FASTBOOT_PID):
            raise CommandError("no fastboot device on the bus")
        rc, out = self.fastboot(["oem", "unlock"], timeout=60)
        log(f"-- oem unlock -> rc={rc}\n{out.strip()}")
        if rc != 0:
            raise CommandError(f"oem unlock failed (rc={rc}): {out.strip()}")

    # --------------------------------------------------------------- FEL
    def fel_to_fastboot(self, log, prog=lambda p, t: None, dev: UsbDev | None = None) -> None:
        """Ask the stock bootloader to come up in fastboot.

        FEL can write memory and the bootloader reads its boot mode from an RTC
        register, so no write path to eMMC is needed first. The reset must be a
        watchdog warm reset: the RTC domain stays powered across it, whereas
        pulling power clears the flag.
        """
        dev = dev or find_usb(FEL_PID)
        if dev is None or dev.kind != "FEL":
            raise CommandError("no FEL device (1f3a:efe8) on the bus.\n"
                               "Hold the pinhole/reset button, apply power, release after "
                               "~2 s, then rescan.")
        priv = self.use_sudo

        prog(10, "FEL contact…")
        rc, out = run(["sunxi-fel", "version"], timeout=20, priv=priv)
        if rc != 0:
            raise CommandError(f"no FEL contact: {out.strip()}")
        log(f"-- {out.strip()}")

        # Verify the link before trusting it. 0x0 is boot ROM and immutable; do
        # NOT use 0x20000, which is FEL's own scratch area and legitimately changes.
        prog(25, "verifying USB link…")
        a, b = Path("/tmp/.h616_fel_a"), Path("/tmp/.h616_fel_b")
        for target in (a, b):
            rc, out = run(["sunxi-fel", "read", "0x0", "32768", str(target)],
                          timeout=30, priv=priv)
            if rc != 0:
                raise CommandError(f"FEL read failed: {out.strip()}\n"
                                   "Use a rear motherboard port and a short, known-good "
                                   "cable — behind a hub the first bulk write wedges.")
        if a.read_bytes() != b.read_bytes():
            raise CommandError("FEL reads are not stable — bad cable or port. "
                               "Change both and re-enter FEL.")
        log("-- link stable (two reads of boot ROM agree)")

        prog(45, "setting the fastboot boot flag…")
        rc, out = run(["xfel", "write32", hex(RTC_BOOTMODE_REG), hex(BOOTMODE_FASTBOOT)],
                      timeout=20, priv=priv)
        if rc != 0:
            raise CommandError(f"xfel write32 failed: {out.strip()}")
        rc, out = run(["xfel", "read32", hex(RTC_BOOTMODE_REG)], timeout=20, priv=priv)
        if f"{BOOTMODE_FASTBOOT:x}" not in out.lower():
            raise CommandError(f"boot flag did not stick (read back {out.strip()})")
        log(f"-- RTC {RTC_BOOTMODE_REG:#x} = {out.strip()} (fastboot)")

        prog(60, "watchdog reset…")
        run(["xfel", "write32", hex(WDOG_CFG), "0x1"], timeout=20, priv=priv)
        run(["xfel", "write32", hex(WDOG_MODE), "0x1"], timeout=20, priv=priv)
        log("-- watchdog armed; the box resets in ~0.5 s")

        for i in range(40):
            time.sleep(1.5)
            prog(60 + i, f"waiting for fastboot… {int(i * 1.5)}s")
            if find_usb(FASTBOOT_PID):
                log("-- fastboot enumerated")
                prog(100, "fastboot ready")
                return
        raise CommandError("the box never reached fastboot. Pinhole + power back into FEL "
                           "and retry — a power-cycle clears the flag.")

    # ------------------------------------------------------- flash (USB)
    def flash_usb(self, log, prog=lambda p, t: None) -> None:
        self.guard_or_die()
        assert self.image is not None
        if not find_usb(FASTBOOT_PID):
            raise CommandError("no fastboot device — run FEL → fastboot first")

        state = self.check_unlock(log)
        if state == "LOCKED":
            raise CommandError("bootloader is LOCKED — unlock it first")
        if state == "WEDGED":
            raise CommandError("bootloader is not answering (wedged) — re-enter FEL")

        # A raw multi-GB image hangs this bootloader; it must go as sparse chunks.
        sparse_img = self.image
        if not is_sparse(self.image):
            sparse_img = self.image.parent / (self.image.stem + ".sparse.img")
            if sparse_img.exists() and sparse_img.stat().st_mtime > self.image.stat().st_mtime:
                log(f"-- reusing {sparse_img.name}")
            else:
                prog(5, "converting to sparse…")
                log(f"-- img2simg {self.image.name} -> {sparse_img.name}")
                rc, out = run(["img2simg", str(self.image), str(sparse_img)], timeout=1800)
                if rc != 0:
                    raise CommandError(f"img2simg failed: {out.strip()}")

        self._flashing = True
        try:
            if self.vbmeta and Path(self.vbmeta).is_file():
                for slot in ("vbmeta_a", "vbmeta_b"):
                    prog(8, f"writing {slot}…")
                    log(f"== fastboot flash {slot}")
                    rc = stream(priv_wrap(["fastboot", "flash", slot, str(self.vbmeta)],
                                          self.use_sudo), log)
                    if rc != 0:
                        raise CommandError(f"writing {slot} failed (rc={rc})")
            else:
                log("-- no vbmeta selected; skipping (only safe if the box's vbmeta is "
                    "already verity-disabled)")

            prog(10, "writing super…")
            log("== fastboot flash super   (do not touch USB, do not run other commands)")
            chunk_re = re.compile(r"Sending sparse '\w+' (\d+)/(\d+)")

            def on_line(line: str):
                log(line)
                m = chunk_re.search(line)
                if m:
                    cur, tot = int(m.group(1)), int(m.group(2))
                    prog(10 + 88 * cur / tot, f"chunk {cur}/{tot}")

            rc = stream(priv_wrap(["fastboot", "flash", "super", str(sparse_img)],
                                  self.use_sudo), on_line)
            if rc != 0:
                raise CommandError(
                    f"fastboot flash super exited {rc}.\n"
                    "If it hung on the last chunk the USB session wedged — pinhole + "
                    "power back into FEL and flash again. A partly written super is "
                    "replaced wholesale by the next flash.")
        finally:
            self._flashing = False

        prog(100, "flashed")
        log("== super written. POWER-CYCLE the box — `fastboot reboot` hangs on this "
            "bootloader.")
        log("== fastboot cannot read the partition back, so this write is unverified; "
            "once it boots, use Network mode to confirm.")
        if self.splash != "keep":
            log("== the OEM splash was NOT touched: it is spliced into the box's own "
                "bootloader volume, which must be read first, and fastboot cannot read.")
            log("== do it over the network once the box is up (Network mode, or "
                "h616_bootlogo.py directly).")

    # --------------------------------------------------- flash (network)
    def flash_splash(self, log, prog=lambda p, t: None) -> None:
        """Replace the OEM power-on splash on the bootloader resource partition.

        Network only, and deliberately so: the bitmap is spliced into the box's
        OWN bootloader volume along the existing FAT cluster chain, which means
        reading that partition first — and fastboot cannot read. Writing a canned
        bootloader image blind is the kind of guess the vendor guard exists to
        prevent.

        Not fatal on failure. The splash is cosmetic and sits outside the AVB
        chain, so it must never cost you a firmware write.
        """
        if self.splash == "keep":
            return
        import h616_bootlogo as bl

        try:
            node = self.by_name("bootloader_a")
        except CommandError:
            log("!! no bootloader_a partition — leaving the splash alone")
            return
        psize = self.part_size(node)
        work = self.backup_dir / f"bootlogo-{time.strftime('%Y%m%d-%H%M%S')}"
        work.mkdir(parents=True, exist_ok=True)
        orig = work / "bootloader_a.orig.img"

        prog(2, "reading the bootloader partition…")
        log(f"== boot splash: pulling {node} ({psize >> 20} MB) to {work}")
        with open(orig, "wb") as fh:
            proc = subprocess.Popen(["adb", "-s", self.dev, "exec-out", "su", "0",
                                     "dd", f"if={node}", "bs=1M"],
                                    stdout=fh, stderr=subprocess.DEVNULL)
            proc.wait()
        got = orig.stat().st_size
        if got < psize:
            log(f"!! pulled only {got} of {psize} bytes — leaving the splash alone")
            return
        if got > psize:
            # `2>/dev/null` above is the HOST's stderr; the device's dd still
            # prints its "32+0 records in…" summary, which lands in the file and
            # would overrun the partition on the way back.
            log(f"-- trimming {got - psize} trailing byte(s) of dd summary")
            with open(orig, "r+b") as fh:
                fh.truncate(psize)

        image = orig.read_bytes()
        try:
            log("-- " + bl.describe(image))
            template = bl.extract(image)
            if self.splash == "blank":
                new_bmp = bl.blank(template)
            else:
                if not (self.splash_source and Path(self.splash_source).is_file()):
                    log("!! no splash image selected — leaving the splash alone")
                    return
                new_bmp = bl.from_image(template, Path(self.splash_source))
            patched = bl.replace(image, new_bmp)
        except bl.BootlogoError as e:
            log(f"!! boot splash: {e}")
            log("!! leaving the splash alone and continuing with the firmware flash")
            return

        new_img = work / "bootloader_a.new.img"
        new_img.write_bytes(patched)
        want = hashlib.sha256(patched).hexdigest()

        prog(4, "writing the splash…")
        staged = f"{TMP_ON_DEVICE}/bootres.img"
        rc, out = self.adb("push", str(new_img), staged, timeout=300)
        if rc != 0:
            log(f"!! pushing the patched bootloader failed: {out.strip()}")
            return
        targets = [node]
        try:
            targets.append(self.by_name("bootloader_b"))
        except CommandError:
            pass
        for t in targets:
            rc, out = self.su("dd", f"if={staged}", f"of={t}", "bs=1M", timeout=300)
            if rc != 0:
                log(f"!! writing {t} failed: {out.strip()}")
                log(f"!! restore with: adb -s {self.dev} shell su 0 dd of={t} bs=1M < {orig}")
                return
            log(f"-- {t} written")

        back = self.device_region_sha(node, 0, psize)
        self.su("rm", "-f", staged, timeout=30)
        if back != want:
            log(f"!! splash read-back MISMATCH ({back[:12]}… vs {want[:12]}…)")
            log(f"!! restore with: adb -s {self.dev} shell su 0 dd of={node} bs=1M < {orig}")
            return
        log("-- boot splash written and verified")
        log(f"-- rollback (restores the OEM splash): adb -s {self.dev} shell su 0 "
            f"dd of={node} bs=1M < {orig}")

    def flash_net(self, log, prog=lambda p, t: None) -> None:
        """Write super + vbmeta over adb, with a read-back verify.

        Order matters. Everything is written while the box still has network and
        root; nothing here unlocks the bootloader, because unlocking wipes
        userdata and would take the WiFi (and therefore adb) with it.
        """
        self.guard_or_die()
        assert self.image is not None and self.image_sha is not None
        self.connect(log)

        # Splash first: this needs adb + root on a running system, and the box
        # is rebooted at the end of the firmware flash.
        self.flash_splash(log, prog)

        super_dev = self.by_name("super")
        vba = self.by_name("vbmeta_a")
        try:
            vbb = self.by_name("vbmeta_b")
        except CommandError:
            vbb = ""
        log(f"-- super  -> {super_dev}")
        log(f"-- vbmeta -> {vba}{(' , ' + vbb) if vbb else ''}")

        psize = self.part_size(super_dev)
        isize = self.image.stat().st_size
        if psize != isize:
            raise CommandError(
                f"image is {isize} bytes but the super partition is {psize}.\n"
                "Refusing: the read-back verify hashes the whole partition, and a "
                "size mismatch would make a correct write look like a failure.")

        # / IS system_a, and system_a lives inside super. A rw mount means the
        # live ext4 flushes its journal into the bytes being written.
        prog(4, "forcing / read-only…")
        self.su("mount", "-o", "ro,remount", "/", timeout=30)
        mounts = self.su("cat", "/proc/mounts", timeout=30)[1]
        root_opts = ""
        for line in mounts.splitlines():
            f = line.split()
            if len(f) > 3 and f[1] == "/":
                root_opts = f[3]
                break
        if not root_opts.startswith("ro"):
            raise CommandError(
                f"/ is still mounted '{root_opts}'. Writing super now would be corrupted "
                "by ext4 writeback from the running system. Refusing.")
        log("-- / is read-only")

        if self.backup:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            serial = self.adb("get-serialno", timeout=20)[1].strip().replace(":", "-")
            out = self.backup_dir / f"{serial}-super.img"
            log(f"== backing up the current super to {out} (slow — adb exec-out)")
            prog(6, "backing up current super…")
            with open(out, "wb") as fh:
                p = subprocess.Popen(["adb", "-s", self.dev, "exec-out", "su", "0",
                                      "dd", f"if={super_dev}", "bs=4M"],
                                     stdout=fh, stderr=subprocess.DEVNULL)
                p.wait()
            log(f"-- backup done ({out.stat().st_size} bytes)")

        # --- vbmeta
        if self.vbmeta and Path(self.vbmeta).is_file():
            prog(8, "writing vbmeta…")
            log("== writing vbmeta to both slots")
            rc, out = self.adb("push", str(self.vbmeta), f"{TMP_ON_DEVICE}/vbmeta.img",
                               timeout=120)
            if rc != 0:
                raise CommandError(f"pushing vbmeta failed: {out.strip()}")
            for node in filter(None, (vba, vbb)):
                rc, out = self.su("dd", f"if={TMP_ON_DEVICE}/vbmeta.img", f"of={node}",
                                  timeout=120)
                if rc != 0:
                    raise CommandError(f"writing vbmeta to {node} failed: {out.strip()}")
            self.su("rm", "-f", f"{TMP_ON_DEVICE}/vbmeta.img", timeout=20)
            log("-- vbmeta written")
        else:
            log("-- no vbmeta selected; skipping")

        # --- super: push then dd. `adb push` is ~100x faster than exec-out.
        free = self._free_bytes("/data")
        if free is not None and free < isize + (64 << 20):
            raise CommandError(
                f"/data has {free // (1<<20)} MB free but staging the image needs "
                f"{isize // (1<<20)} MB. Free some space on the box first.")

        staged = f"{TMP_ON_DEVICE}/super.img"
        prog(10, f"pushing {isize // (1<<20)} MB…")
        log(f"== pushing super ({isize // (1<<20)} MB)")
        push_re = re.compile(r"\[\s*(\d+)%\]")

        def on_push(line: str):
            m = push_re.search(line)
            if m:
                prog(10 + 45 * int(m.group(1)) / 100, f"pushing… {m.group(1)}%")
            else:
                log(line)
        rc = stream(["adb", "-s", self.dev, "push", str(self.image), staged], on_push)
        if rc != 0:
            raise CommandError(f"adb push failed (rc={rc})")

        prog(58, "writing super to flash…")
        log("== dd to the super partition (several minutes)")
        rc, out = self.su("dd", f"if={staged}", f"of={super_dev}", "bs=4M", timeout=3600)
        log(out.strip())
        if rc != 0:
            raise CommandError(f"dd to {super_dev} failed: {out.strip()}")

        prog(80, "verifying on the box…")
        log("== hashing the partition on the box (~2 min)")
        rc, out = self.su("sha256sum", super_dev, timeout=1800)
        got = out.strip().split()[0] if out.strip() else ""
        if got != self.image_sha:
            raise CommandError(
                f"VERIFY FAILED — the partition does not match the image.\n"
                f"  on flash: {got}\n  image   : {self.image_sha}\n"
                "Do NOT reboot; re-run the flash.")
        log("-- super verified OK")

        self.su("rm", "-f", staged, timeout=60)
        prog(95, "rebooting…")
        self.adb("reboot", timeout=30)
        prog(100, "flashed and verified")
        log("== done — the box is rebooting into the new firmware")

    def _free_bytes(self, path: str) -> int | None:
        rc, out = self.su("df", path, timeout=25)
        if rc != 0:
            return None
        for line in out.splitlines()[1:]:
            f = line.split()
            if len(f) >= 4 and f[3].isdigit():
                return int(f[3]) * 1024      # df reports 1K blocks
        return None

    def flash(self, log, prog=lambda p, t: None) -> None:
        (self.flash_net if self.mode == "net" else self.flash_usb)(log, prog)

    # ---------------------------------------------------------- identify
    def identify(self, log) -> str:
        self.connect(log)
        model = self.prop("ro.product.model")
        board = self.prop("ro.product.board")
        serial = self.adb("get-serialno", timeout=20)[1].strip()
        state = self.prop("ro.boot.verifiedbootstate") or "?"
        locked = self.prop("ro.boot.flash.locked")
        _, mods = self.su("lsmod", timeout=30)
        wifi = next((m.split()[0] for m in mods.splitlines()[1:]
                     if m[:1].isalpha() and re.match(r"(skw|ssv|aic|bcmdhd|xr819|uwe|rtl)", m)),
                    "unidentified")
        summary = (f"{model} (board={board}) serial={serial}  "
                   f"bootloader={state}{'/locked' if locked == '1' else ''}  wifi={wifi}")
        log("-- " + summary)
        return summary
