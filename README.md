# AM335x UART Boot Automation

`am335x_uart_boot.py` automates loading a full Linux system into a TI AM335x
custom board **entirely over UART** (USB-to-UART adapter on a Linux PC),
replacing the manual minicom + `sx`/`sb` dance.

## The boot chain it automates

```
 Power-on
    |
    v
 [1] AM335x ROM code (UART boot mode)
     - pings 'C' rapidly (~every few hundred ms) = "send me XMODEM-CRC"
     - script sends spl.bin via XMODEM (128-byte blocks)
    |
    v
 [2] SPL runs from internal SRAM
     - prints "U-Boot SPL ..." banner, then pings 'C' slowly (~1/sec)
     - this slower 'C' means "send me YMODEM" (SPL_YMODEM_SUPPORT)
     - script sends u-boot.img via YMODEM (1K blocks)
    |
    v
 [3] U-Boot proper runs from DDR
     - script taps Enter until autoboot is stopped and it owns the prompt
    |
    v
 [4] Board identification
     - script programs the TI-style board-ID EEPROM over I2C
       (i2c dev 0 / i2c mw 0x50 <off>.2 <val>) and reads it back
    |
    v
 [5] Load Linux into RAM
     - loadx 0x82000000  -> zImage      (XMODEM, 1K blocks)
     - loadx 0x88000000  -> dtb         (XMODEM, 1K blocks)
     - loady 0x88080000  -> initramfs   (YMODEM)
    |
    v
 [6] Boot
     - setenv bootargs ... ; bootz <kernel> <rd>:<size> <fdt>
    |
    v
 [7] Interactive console attached (exit with Ctrl-]) so your own
     tooling / hands take over once Linux is up.
```

## Requirements

* Python 3.6+
* **pyserial** only — `sudo apt install python3-serial` or `pip install pyserial`.
  XMODEM and YMODEM are implemented **inside the script**; the `xmodem`/`ymodem`
  pip packages are *not* needed.
* Your user in the `dialout` group (or run with sudo):
  `sudo usermod -aG dialout $USER` then re-login.
* **minicom / picocom / screen must be closed** — only one process can own
  `/dev/ttyUSB0`.

## Usage

```bash
# Full chain from power-on (script tells you when to reset the board):
python3 am335x_uart_boot.py \
    --port /dev/ttyUSB0 \
    --spl spl.bin \
    --uboot u-boot.img \
    --zimage zImage \
    --dtb am335x-custom.dtb \
    --initramfs initramfs.cpio.gz

# Board already at (or heading to) the U-Boot prompt — skip ROM/SPL:
python3 am335x_uart_boot.py --from-stage uboot ...

# Just load + boot Linux, skip EEPROM:
python3 am335x_uart_boot.py --from-stage load --skip-eeprom ...

# Load everything but don't boot (inspect memory manually first):
python3 am335x_uart_boot.py --no-boot ...
```

Start the script **first**, then power-cycle/reset the board when prompted —
the ROM only pings 'C' for a limited time before giving up.

## What you will almost certainly need to edit

All board-specific guesses are marked `# ASSUMPTION:` in the script — grep for
that. The big ones:

| Setting | Default | Check against |
|---|---|---|
| `UBOOT_PROMPT` | `"=> "` | What your U-Boot prompt actually prints (`U-Boot# `, `am335x# `, ...) |
| `KERNEL_ADDR / FDT_ADDR / RAMDISK_ADDR` | `0x82000000 / 0x88000000 / 0x88080000` | Your image sizes — see overlap notes below |
| `BOOTARGS` | `console=ttyO0,115200n8 earlyprintk rdinit=/init` | Your kernel config / rootfs layout |
| `EEPROM_I2C_BUS / ADDR / layout` | bus 0, `0x50`, TI BeagleBone-style header | Your schematic + your U-Boot's board detection code (`build_eeprom_image()`) |
| `AUTOBOOT_HINT / AUTOBOOT_STOP_KEY` | `"stop autoboot"` / Enter | Your U-Boot autoboot message (some builds want a specific key like SPACE) |
| `ROM_XMODEM_BLOCK` | 128 | Try 1024 if 128 works — much faster if the ROM accepts it |

## Possible problems you may hit

### Serial / adapter level
1. **Port busy / permission denied** — minicom still running, or you're not in
   `dialout`. `lsof /dev/ttyUSB0` to find the offender.
2. **Wrong device node** — `/dev/ttyUSB0` can become `ttyUSB1` after replug.
   Use a stable `/dev/serial/by-id/...` path instead.
3. **Flow control** — must be OFF (the script sets `xonxoff=False`,
   `rtscts=False`). Software flow control corrupts binary transfers because
   XON/XOFF bytes (0x11/0x13) occur inside your images.
4. **Cheap CH340/PL2303 clones** drop bytes at sustained 115200 throughput →
   CRC retransmits or dead transfers. FTDI adapters are far more reliable.
   USB hubs between PC and adapter make it worse.
