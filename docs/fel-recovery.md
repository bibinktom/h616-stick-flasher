# Un-bricking an Allwinner H616/H618 box — FEL → fastboot

Recovers a box that boots far enough to show a logo but never completes — no
WiFi, therefore no network adb, and these boards' USB ports are host-mode only
in Android so there is no adb over USB either.

Everything here runs on Linux. No Windows, no PhoenixSuit, no FES.

`h616-flash.py` / `h616-flash-gui.py` automate all of it. This document is the
manual procedure, the register addresses, and — just as usefully — the dead ends
that are not worth retrying.

**FEL lives in the SoC's mask ROM.** It cannot be erased or broken, and pinhole
+ power always gets you back to it. Nothing in this procedure can make a brick
worse, so iterate freely.

Worked end to end on an H618 `I96 D7`. Total time once you know the steps:
~15 minutes.

---

## 0. Prerequisites

```bash
sudo apt install sunxi-tools android-sdk-platform-tools android-sdk-libsparse-utils
# xfel: https://github.com/xboot/xfel   (needed for write32 — sunxi-fel has no such command)
```

**USB matters more than anything else here.** Use a **rear motherboard port** and
a **short, known-good cable**. Behind a hub or bus-powered, reads succeed but the
first sustained bulk write wedges the session with
`usb_bulk_send() ERROR -7: Operation timed out`, and afterwards even
`sunxi-fel version` fails. If that happens: change cable/port, re-enter FEL.

12 Mbps enumeration is **normal** for the Allwinner FEL boot ROM — not a fault.

---

## 1. Enter FEL

Hold the pinhole (or recovery) button, apply power, keep holding ~2 s, release.

```bash
lsusb | grep 1f3a
# Bus 001 Device 013: ID 1f3a:efe8 Allwinner ... in FEL/flashing mode
sudo sunxi-fel version
# AWUSBFEX soc=00001823(H616) ...
```

Verify the link before trusting it with anything large:

```bash
sudo sunxi-fel read 0x0 32768 /tmp/a.bin && sudo sunxi-fel read 0x0 32768 /tmp/b.bin
sudo cmp /tmp/a.bin /tmp/b.bin && echo "reads OK"
```

Do **not** test stability by reading `0x20000` — that is the FEL ROM's own
scratch area and legitimately changes between reads. `0x0` is boot ROM and is
immutable.

---

## 2. Set the boot-mode flag and reset into fastboot

This is the whole trick. Allwinner bootloaders read a boot-mode command from an
**RTC general-purpose register**, and FEL can write memory — so we can ask the
*stock* bootloader to come up in fastboot without needing any write path first.

Flag values (`drivers/rtc/rtc-sunxi.h`):

| Value | Mode |
|---|---|
| `0x59` | debug |
| `0x5A` | efex (sprite/FES — waits for a host) |
| `0x5C` | recovery |
| **`0x5F`** | **fastboot** ← use this |

Register address = `rtc_base + gpr_offset + 4 * gpr_cur_pos`.
For this SoC: `rtc@7000000`, `gpr_offset 0x100`, `gpr_cur_pos 6` →
**`0x07000118`**.

```bash
# 1. write the fastboot flag
sudo xfel write32 0x07000118 0x5f
sudo xfel read32  0x07000118          # must read back 0x0000005f

# 2. warm-reset via the watchdog.
#    `xfel reset` is NOT supported on H616 — drive watchdog@30090a0 directly.
sudo xfel write32 0x030090b4 0x1      # CFG  = whole-system reset
sudo xfel write32 0x030090b8 0x1      # MODE = enable → resets in ~0.5 s

# 3. ~15 s later:
fastboot devices
# lsusb shows 1f3a:1010 "Android device in fastboot mode"
```

**Use a watchdog reset, not a power-cycle.** The RTC domain stays powered across
a warm reset so the flag survives; pulling power clears it and you start over.

If you want to confirm the GPR bank on an unfamiliar board, all eight registers
`0x07000100`–`0x0700011C` are writable scratch — write `0xdeadbeef`, read back,
then restore `0x0`.

---

## 3. Unlock, if needed

```bash
fastboot getvar unlocked
```

If that returns `FAILED (remote: ':secure mode,fastboot limited used')` the
bootloader is **locked** — while locked it refuses even `getvar`.

```bash
fastboot oem unlock        # OKAY in ~0.3 s, no reboot needed
```

