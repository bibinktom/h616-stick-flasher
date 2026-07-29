# h616-stick-flasher

Flash the `super` and `vbmeta` partitions of an **Allwinner H616 / H618** Android
TV box from Linux — including a box that no longer boots.

No Windows, no PhoenixSuit, no LiveSuit. Python 3 standard library only.

Two routes, one tool:

| route | when to use it | how it works |
|---|---|---|
| **USB / FEL** | the box will not boot at all | enters FEL over USB, flips the bootloader's RTC boot-mode flag, warm-resets straight into **fastboot**, then flashes |
| **Network** | the box still boots and has adb + root on the LAN | pushes the image and `dd`s it, then **reads the partition back and verifies the hash** |

Both are driven from one window or one terminal menu.

```
┌ h616-stick-flasher ───────────────────────────┐
│ Mode:  (•) USB / FEL      ( ) Network         │
│ Device                                        │
│  • 1f3a:efe8  Allwinner FEL                   │
│  Status: FEL contact OK — link stable         │
│ Image  [super.img]                            │
│  sha256 84ee58a8…   ✓ matches .sha256         │
│  vendor ✓ same driver stack                   │
│ [Check unlock] [FEL → fastboot] [ FLASH ]     │
│ ███████████████░░░░░░░░  chunk 37/58          │
└───────────────────────────────────────────────┘
```