5. **USB-serial latency buffering** — on FTDI you can reduce
   `/sys/bus/usb-serial/devices/ttyUSB0/latency_timer` to 1 ms if the ACK
   round-trips make transfers crawl.

### Stage 1 — ROM / XMODEM
6. **No fast 'C' at all** — SYSBOOT pins not set for UART boot, or a valid
   boot image exists on another medium (SD/eMMC/NAND) that the ROM tries
   first. UART must be ahead in the boot order (or other media erased/removed).
7. **ROM gives up** — the ROM only pings for a limited window and limits
   retransmissions. Start the script *before* resetting the board.
8. **Wrong SPL image** — for UART boot you send the *raw* SPL
   (`u-boot-spl.bin` / `spl.bin`), **not** `MLO` — MLO carries the GP header
   meant for memory-mapped/SD boot. If the ROM accepts the transfer but
   nothing runs afterwards, this is the first suspect.
9. **SPL too big** — AM335x internal SRAM gives you roughly 109 KiB. The
   script warns but does not stop.
10. **1K blocks rejected** — the script uses 128-byte blocks for the ROM by
    default (safe). If you bump `ROM_XMODEM_BLOCK` to 1024 and the ROM NAKs
    everything, go back to 128.

### Stage 2 — SPL / YMODEM
11. **No slow 'C' after SPL loads** — your SPL wasn't built with
    `CONFIG_SPL_YMODEM_SUPPORT`, or SPL crashed before reaching UART boot
    (DDR init failure on a custom board is the classic cause — check for any
    partial SPL banner in the echoed output).
12. **SPL expects `u-boot.img`, not `u-boot.bin`** — the `.img` has the U-Boot
    header SPL uses to find the load address and entry point.
13. **Final YMODEM null-block quirks** — some receivers skip the closing
    handshake. The script tolerates that, but if U-Boot never starts after a
    "complete" transfer, watch this part of the log.

### Stage 3 — autoboot
14. **Prompt never detected** — `UBOOT_PROMPT` mismatch. This is the single
    most likely edit you'll make.
15. **Autoboot requires a specific key/password** — some builds use
    `CONFIG_AUTOBOOT_STOP_STR`; plain Enter won't stop them. Set
    `AUTOBOOT_STOP_KEY` accordingly.

### Stage 4 — EEPROM / I2C
16. **Write-protect pin** — many boards tie the EEPROM WP pin high; writes
    silently fail (read-back shows old data). Check the schematic; you may
    need a jumper/GPIO to enable writes.
17. **Wrong addressing width** — 24C256-class parts need 2-byte addressing
    (the `.2` suffix). Small parts (24C02...) need `.1`. Wrong width = data
    lands at wrong offsets or nowhere.
18. **Layout mismatch** — `build_eeprom_image()` writes the TI magic
    `0xEE3355AA` + name/version/serial. If your U-Boot's board-detect expects
    different fields, edit that one function.
19. **EEPROM write cycle time** — each byte write needs ~5 ms internally.
    The script waits 20 ms per byte; don't remove that delay.

### Stage 5/6 — loading & booting Linux
20. **Address overlap** — the kernel decompresses forward from `0x82000000`;
    a big kernel can run into the dtb/initramfs. Defaults leave ~96 MiB gap,
    but check with your image sizes. Also keep the initramfs where the kernel
    can reach it.
21. **`filesize` env var** — the script relies on `loadx`/`loady` setting
    `${filesize}` after each transfer to size the initramfs in `bootz`. If a
    transfer is retried manually in between, the value goes stale.
22. **`fdt_high` / `initrd_high`** — the script sets both to `0xffffffff` so
    U-Boot doesn't relocate images on top of each other. If your setup
    *needs* relocation, remove those lines.
23. **Silent kernel** — if `bootz` runs but nothing prints: wrong `console=`
    in bootargs (`ttyO0` vs `ttyS0` depends on kernel config), missing
    `earlyprintk`, or dtb doesn't match the kernel.
24. **initramfs format** — `bootz addr:size` wants a raw cpio(.gz) unless you
    wrapped it as a uImage (then use `${rd_addr}` without `:size` after
    checking with `iminfo`).

### General
25. **Timing sensitivity** — every `wait_for` has a timeout; a slow board or
    verbose boot log may need larger values (`WAIT_C_TIMEOUT`, and the
    per-call timeouts in the stage functions).
26. **Total transfer time** — a 5 MB zImage at 115200 baud takes ~8–9 minutes
    even with 1K blocks. That is physics, not a bug. If your SPL/U-Boot
    support a higher baud, raise it (all three stages must agree, or you'll
    need to reopen the port at the new rate between stages).
27. **Echo confusion** — U-Boot echoes every command back; the script's
    pattern matching tolerates this, but if you tighten the prompt matching,
    remember the echo is in the buffer too.

## Exit / handover

After `bootz`, the script attaches a raw interactive console (stage 7) so you
watch Linux boot and can log in; press `Ctrl-]` to detach. Use `--no-console`
if another program takes over the port instead — the script closes the serial
port on exit either way.
