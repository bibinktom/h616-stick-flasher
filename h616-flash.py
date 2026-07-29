#!/usr/bin/env python3
"""h616-stick-flasher — terminal front end.

    ./h616-flash.py            interactive menu
    ./h616-flash.py --check    show what is installed / missing, then exit

All the logic lives in h616_flash_core.py and is shared with the GUI, so the
two front ends cannot disagree about what is safe. Works over SSH.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import h616_flash_core as core                      # noqa: E402
from h616_flash_core import CommandError, Session   # noqa: E402

_TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def bold(s): return _c("1", s)
def green(s): return _c("32", s)
def red(s): return _c("31", s)
def yellow(s): return _c("33", s)
def dim(s): return _c("2", s)


def log(msg: str) -> None:
    print("  " + msg, flush=True)


_last = [-1]


def prog(pct: float, text: str) -> None:
    pct = max(0.0, min(100.0, float(pct)))
    if not _TTY:
        if int(pct) // 10 != _last[0] // 10:
            print(f"  [{int(pct):3d}%] {text}", flush=True)
            _last[0] = int(pct)
        return
    width = 34
    bar = "█" * int(width * pct / 100) + "░" * (width - int(width * pct / 100))
    print(f"\r  {bar} {pct:5.1f}%  {text[:38]:<38}", end="", flush=True)
    if pct >= 100:
        print()


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        return input(f"{prompt}{suffix}: ").strip() or default
    except (EOFError, KeyboardInterrupt):
        print()
        return default


def confirm(prompt: str) -> bool:
    return ask(f"{prompt} (yes/no)", "no").lower() in ("y", "yes")


def pick_file(prompt: str, start: Path, kind: str = "any") -> Path | None:
    """Offer likely candidates, or accept a typed path.

    kind="super"  hides vbmeta images, which are never a super
    kind="vbmeta" shows vbmeta images first
    Files reached twice through a symlink are collapsed, and a board-dump
    directory full of boot/dtbo/env images is ranked below the real candidates
    so they do not crowd them past the 20-item cap.
    """
    opts, seen = [], set()
    for pat in ("*.img", "*/*.img", "*/*/*.img"):
        for c in sorted(start.glob(pat)):
            real = c.resolve()
            if real in seen or ".sparse." in c.name:
                continue
            if kind == "super" and "vbmeta" in c.name.lower():
                continue
            seen.add(real)
            opts.append(c)

    def rank(c: Path) -> tuple:
        want = "vbmeta" if kind == "vbmeta" else "super"
        return (want not in c.name.lower(), str(c))
    opts.sort(key=rank)
    opts = opts[:20]
    print(f"\n{bold(prompt)}  {dim(f'(looking in {start})')}")
    for i, c in enumerate(opts, 1):
        try:
            rel = c.relative_to(start)
        except ValueError:
            rel = c
        print(f"   {i:2d}) {rel}  {dim(f'({c.stat().st_size / (1<<20):,.0f} MB)')}")
    print("    0) type a path   |   b) back")
    sel = ask("choice")
    if sel in ("b", ""):
        return None
    if sel == "0":
        p = Path(ask("path")).expanduser()
        if p.is_file():
            return p
        print(red(f"  no such file: {p}"))
        return None
    try:
        return opts[int(sel) - 1]
    except (ValueError, IndexError):
        print(red("  invalid choice"))
        return None


def header(s: Session) -> None:
    print("\n" + bold("═" * 68))
    print(bold("  h616-stick-flasher") + dim("   Allwinner H616/H618 super + vbmeta"))
    print(bold("═" * 68))
    if s.mode == "net":
        print(f"  mode    : {bold('Network')}     {dim('FLASH writes over adb')}")
        print(f"  device  : {s.ip or red('no IP set — use option 9')}")
    else:
        print(f"  mode    : {bold('USB / FEL')}   {dim('FLASH writes over fastboot')}")
    if s.mode == "usb":
        fel, fb = core.find_usb(core.FEL_PID), core.find_usb(core.FASTBOOT_PID)
        if fb:
            d = green(f"fastboot ({fb.ident})")
        elif fel:
            d = yellow(f"FEL ({fel.ident}) — needs FEL → fastboot")
        else:
            d = red("none — pinhole + power, then rescan")
        if (fel or fb) and s.use_sudo and not core.usb_writable(fel or fb):
            d += dim("  [sudo]")
        print(f"  device  : {d}")
    if s.mode == "usb" and s.ip:
        print(f"  saved IP: {dim(s.ip)}  {dim('(used in Network mode — option 1)')}")
    print(f"  image   : {s.image.name + '  ' + (s.image_sha[:12] + '…' if s.image_sha else red('unverified')) if s.image else dim('none selected')}")
    if s.vbmeta:
        print(f"  vbmeta  : {s.vbmeta.name}")
    if s.mode == "usb" and s.ref:
        print(f"  ref dump: {s.ref.name}")
    print(f"  vendor  : {green('OK') if s.chip_ok else red('NOT confirmed')} — {s.chip_reason[:52]}")
    sp = {"keep": dim("leave the OEM logo alone"),
          "blank": green("blank the OEM logo"),
          "image": green(f"replace with {s.splash_source.name if s.splash_source else red('(no file chosen)')}")}[s.splash]
    print(f"  splash  : {sp}" + (dim("   (network mode only)") if s.mode == "usb" else ""))
    print(bold("─" * 68))


MENU = [
    ("1", "Switch mode (USB/FEL <-> Network)"),
    ("2", "Rescan / list USB devices"),
    ("3", "FEL  ->  fastboot"),
    ("4", "Check OEM unlock state"),
    ("5", "Unlock bootloader (oem unlock)"),
    ("6", "Select super image"),
    ("7", "Select vbmeta image"),
    ("8", "Select reference dump (vendor guard, USB mode)"),
    ("9", "Set box IP / identify"),
    ("c", "Check vendor against the live box (Network mode)"),
    ("s", "Boot splash: keep / blank / replace"),
    ("f", "FLASH"),
    ("u", "Fix USB permissions (install udev rule)"),
    ("q", "Quit"),
]


def next_step(s: Session) -> str:
    """What is still missing before FLASH will work."""
    if not s.image:
        return "6  — select the super image"
    if s.mode == "net":
        if not s.ip:
            return "9  — set the box IP"
        if not s.chip_ok:
            return "c  — check the vendor stack against the box"
        return "f  — FLASH  (over adb)"
    if not core.find_usb(core.FASTBOOT_PID):
        if core.find_usb(core.FEL_PID):
            return "3  — FEL -> fastboot"
        return "pinhole + power to enter FEL, then 2 to rescan"
    if not s.chip_ok:
        return "8  — select this box's own stock super dump (vendor guard)"
    return "f  — FLASH  (over fastboot)"


def main() -> int:
    if "--check" in sys.argv:
        print("Required tools:")
        for t in core.REQUIRED_TOOLS:
            print(f"  {t:<12} {shutil.which(t) or 'MISSING'}")
        print(f"\nudev rule : {'installed' if core.udev_installed() else 'not installed'}")
        print(f"image dir : {core.IMAGE_DIR}   (override with H616_IMAGE_DIR)")
        return 0

    s = Session()
    if miss := core.missing_tools():
        print(red("!! missing tools on PATH: " + ", ".join(miss)))
        print("   sudo apt install sunxi-tools android-sdk-platform-tools android-sdk-libsparse-utils")
        print("   xfel: https://github.com/xboot/xfel")

    while True:
        header(s)
        for key, text in MENU:
            greyed = (s.mode == "net" and key in ("2", "3", "4", "5", "8")) or \
                     (s.mode == "usb" and key == "c")
            print(dim(f"   {key}) {text}") if greyed else f"   {key}) {text}")
        print(f"\n  {bold('next:')} {next_step(s)}")
        try:
            choice = input("\nchoice> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        try:
            if choice == "q":
                return 0
            elif choice == "1":
                s.mode = "net" if s.mode == "usb" else "usb"
                if s.image:
                    s.verify_image(log, prog)
            elif choice == "2":
                print()
                devs = core.usb_devices()
                for d in devs:
                    print(green(f"   {d.label()}") if d.kind else f"   {d.label()}")
                if not any(d.kind for d in devs):
                    print(yellow("   no Allwinner device — hold the pinhole, apply power, "
                                 "release after ~2 s"))
            elif choice == "3":
                s.fel_to_fastboot(log, prog)
                print(green("  fastboot is up"))
            elif choice == "4":
                v = s.check_unlock(log)
                print("  verdict: " + {"UNLOCKED": green, "LOCKED": yellow, "WEDGED": red}[v](v))
                if v == "LOCKED":
                    print("  -> option 5 unlocks it (works even without the "
                          "developer-options toggle)")
                elif v == "WEDGED":
                    print("  -> enumerated but not answering. Pinhole + power back into FEL.")
            elif choice == "5":
                if confirm("  `oem unlock` unlocks the bootloader and wipes userdata. Proceed?"):
                    s.unlock(log)
                    print(green("  unlock returned OKAY — re-check with option 4"))
            elif choice == "6":
                if p := pick_file("Select super image", core.IMAGE_DIR, kind="super"):
                    s.image = p
                    for guess in ("vbmeta-disabled.img", "vbmeta.img"):
                        g = p.parent / guess
                        if g.exists() and not s.vbmeta:
                            s.vbmeta = g
                            print(dim(f"  vbmeta auto-selected: {g}"))
                    s.verify_image(log, prog)
            elif choice == "7":
                if p := pick_file("Select vbmeta image", core.IMAGE_DIR, kind="vbmeta"):
                    s.vbmeta = p
            elif choice == "8":
                print(dim("  The reference must be THIS box's own stock super dump.\n"
                          "  It is how we prove the image's vendor stack matches the board."))
                if p := pick_file("Select reference dump", core.IMAGE_DIR, kind="super"):
                    s.ref = p
                    if s.image:
                        s.verify_image(log, prog)
            elif choice == "9":
                s.ip = ask("  box IP", s.ip)
                if s.ip and s.mode == "usb":
                    print(dim("  An IP is only used in Network mode."))
                    if ask("  switch to Network mode now? (yes/no)", "yes").lower() \
                            in ("y", "yes"):
                        s.mode = "net"
                        if s.image:
                            s.verify_image(log, prog)
                if s.ip and confirm("  identify it now?"):
                    print("  " + s.identify(log))
            elif choice == "c":
                s.check_vendor_against_device(log)
                print(("  " + green("vendor OK")) if s.chip_ok else ("  " + red(s.chip_reason)))
            elif choice == "s":
                s.splash = {"keep": "blank", "blank": "image", "image": "keep"}[s.splash]
                if s.splash == "image":
                    pic = ask("  splash image (png/jpg/bmp, blank to cancel)")
                    if pic and Path(pic).expanduser().is_file():
                        s.splash_source = Path(pic).expanduser()
                    else:
                        if pic:
                            print(red(f"  no such file: {pic}"))
                        s.splash = "keep"
                print("  boot splash -> " + {
                    "keep": "unchanged (OEM logo stays)",
                    "blank": "blank (the screen stays dark)",
                    "image": f"replaced with {s.splash_source.name if s.splash_source else '?'}",
                }[s.splash])

            elif choice == "f":
                s.guard_or_die()
                where = f"{s.ip} over adb" if s.mode == "net" else "the fastboot device"
                print(yellow(f"\n  About to overwrite super + vbmeta on {where}"))
                print(f"    image : {s.image}")
                print(f"    sha256: {s.image_sha}")
                if s.mode == "net" and s.splash != "keep":
                    print("    splash: " + ("blanking the OEM logo" if s.splash == "blank"
                                            else f"replacing with {s.splash_source.name}"))
                if s.mode == "usb":
                    print(red("    Do not touch the USB cable or run any other fastboot "
                              "command until this finishes."))
                if confirm("  type yes to flash"):
                    s.flash(log, prog)
                    print(green("  flash finished"))
                    if s.mode == "usb":
                        print(yellow("  POWER-CYCLE the box now — `fastboot reboot` hangs "
                                     "on this bootloader."))
                else:
                    print("  aborted")
            elif choice == "u":
                if core.install_udev(log):
                    s.use_sudo = False
                    print(green("  installed — re-plug the box, then rescan"))
            else:
                print(red("  unknown choice"))
        except CommandError as e:
            print(red("\n  !! " + str(e).replace("\n", "\n     ")))
        except KeyboardInterrupt:
            print(yellow("\n  interrupted"))
        except Exception as e:                       # noqa: BLE001
            print(red(f"\n  !! unexpected: {e!r}"))


if __name__ == "__main__":
    raise SystemExit(main())
