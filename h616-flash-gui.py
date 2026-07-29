#!/usr/bin/env python3
"""h616-stick-flasher — GUI front end.

    ./h616-flash-gui.py            open the window
    ./h616-flash-gui.py --check    show what is installed / missing, then exit

Every decision about whether a write is safe lives in h616_flash_core.py, shared
with the terminal front end. This file is only widgets and threading — put no
logic here.

Needs a display. Over SSH, use ./h616-flash.py instead.
"""

from __future__ import annotations

import queue
import shutil
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import h616_flash_core as core                      # noqa: E402
from h616_flash_core import CommandError, Session   # noqa: E402

import tkinter as tk                                # noqa: E402
from tkinter import ttk, filedialog, messagebox     # noqa: E402


class Flasher(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("h616-stick-flasher")
        self.geometry("900x780")
        self.minsize(780, 660)

        self.s = Session()
        self._q: queue.Queue = queue.Queue()
        self._busy = threading.Lock()

        self.mode = tk.StringVar(value=self.s.mode)
        self.ip = tk.StringVar(value=self.s.ip)
        self.image_path = tk.StringVar()
        self.vbmeta_path = tk.StringVar()
        self.ref_path = tk.StringVar()
        self.do_backup = tk.BooleanVar(value=self.s.backup)
        self.use_sudo = tk.BooleanVar(value=self.s.use_sudo)
        self.allow_vendor = tk.BooleanVar(value=False)
        self.splash = tk.StringVar(value=self.s.splash)
        self.splash_src = tk.StringVar()
        self.usb_list: list[core.UsbDev] = []

        self._build_ui()
        self.after(100, self._drain)
        self.rescan_usb()
        if miss := core.missing_tools():
            self.log("!! missing tools on PATH: " + ", ".join(miss))
            self.log("   sudo apt install sunxi-tools android-sdk-platform-tools "
                     "android-sdk-libsparse-utils")
            self.log("   xfel: https://github.com/xboot/xfel")
        else:
            self.log("-- all required tools present")

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        pad = dict(padx=8, pady=4)

        mode = ttk.LabelFrame(self, text="Mode")
        mode.pack(fill="x", **pad)
        ttk.Radiobutton(mode, text="USB / FEL   (box will not boot)", variable=self.mode,
                        value="usb", command=self._sync_mode).pack(side="left", padx=10, pady=6)
        ttk.Radiobutton(mode, text="Network   (box boots, adb + root over LAN)",
                        variable=self.mode, value="net",
                        command=self._sync_mode).pack(side="left", padx=10, pady=6)

        self.dev_frame = ttk.LabelFrame(self, text="Device")
        self.dev_frame.pack(fill="both", **pad)
        self.usb_box = tk.Listbox(self.dev_frame, height=7, font=("monospace", 9),
                                  exportselection=False)
        self.usb_box.pack(side="left", fill="both", expand=True, padx=8, pady=6)
        col = ttk.Frame(self.dev_frame)
        col.pack(side="left", fill="y", padx=6, pady=6)
        ttk.Button(col, text="Rescan", command=self.rescan_usb).pack(fill="x", pady=2)
        ttk.Button(col, text="Fix permissions",
                   command=lambda: self._go(self.install_udev)).pack(fill="x", pady=2)
        ttk.Checkbutton(col, text="use sudo", variable=self.use_sudo,
                        command=self._pull).pack(anchor="w", pady=2)

        self.net_frame = ttk.Frame(self.dev_frame)
        ttk.Label(self.net_frame, text="Box IP:").pack(side="left", padx=(8, 4), pady=8)
        ttk.Entry(self.net_frame, textvariable=self.ip, width=18).pack(side="left", pady=8)
        ttk.Button(self.net_frame, text="Identify",
                   command=lambda: self._go(self.identify)).pack(side="left", padx=6)
        ttk.Button(self.net_frame, text="Check vendor vs box",
                   command=lambda: self._go(self.check_vendor)).pack(side="left", padx=6)
        ttk.Checkbutton(self.net_frame, text="back up first (slow)", variable=self.do_backup,
                        command=self._pull).pack(side="left", padx=6)

        self.dev_status = ttk.Label(self, text="—", foreground="#555")
        self.dev_status.pack(fill="x", padx=16)

        img = ttk.LabelFrame(self, text="Image")
        img.pack(fill="x", **pad)
        for label, var, cb in (("super", self.image_path, self.pick_image),
                               ("vbmeta", self.vbmeta_path, self.pick_vbmeta),
                               ("ref dump", self.ref_path, self.pick_ref)):
            row = ttk.Frame(img)
            row.pack(fill="x", padx=8, pady=3)
            ttk.Label(row, text=label, width=9).pack(side="left")
            ttk.Entry(row, textvariable=var).pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="…", width=3, command=cb).pack(side="left", padx=4)
        ttk.Label(img, foreground="#666", wraplength=840, justify="left",
                  text="ref dump: THIS box's own stock super, used to prove the image's "
                       "vendor stack matches the board. Only needed in USB/FEL mode, where "
                       "a dead box cannot be asked what hardware it has.").pack(
            anchor="w", padx=12, pady=(0, 2))
        sp = ttk.Frame(img)
        sp.pack(fill="x", padx=12, pady=(2, 0))
        ttk.Label(sp, text="Power-on splash:").pack(side="left")
        for text, val in (("leave alone", "keep"), ("blank it", "blank"), ("replace", "image")):
            ttk.Radiobutton(sp, text=text, value=val, variable=self.splash,
                            command=self._pull).pack(side="left", padx=6)
        ttk.Entry(sp, textvariable=self.splash_src, width=28).pack(side="left", padx=4)
        ttk.Button(sp, text="…", width=3, command=self.pick_splash).pack(side="left")
        ttk.Label(img, foreground="#666", wraplength=840, justify="left",
                  text="The splash lives on the bootloader partition, not in super, so "
                       "flashing firmware never changes it. Network mode only — it is "
                       "spliced into the box's own bootloader volume, which must be read "
                       "first, and fastboot cannot read.").pack(anchor="w", padx=12)
        ttk.Checkbutton(img, text="allow flashing an image whose vendor differs (dangerous)",
                        variable=self.allow_vendor, command=self._pull).pack(anchor="w", padx=12)
        self.img_status = ttk.Label(img, text="no image selected", foreground="#555",
                                    wraplength=840, justify="left")
        self.img_status.pack(anchor="w", padx=12, pady=(0, 6))

        act = ttk.Frame(self)
        act.pack(fill="x", **pad)
        self.btn_unlock_chk = ttk.Button(act, text="Check OEM unlock",
                                         command=lambda: self._go(self.check_unlock))
        self.btn_unlock_chk.pack(side="left", padx=3)
        self.btn_unlock = ttk.Button(act, text="Unlock", command=lambda: self._go(self.do_unlock))
        self.btn_unlock.pack(side="left", padx=3)
        self.btn_fel = ttk.Button(act, text="FEL → fastboot",
                                  command=lambda: self._go(self.fel_to_fastboot))
        self.btn_fel.pack(side="left", padx=3)
        ttk.Button(act, text="FLASH", command=lambda: self._go(self.flash)).pack(
            side="left", padx=12)

        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=16, pady=(2, 0))
        self.prog_label = ttk.Label(self, text="idle", foreground="#555")
        self.prog_label.pack(anchor="w", padx=16)

        logf = ttk.LabelFrame(self, text="Log")
        logf.pack(fill="both", expand=True, **pad)
        self.log_txt = tk.Text(logf, height=14, font=("monospace", 9), wrap="none")
        sb = ttk.Scrollbar(logf, command=self.log_txt.yview)
        self.log_txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_txt.pack(fill="both", expand=True)

        self._sync_mode()

    def _pull(self):
        self.s.mode = self.mode.get()
        self.s.ip = self.ip.get().strip()
        self.s.use_sudo = self.use_sudo.get()
        self.s.backup = self.do_backup.get()
        self.s.allow_vendor_change = self.allow_vendor.get()
        self.s.splash = self.splash.get()
        self.s.splash_source = Path(self.splash_src.get()) if self.splash_src.get() else None
        self.s.image = Path(self.image_path.get()) if self.image_path.get() else None
        self.s.vbmeta = Path(self.vbmeta_path.get()) if self.vbmeta_path.get() else None
        self.s.ref = Path(self.ref_path.get()) if self.ref_path.get() else None

    def _sync_mode(self):
        self._pull()
        if self.s.mode == "usb":
            self.net_frame.pack_forget()
            self.usb_box.pack(side="left", fill="both", expand=True, padx=8, pady=6)
            for b in (self.btn_unlock_chk, self.btn_unlock, self.btn_fel):
                b.state(["!disabled"])
        else:
            self.usb_box.pack_forget()
            self.net_frame.pack(fill="x")
            for b in (self.btn_unlock_chk, self.btn_unlock, self.btn_fel):
                b.state(["disabled"])
        if self.s.image:
            self._go(self._verify)
        else:
            self._show_status()

    # ------------------------------------------------------- threading
    def log(self, msg: str):
        self._q.put(("log", msg))

    def prog(self, pct: float, text: str):
        self._q.put(("progress", (pct, text)))

    def _drain(self):
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "log":
                    self.log_txt.insert("end", payload + "\n")
                    self.log_txt.see("end")
                elif kind == "progress":
                    pct, text = payload
                    self.progress["value"] = pct
                    self.prog_label.config(text=text)
                elif kind == "dev":
                    self.dev_status.config(text=payload)
                elif kind == "img":
                    self.img_status.config(text=payload)
                elif kind == "call":
                    payload()
        except queue.Empty:
            pass
        self.after(100, self._drain)

    def _go(self, fn):
        if not self._busy.acquire(blocking=False):
            messagebox.showwarning(
                "Busy", "Another operation is running.\n\nThis is deliberate: issuing a "
                        "second fastboot command during a flash wedges the USB session.")
            return

        def wrapper():
            try:
                fn()
            except CommandError as e:
                self.log("!! " + str(e))
                self._q.put(("call", lambda e=e: messagebox.showerror("Failed", str(e))))
            except Exception as e:                   # noqa: BLE001
                self.log(f"!! unexpected: {e!r}")
                self._q.put(("call", lambda e=e: messagebox.showerror("Error", repr(e))))
            finally:
                self._busy.release()
                self.prog(0, "idle")
        threading.Thread(target=wrapper, daemon=True).start()

    # ---------------------------------------------------------- device
    def install_udev(self):
        if core.install_udev(self.log):
            self.s.use_sudo = False
            self._q.put(("call", lambda: (self.use_sudo.set(False), messagebox.showinfo(
                "Permissions", "udev rule installed.\n\nRe-plug the box (or re-enter FEL) "
                               "so the new permissions apply, then press Rescan."))))
        else:
            self._q.put(("call", lambda: messagebox.showerror(
                "Permissions", "Could not install the rule — see the log.")))

    def rescan_usb(self):
        self._pull()
        self.usb_list = core.usb_devices()
        self.usb_box.delete(0, "end")
        pre = None
        for i, u in enumerate(self.usb_list):
            self.usb_box.insert("end", u.label())
            if u.kind and pre is None:
                pre = i
        if pre is not None:
            self.usb_box.selection_clear(0, "end")
            self.usb_box.selection_set(pre)
            self.usb_box.see(pre)
        fel, fb = core.find_usb(core.FEL_PID), core.find_usb(core.FASTBOOT_PID)
        if fb:
            msg = f"fastboot device present ({fb.ident})"
        elif fel:
            msg = f"FEL device present ({fel.ident}) — ready for FEL → fastboot"
        else:
            msg = ("no Allwinner device on the bus — hold the pinhole, apply power, "
                   "release after ~2 s, then Rescan")
        if (fel or fb) and self.s.use_sudo and not core.usb_writable(fel or fb):
            msg += "    [needs sudo — 'Fix permissions' removes that]"
        self.dev_status.config(text=msg)

    def selected_usb(self) -> core.UsbDev | None:
        sel = self.usb_box.curselection()
        return self.usb_list[sel[0]] if sel else None

    def identify(self):
        self._pull()
        self._q.put(("dev", self.s.identify(self.log)))

    def check_vendor(self):
        self._pull()
        self.s.check_vendor_against_device(self.log)
        self._show_status()

    # ----------------------------------------------------------- image
    def _show_status(self):
        if not self.s.image:
            self._q.put(("img", "no image selected"))
            return
        bits = []
        if self.s.image_sha:
            bits.append(f"sha256 {self.s.image_sha[:12]}…")
        bits.append(("vendor: OK — " if self.s.chip_ok else "vendor: NOT confirmed — ")
                    + self.s.chip_reason)
        self._q.put(("img", "\n".join(bits)))

    def _verify(self):
        self._pull()
        try:
            self.s.verify_image(self.log, self.prog)
        finally:
            self._show_status()

    def pick_image(self):
        p = filedialog.askopenfilename(title="Select super image", initialdir=str(core.IMAGE_DIR),
                                       filetypes=[("Disk images", "*.img"), ("All files", "*")])
        if not p:
            return
        self.image_path.set(p)
        for guess in ("vbmeta-disabled.img", "vbmeta.img"):
            g = Path(p).parent / guess
            if g.exists() and not self.vbmeta_path.get():
                self.vbmeta_path.set(str(g))
        self._go(self._verify)

    def pick_splash(self):
        p = filedialog.askopenfilename(title="Select a splash image",
                                       filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp"),
                                                  ("All files", "*")])
        if p:
            self.splash_src.set(p)
            self.splash.set("image")
            self._pull()

    def pick_vbmeta(self):
        p = filedialog.askopenfilename(title="Select vbmeta image", initialdir=str(core.IMAGE_DIR),
                                       filetypes=[("Disk images", "*.img"), ("All files", "*")])
        if p:
            self.vbmeta_path.set(p)
            self._pull()

    def pick_ref(self):
        p = filedialog.askopenfilename(title="Select THIS box's own stock super dump",
                                       initialdir=str(core.IMAGE_DIR),
                                       filetypes=[("Disk images", "*.img"), ("All files", "*")])
        if p:
            self.ref_path.set(p)
            self._go(self._verify)

    # --------------------------------------------------------- actions
    def check_unlock(self):
        self._pull()
        v = self.s.check_unlock(self.log)
        text = {"LOCKED": "LOCKED — writes are refused. Press Unlock.",
                "UNLOCKED": "UNLOCKED — writes accepted.",
                "WEDGED": ("WEDGED — enumerated but not answering. Pinhole + power back "
                           "into FEL and start again.")}[v]
        self.log(f"-- verdict: {v}")
        self._q.put(("dev", text))
        self._q.put(("call", lambda: messagebox.showinfo("OEM unlock", text)))

    def do_unlock(self):
        self._pull()
        if not messagebox.askyesno(
                "Unlock bootloader",
                "`fastboot oem unlock` unlocks the bootloader and wipes userdata.\n\n"
                "It works even on a box that never had the developer-options OEM-unlock "
                "toggle enabled.\n\nProceed?"):
            return
        self.s.unlock(self.log)
        self._q.put(("dev", "unlock returned OKAY — re-run Check OEM unlock to confirm"))

    def fel_to_fastboot(self):
        self._pull()
        self.s.fel_to_fastboot(self.log, self.prog, dev=self.selected_usb())
        self._q.put(("call", self.rescan_usb))

    def flash(self):
        self._pull()
        self.s.guard_or_die()
        where = f"{self.s.ip} over adb" if self.s.mode == "net" else "the fastboot device"
        warn = ("\n\nDo not touch the USB cable or run any other fastboot command until "
                "this finishes." if self.s.mode == "usb" else "")
        if self.s.mode == "net" and self.s.splash != "keep":
            warn += ("\n\nThe power-on splash will also be "
                     + ("blanked." if self.s.splash == "blank" else "replaced."))
        if not messagebox.askyesno("Flash", f"Overwrite super + vbmeta on {where}?\n\n"
                                            f"{self.s.image.name}\n{self.s.image_sha}{warn}"):
            return
        self.s.flash(self.log, self.prog)
        if self.s.mode == "usb":
            self._q.put(("call", lambda: messagebox.showinfo(
                "Done", "super written.\n\nPower-cycle the box now — `fastboot reboot` "
                        "hangs on this bootloader.\n\nfastboot cannot read the partition "
                        "back, so this write is unverified; once it boots, use Network "
                        "mode to confirm.")))
        else:
            self._q.put(("call", lambda: messagebox.showinfo(
                "Done", "Flashed and verified against the partition on the box. "
                        "It is rebooting now.")))


def main() -> int:
    if "--check" in sys.argv:
        print("Required tools:")
        for t in core.REQUIRED_TOOLS:
            print(f"  {t:<12} {shutil.which(t) or 'MISSING'}")
        print(f"\nudev rule : {'installed' if core.udev_installed() else 'not installed'}")
        print(f"image dir : {core.IMAGE_DIR}   (override with H616_IMAGE_DIR)")
        return 0
    Flasher().mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
