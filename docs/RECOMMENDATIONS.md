<!-- SPDX-License-Identifier: CC0-1.0 -->
# Calamares and Debian review, recommendations (Corry 1.1)

Corry is a fork of Calamares 3.3.15. This page lists the Calamares and Debian
behaviors that were checked because they can break an installation, what Corry
does about each, and what should be added next.

## Checked and handled

| # | Risk in Calamares / Debian live installs | What Corry does |
| --- | --- | --- |
| 1 | The welcome step passed the raw "requirements satisfied" result as its Next state, so a failing check could also lock an unrelated page. | Found by running the real build: the step now reports its own verdict. The greeting never blocks; the System check page does. |
| 2 | QML files imported `QtQuick 2.3` but used newer properties; on Qt 5 the slideshow then failed to load. | Found by running the real build. All Corry QML imports `QtQuick 2.15`, valid on Qt 5.15 and Qt 6. |
| 3 | Calamares runs as root through `pkexec`, which drops the display and sound environment (no music, problems on Wayland, GParted). | The launcher prefers passwordless `sudo` (standard for Debian live users) and keeps `DISPLAY`, `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR` and the PulseAudio/PipeWire socket. `pkexec` remains the fallback. |
| 4 | `live-boot` left in the target breaks the first boot (it diverts `update-initramfs`). | `corrycleanup` purges the live packages before `initramfs` runs. |
| 5 | Live images ship only `grub-*-bin`; without `grub-pc`/`grub-efi-amd64`, kernel and GRUB updates stop updating the boot loader. | `corrygrub` installs the right package from the boot medium's pool, or online; if neither works but the GRUB files exist, it continues with a warning. |
| 6 | A broken image (no kernel, no way to get GRUB) is only discovered after the disk has been formatted. | `preflight.py` lists the squashfs before Calamares starts. A kernel and initramfs-tools must be in the image; GRUB may come from the image, the ISO's package pool or the internet. |
| 7 | Debian 12+ disables os-prober, so other systems disappear from the boot menu. | `grubcfg` writes `GRUB_DISABLE_OS_PROBER=false`. |
| 8 | Half-configured or broken packages in the image make the first boot or first update fail. | `corryupdate` always runs `dpkg --configure -a`; online it also runs `apt-get --fix-broken install` and updates. |
| 9 | `apt` inside the target can start services and has no DNS. | `corryupdate` adds a temporary `policy-rc.d` and the live session's `resolv.conf`, and always restores both; `corrygrub` borrows the live session's `resolv.conf` the same way when it downloads GRUB. |
| 10 | `full-upgrade` on Debian testing can remove packages during a transition. | The default is `upgrade --with-new-pkgs`, which never removes packages. Network failures are warnings, never errors. |
| 11 | BIOS + GPT without a `bios_grub` partition fails at `grub-install`, after formatting. | Erase-disk uses MBR on BIOS and GPT+ESP on UEFI. For manual GPT layouts on BIOS, Calamares' warning is kept. |
| 12 | The installed system still contains the installer (menu entries, desktop icons, `/etc/calamares`, the `calamares` package). | `corrycleanup` purges `calamares`/`calamares-settings-debian`, deletes every file in `/usr/lib/corry/manifest` and all launchers. |
| 13 | GParted changes disks behind Calamares' back. | The partition page re-reads all disks when GParted closes and discards the old plan. |
| 14 | An EFI partition without the ESP flag is not bootable. | The EFI role sets the boot/ESP flag automatically; 300 MiB is proposed and can be changed. |
| 15 | The launcher started the engine with `-c /etc/calamares`, a testing option that makes it look for QML only in `/etc/calamares/qml`. | The launcher no longer passes `-c`; CI starts the installed package to catch this. |
| 16 | Debian's `calamares-settings-debian` would stay next to Corry. | The packages conflict with and replace it; leftovers are deleted and its record purged. |
| 17 | Automated full-disk encryption is not tested with Debian's initramfs/GRUB integration. | Not offered in automatic mode yet. |
| 18 | **Other init systems and boot loaders** (Corry 1.0 offered them on two extra pages). Leaving systemd means removing *Essential* packages, and GNOME, GDM and `dbus-user-session` depend on systemd; systemd-boot, rEFInd and EXTLINUX each cannot boot some layouts (LUKS, XFS, compressed Btrfs), are missing from some Debian suites, and only GRUB is signed for Secure Boot. Every alternative also needed internet. | Since 1.1 every installation gets Debian's defaults, **systemd** and **GRUB**, exactly as Debian installs itself. The two pages and their jobs are gone; their settings files are deleted on upgrade (`rm_conffile`). The `e2e` job checks in every installed system that `/sbin/init` is systemd and that GRUB is installed. |
| 19 | Secure Boot: the firmware trusts only shim (signed by Microsoft), and Debian's GRUB only through shim. | `corrygrub` installs `shim-signed` and `grub-efi-amd64-signed` on UEFI (best effort); the removable-media path gets the whole shim chain (shim, signed GRUB, MokManager, the config stub), as Debian's `grub-install --force-extra-removable` does. |
| 20 | Calamares 3.3's `target_env_process_output` returns the exit code, not the output (its docstring says otherwise). Corry 1.0's init system job read text from it and failed in a real installation, while tests with a fake that returned text passed. | Corry's jobs only use exit codes; the test fakes behave exactly like the real API, and the `e2e` job runs the real modules with Calamares' `loadmodule`. |
| 21 | GRUB's EFI directory must match what Debian's grub-efi upgrades derive from `GRUB_DISTRIBUTOR` (its first word, lowercased); otherwise updates write a second copy and the first goes stale. | `efiBootloaderId` follows `bootloader-name` (`EFI/debion`, `EFI/edukasaun`); `bootloader-name` is "DebION"/"Edukasaun" because GRUB adds " GNU/Linux". Debian's signed GRUB has `/EFI/debian` built in as its prefix, but reads the `grub.cfg` next to itself first (`fw_path`), so it starts the right system from these directories and from `EFI/BOOT`, also with a live USB or another Debian on the computer (checked for stable and testing by the Debian probe workflow). |
| 22 | `keyscript=/bin/cat` in crypttab reads a key file that only the luksbootkeyfile module creates; without it an encrypted root cannot be unlocked. | crypttab gets `luks` only; the initramfs asks for the passphrase. |
| 23 | A reused EFI partition holds other systems' boot files and firmware entries. | GRUB adds its own `EFI/<id>` directory and boot entry; other systems' directories and entries stay. As in upstream Calamares (`installEFIFallback`), `EFI/BOOT/BOOTX64.EFI` is replaced, so firmware without a boot entry still starts GRUB, whose menu lists the other systems. |
| 24 | The partition module always sets `efiSystemPartition`, also on BIOS computers; since the hybrid GRUB change, Calamares' bootloader module then refuses the BIOS `grub-install`, and the system has no boot loader. | The bootloader module passes the EFI directory only to UEFI (or hybrid) installs; the `e2e` job checks for GRUB in the MBR. |
| 25 | Some firmware refuses new boot entries (full or write-protected NVRAM), so `grub-install` fails after the disk has been written. | Corry retries with `--no-nvram`; GRUB then starts from the removable-media path. |
| 26 | Fixed timeouts kill `apt-get` and dpkg mid-transaction on a slow line. | Downloads first (interruptible), then installs without a time limit. |
| 27 | Packages that came into the live image only as Corry's dependencies stay "automatically installed" after Corry is purged; `apt autoremove` would then remove lvm2 or cryptsetup-initramfs and the system would not boot. | `corrycleanup` marks the system's own tools as manually installed first. |
| 28 | Qt's SVG image plugin is not a library dependency, and `qt6-svg-plugins \| libqt6svg6` is satisfied by the library alone: SVG logos, slides and icons stay blank. | The package that ships `libqsvg.so` is found at build time and named in Depends; CI checks that the plugin is installed. |
| 29 | `postinst` ran `install -d -o USER` as root on paths in users' homes; a symbolic link or `XDG_DESKTOP_DIR` could make root change another directory. | Every file in a home is written by its owner (`runuser`). |
| 30 | 32-bit UEFI (tablets with a 64-bit CPU) needs GRUB's `i386-efi` platform; Debian has no signed shim for it. | `corrygrub` installs `grub-efi-ia32` there and no shim. |
| 31 | A failed installation gave no log the user could find, and Calamares quit when the error dialog closed. | The whole log goes to `/tmp/Corry/install.log`, owned by the user, with **Open log**; Corry stays on the Finished page. Crashes and preflight failures are logged there too. |