> **This repository contains no firmware images.** Bring your own. Which image to
> use is explained in [Which image do I flash?](#which-image-do-i-flash) — and
> getting it wrong is the one mistake that can leave a box unrecoverable without
> opening it, so please read that section.

---

## Why not just use `dd` or `fastboot` by hand?

Because these boxes have four specific behaviours that will waste your evening,
and this tool encodes all of them:

1. **A raw multi-GB image hangs the bootloader.** `fastboot flash super super.img`
   prints nothing and never returns. It must be converted to sparse first.
2. **`/` *is* `system_a`, which lives inside `super`.** If you `dd` over `super`
   while `/` is mounted read-write, the live filesystem flushes its journal into
   the bytes you are writing. The read-back hash then changes on every read, and
   the *old* filesystem's metadata ends up on top of the *new* image. The tool
   forces `/` read-only and refuses to write if it cannot.
3. **`fastboot devices` answers on a session that is already dead.** It only
   proves USB enumeration. Telling a live bootloader from a wedged one needs a
   command that round-trips.
4. **`super` contains `vendor` and `vendor_dlkm` — the WiFi/BT drivers.** Flash
   an image built for a different board revision and the box comes up with no
   WiFi. The USB ports are host-mode only, so no WiFi means no adb, and your only
   way back in is FEL. The tool refuses to do this by default.

---

## Requirements

- Linux, Python 3.10+
- `tkinter` for the GUI (`sudo apt install python3-tk`) — the terminal front end
  needs nothing extra
- On `PATH`:

```bash
sudo apt install sunxi-tools android-sdk-platform-tools android-sdk-libsparse-utils
# xfel (needed for write32; sunxi-fel has no such command):
#   https://github.com/xboot/xfel
```

Check everything at once:

```bash
./h616-flash.py --check
```

### USB permissions

udev usually grants FEL (`1f3a:efe8`) to everyone but says nothing about
fastboot (`1f3a:1010`), which is why fastboot ends up needing `sudo`. Fix it
once from inside the tool — menu option `u`, or the **Fix permissions** button:

```
/etc/udev/rules.d/99-h616-flasher.rules
```

Re-plug the box afterwards. Until then the tool falls back to `sudo -n`, and
then to `pkexec` (graphical password prompt).

---

## Install

```bash
git clone https://github.com/bibinktom/h616-stick-flasher.git
cd h616-stick-flasher
chmod +x h616-flash.py h616-flash-gui.py
```

Point it at wherever you keep images (optional — it defaults to the current
directory):

```bash
export H616_IMAGE_DIR=~/firmware
```

---

## Which image do I flash?

You need a **raw `super.img`** for *your* box, and normally a **`vbmeta.img`
with verification disabled**.

- `super.img` — a raw (not sparse) image containing `system`, `vendor`,
  `product` and `vendor_dlkm`. Its size must exactly match the box's `super`
  partition; the tool checks this and refuses otherwise.
- `vbmeta.img` — if you are flashing a **modified** `system`, the stock vbmeta
  will fail verification and the box will not boot. Use a vbmeta built with
  verification/verity disabled, e.g.:
  ```bash
  avbtool make_vbmeta_image --flags 2 --padding_size 4096 --output vbmeta-disabled.img
  ```
  Skip vbmeta only if the box's existing vbmeta is already disabled.
- `<image>.sha256` — optional sidecar (`sha256sum super.img > super.img.sha256`).
  If present it **must** match, or the tool refuses the image. Worth having: it
  catches a truncated download before it reaches your flash.

### Getting an image for your own box

The safest image for a box is one built from **that box's own dump**. With adb +
root:

```bash
adb shell su 0 dd if=/dev/block/by-name/super  bs=4M  > super-stock.img
adb shell su 0 dd if=/dev/block/by-name/vbmeta_a     > vbmeta_a-stock.img
```

Keep `super-stock.img`. It is both your rollback **and** the "reference dump"
the vendor guard needs if the box ever stops booting.

### The vendor guard — read this before flashing someone else's image

`super` carries `vendor` and `vendor_dlkm`, so it carries the WiFi/BT drivers.
Boxes sold under the *same model name and board string* ship different combo
chips. Flashing an image built for the other variant replaces the driver stack
with drivers for hardware that is not fitted: **no WiFi, therefore no adb,
therefore FEL is your only way back.**

So before writing, the tool compares the `vendor_a` + `vendor_dlkm_a` extents of
your image (offsets read from the image's own liblp metadata) against the box:

- **Network mode** — hashes those regions directly off the box's `super`
  partition and compares. Press **Check vendor vs box** / menu `c`.
- **USB/FEL mode** — a dead box cannot be asked, so point **ref dump** at *that
  box's own* stock `super` dump and the tool compares against it. No reference,
  no flash.

If they differ it blocks. Override only if you genuinely know the change is
intended (`allow_vendor_change`), and have a recovery plan.

---

## The power-on splash

The vendor u-boot draws `bootlogo.bmp` off the `bootloader_a` FAT16 volume about
a second before Android exists — on these boxes usually a "TV BOX" logo. It is
**not in `super`**, so flashing firmware never changes it.

That volume is outside the AVB chain (vbmeta covers boot / vendor_boot / dtbo
and chains to vbmeta_system + vbmeta_vendor), so the bitmap can be swapped with
no re-signing. u-boot itself lives in the boot package, not here, so even a
mangled FAT costs you the splash, not the boot.

| setting | result |
|---|---|
| `keep` *(default)* | leave it alone |
| `blank` | all-black splash — the screen stays dark until the boot animation |
| `image` | replace it with a picture of yours |

Terminal: menu option `s`. GUI: the radio row under the image box. Either way
the choice appears in the header and again in the confirmation, so it is never
a surprise write.

It runs **before** `super`, because the box is rebooted at the end of the flash
and this step needs adb + root on a running system. A failure here is logged but
does not abort the firmware flash.

**Network mode only.** The replacement is spliced into the box's *own* bootloader
volume along the existing FAT cluster chain, so that partition has to be read
first — and fastboot cannot read. After a USB/FEL flash the tool says what it
skipped.

Because the file is rewritten along its existing chain, the replacement must be
**byte-for-byte the same length** as the original — that is what lets the
directory entry, filename casing, file size and cluster allocation stay
untouched. So a new picture is spliced into the *existing* BMP header rather
than encoded fresh. `blank` needs nothing installed; `image` accepts a BMP that
already matches the geometry, and otherwise uses Pillow to convert (optional
dependency, only for that case).

Standalone, without flashing anything:

```bash
adb shell su 0 dd if=/dev/block/by-name/bootloader_a bs=1M > bl.img
./h616_bootlogo.py inspect bl.img
./h616_bootlogo.py blank   bl.img bl-new.img
adb push bl-new.img /data/local/tmp/ && adb shell su 0 dd \
    if=/data/local/tmp/bl-new.img of=/dev/block/by-name/bootloader_a bs=1M
```

Note `dd`'s own summary is printed on the *device*, so a naive pull lands ~83
bytes of text past the end of the image; the flasher trims to the partition's
real size, and you should too.

## Step by step — terminal

```bash
./h616-flash.py
```

You get a menu that redraws after every action, showing mode, device, image,
and whether the vendor guard has passed.

### A. Box still boots (Network mode)

Enable **Developer options → USB debugging → ADB over network** on the box and
accept the RSA dialog on the TV. Root over adb is required.

```
1                      switch to Network mode
9    -> 192.168.1.50   set the box IP, answer yes to identify it
6                      select your super.img   (vbmeta auto-selected if beside it)
7                      select vbmeta.img       (only if it was not auto-picked)
c                      check vendor against the live box   <- must pass
f    -> yes            FLASH
```

The flash pushes the image, `dd`s it, then **hashes the partition on the box and
compares it to the image** before rebooting. If the hashes differ it stops and
tells you not to reboot.

### B. Box will not boot (USB/FEL mode)

You need a USB-A ↔ USB-A or USB-C cable to the box's OTG port, and the pinhole
(or recovery) button.

**Use a rear motherboard port and a short, known-good cable.** Behind a hub or a
front-panel port, reads succeed but the first sustained bulk write wedges the
session.

1. Hold the pinhole button, apply power, keep holding ~2 s, release.
2. Then:

```
2                      rescan — you should see 1f3a:efe8 <-- FEL
3                      FEL -> fastboot   (takes ~15 s)
4                      check OEM unlock
5                      unlock, if step 4 said LOCKED   (this wipes userdata)
6                      select your super.img
8                      select this box's OWN stock super dump (vendor guard)
f    -> yes            FLASH
```

3. When it finishes, **power-cycle the box by hand.** `fastboot reboot` hangs on
   this bootloader.

While a flash is running, **do not run any other fastboot command** — not even
`fastboot devices`. That is what wedges the session. The tool refuses to let you
do it from inside, but nothing stops a second terminal.

### If `getvar` says `secure mode,fastboot limited used`

The bootloader is locked. Menu option `5` (`fastboot oem unlock`) clears it —
and it works **even on a box that never had the developer-options OEM-unlock
toggle enabled**, which matters because a box that will not boot cannot reach
developer options. It returns `OKAY` in about a third of a second and needs no
reboot. (`fastboot flashing unlock` is not implemented on this bootloader.)

While locked, even `getvar` is refused, so that same message from a `getvar`
means "locked", not "wedged".

---

## GUI

```bash
./h616-flash-gui.py
```

Same features, same engine. It needs a display — over SSH use the terminal one.

---

## If it goes wrong

FEL lives in the SoC's **mask ROM**. It cannot be erased or overwritten, and
pinhole + power always gets you back to it. Nothing this tool does can make a
brick worse, so iterate freely.

A partly written `super` is not a problem either — the next flash replaces it
wholesale.

Full recovery procedure, register addresses and the dead ends that are not worth
retrying: [`docs/fel-recovery.md`](docs/fel-recovery.md).

**Get a USB-TTL adapter (~$3).** These boards expose a UART console
(`console=ttyAS0,115200`). It turns "it hangs at the logo" from an evening into
a five-minute diagnosis.

---

## Safety summary

The tool refuses to:

- flash when the vendor/WiFi stack cannot be confirmed to match
- use an image that fails its own `.sha256` sidecar
- write when the image size does not match the `super` partition
- write over adb while `/` is mounted read-write
- run a fastboot command while a flash is in progress
- write without root over adb, in Network mode

It does **not** touch the bootloader, boot, recovery, or userdata — except
`fastboot oem unlock`, which you have to choose explicitly and which wipes
userdata as a side effect.

---

## Tested on

Allwinner **H618** TV box (`I96 D7`, board `exdroid`), Android 12, 32-bit
`armeabi-v7a`, SeekWave `skw6316` WiFi. Both routes flashed and verified.

Other H616/H618 boxes very likely work — the RTC boot-flag and watchdog
addresses are SoC-level, not board-level — but the vendor guard means the tool
will stop and ask rather than guess. Reports welcome.

## License

MIT — see [LICENSE](LICENSE).