This works **even on a box that never had the developer-options OEM-unlock
toggle enabled**, which matters because a box that will not boot cannot reach
developer options. `fastboot flashing unlock` is *not* implemented here — it
answers `unknown cmd`.

Unlocking wipes userdata.

---

## 4. Flash

**A raw multi-GB image hangs this bootloader.** `fastboot flash super <raw.img>`
produces no output at all and never completes. Convert to sparse first —
fastboot then splits it into chunks the bootloader accepts:

```bash
img2simg super.img super.sparse.img
fastboot flash vbmeta_a vbmeta-disabled.img
fastboot flash vbmeta_b vbmeta-disabled.img
fastboot flash super    super.sparse.img
```

**Do not run ANY other fastboot command while a flash is in progress.** Not even
`fastboot devices`. A ~3 GB super goes as ~58 sparse chunks over several
minutes and it is tempting to poll for progress from a second terminal — that is
what wedges the session. It leaves the flash hung on a chunk with the device
still *enumerated* but no longer answering.

`fastboot devices` reflects USB enumeration only; it answers cheerfully on a
session that is already dead. To tell a live bootloader from a wedged one, use a
command that needs a round-trip:

```bash
timeout 25 fastboot getvar version    # times out => session is wedged
```

Recovery from a wedged session is just the normal loop: pinhole + power back
into FEL, redo section 2, and flash again. Nothing is lost — a partially written
super is replaced wholesale by the next flash.

Its `getvar` is minimal (`partition-size:`, `is-logical:` all answer
"not supported"), so don't bother querying — just flash.

**`fastboot reboot` hangs on this bootloader.** Power-cycle by hand.

fastboot also cannot read a partition back, so a flash done this way is
unverified. Once the box boots, re-verify over adb:

```bash
adb shell su 0 sha256sum /dev/block/by-name/super
```

---

## 5. Check the hardware variant before flashing an unfamiliar box

`super` contains `vendor` and `vendor_dlkm`, which hold the WiFi/BT drivers.
Boxes sold under the *same model name and board string* ship different combo
chips. Flashing an image built for the other variant leaves the box with no
WiFi — and with host-mode-only USB ports, no WiFi means no adb and FEL is your
only way back.

On a booted box, ask what is actually loaded (on-disk driver files prove
nothing — `/vendor/lib/modules` ships drivers for a dozen chips; only the one
for the fitted chip gets loaded):

```bash
adb shell su 0 lsmod
```

On a box that will not boot, compare its own stock `super` dump against the
image over the two vendor extents — identical bytes mean the same driver stack:

```python
# offsets come from the image's own liblp metadata; h616_flash_core.lp_extents()
# does this, or use `lpdump` from AOSP
```

The flasher does this automatically and refuses when it cannot confirm a match.

---

## What NOT to waste time on

Each of these cost a physical FEL cycle.

- **`xfel` cannot write eMMC.** It only supports SPI NOR/NAND. There is no
  `xfel mmc`.
- **Mainline U-Boot does not work on this board.** Its H616 DDR3 driver hangs in
  DRAM init even with the vendor's exact parameters transcribed from
  `sys_config.fex`. Don't grind through the 16 `[dram_para]` profiles.
- **The sprite U-Boot does not wait.** FEL-loading the vendor `u-boot.fex` does
  reach FES mode (re-enumerates high-speed, `bcdDevice=ff.ff`), but it
  disconnects after a consistent **~0.53 s whether or not a host talks to it** —
  it runs its sprite routine, finds nothing, and resets. No attach-speed trick
  fixes a timer. This is why the RTC-flag route above exists.
- **Don't reverse-engineer FES.** Allwinner's U-Boot is GPL:
  `gh search code "FEX_CMD_fes_down"` lands directly on `usb_sunxi/usb_efex.{h,c}`.
  (It turned out not to be needed at all — but if you ever do, don't disassemble:
  the binary is Thumb-2, position-independent, and the dispatcher sits behind a
  relocation table.)

## Useful for DRAM work, if ever needed

The vendor `fes1.fex` from a factory IMAGEWTY *does* bring up DRAM where
mainline fails, and FEL survives it:

```bash
sudo sunxi-fel write 0x28000 fes1.fex && sudo sunxi-fel exec 0x28000
sudo sunxi-fel version        # still answers → DRAM is up
```

`fes1.fex`'s own header carries its load address (`0x28000`) and the board's
DRAM parameters at offset `0x38`.