## Recommended next steps

In order of benefit for a smooth installation:

1. **Real-hardware matrix before each release**: UEFI with Secure Boot on, dual boot
   with Windows, encrypted `/`, NVMe and eMMC disks, offline and slow-internet
   installs (see the checklist in [CORRY-DEVELOPMENT.md](CORRY-DEVELOPMENT.md)).
2. **ISO-level CI**: build a live ISO with live-build in CI, boot it in QEMU and drive
   Corry's pages with the same unattended settings the `e2e` job uses, so the pages
   (not only the jobs) are part of the test.
3. **An APT repository** for the Corry packages, signed with the distribution's key,
   so live images and installed systems get fixes through apt.
4. **Translations** of Corry's own texts: Tetum, Bahasa Indonesia and Portuguese
   (the strings already go through Qt's translation system).

## Recommended features

Additions that fit Corry's purpose (schools and home users, often offline):

| Feature | Why |
| --- | --- |
| **Btrfs snapshots** with Snapper or Timeshift and `grub-btrfs` | Roll back a broken update from the boot menu; Corry already lays out `@`, `@home`, `@log`, `@cache` |
| **zram swap** (`zram-tools`) on computers with little memory | Classroom computers with 2–4 GB stay responsive without a swap partition |
| **Driver assistant** when online (NVIDIA, Broadcom Wi-Fi, firmware) | Graphics and wireless work after the first boot |
| **Automatic encryption** in Erase disk (LUKS2, `cryptsetup-initramfs`, one passphrase) | Laptops that leave the school; the manual path already works |
| **OEM mode** | A school prepares many computers; each pupil creates the account at first boot |
| **Unattended install file** (the `e2e` job's global storage as a template) | Mass deployment from a USB stick without clicks |
| **Copy the log to a USB stick** from the Finished page | `/tmp` is lost at restart on a live system |
| **High-contrast theme** and Orca on the live session | Accessibility; the theme system makes a third theme a YAML file |
| **Language packs** and keyboard layouts chosen from the location | Offline installs in Tetum or Indonesian get spell-checkers and fonts |
| **Restore a `/home` from a backup** during installation | Reinstall without losing the user's files |
