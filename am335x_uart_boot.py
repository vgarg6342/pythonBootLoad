#!/usr/bin/env python3
"""
am335x_uart_boot.py
===================

Automates the full UART boot chain of a TI AM335x custom board over a
USB-to-UART adapter on a Linux PC:

    Stage 1  : AM335x ROM sends fast 'C' chars  -> send spl.bin  via XMODEM(-CRC)
    Stage 2  : SPL sends slower 'C' chars       -> send u-boot.img via YMODEM
    Stage 3  : U-Boot banner appears            -> spam a key to stop autoboot
    Stage 4  : At the U-Boot prompt             -> program board-ID EEPROM over i2c
    Stage 5  : loadx/loady zImage, dtb, initramfs into DDR
    Stage 6  : set bootargs + bootz             -> Linux boots from RAM
    Stage 7  : (optional) drop into an interactive console so your own
               scripts / hands can take over.

Only external dependency: pyserial  (Debian/Ubuntu: `apt install python3-serial`,
or `pip install pyserial`). XMODEM and YMODEM senders are implemented inline in
this file, so the `xmodem` / `ymodem` pip packages are NOT required.

Everything that is board-specific is grouped in the CONFIG section below and is
also overridable from the command line. Every guess I made is tagged with
"# ASSUMPTION:" so you can grep for them and fix what differs on your board.

Typical usage:

    python3 am335x_uart_boot.py \
        --port /dev/ttyUSB0 \
        --spl spl.bin \
        --uboot u-boot.img \
        --zimage zImage \
        --dtb am335x-custom.dtb \
        --initramfs initramfs.cpio.gz

    # Board already sitting at the U-Boot prompt? Skip the ROM/SPL stages:
    python3 am335x_uart_boot.py --from-stage uboot ...

    # Skip EEPROM programming:
    python3 am335x_uart_boot.py --skip-eeprom ...
"""

import argparse
import os
import struct
import sys
import time

try:
    import serial  # pyserial
except ImportError:
    sys.exit("pyserial is required: apt install python3-serial  (or: pip install pyserial)")

# --------------------------------------------------------------------------
# CONFIG -- edit these defaults for your board (all also settable via CLI)
# --------------------------------------------------------------------------

DEFAULT_PORT = "/dev/ttyUSB0"
DEFAULT_BAUD = 115200          # ASSUMPTION: ROM, SPL and U-Boot all run 115200 8N1

# DDR on AM335x starts at 0x80000000. These are the classic TI/BeagleBone-style
# load addresses; adjust if your images are large enough to overlap.
KERNEL_ADDR   = 0x82000000     # zImage
FDT_ADDR      = 0x88000000     # device tree blob
RAMDISK_ADDR  = 0x88080000     # initramfs (leave >=512K gap after dtb)

# ASSUMPTION: U-Boot prompt. Common values: "=> ", "U-Boot# ", "am335x# "
UBOOT_PROMPT = "=> "

# ASSUMPTION: string U-Boot prints during the autoboot countdown.
AUTOBOOT_HINT = "stop autoboot"
AUTOBOOT_STOP_KEY = b"\r"      # "press any key" -> plain Enter is safest

# ASSUMPTION: kernel command line. ttyO0 = first OMAP/AM335x UART.
BOOTARGS = "console=ttyO0,115200n8 earlyprintk rdinit=/init"

# --- Board-ID EEPROM ------------------------------------------------------
# ASSUMPTION: TI-style board-ID EEPROM (CAT24C256 or similar) on I2C0 at 0x50
# with 16-bit (2-byte) register addressing, laid out like the BeagleBone
# header: magic 0xEE3355AA, 8-byte name, 4-byte version, 12-byte serial.
EEPROM_I2C_BUS   = 0
EEPROM_I2C_ADDR  = 0x50
EEPROM_ADDR_LEN  = 2           # ".2" suffix in u-boot i2c commands
EEPROM_BOARD_NAME    = "A335CUST"      # exactly 8 chars, pad with spaces/NULs
EEPROM_BOARD_VERSION = "00A0"          # exactly 4 chars
EEPROM_BOARD_SERIAL  = "000000000000"  # exactly 12 chars
EEPROM_WRITE_DELAY   = 0.02    # seconds between byte writes (EEPROM tWR ~5ms)

# --- protocol tuning ------------------------------------------------------
ROM_XMODEM_BLOCK   = 128       # ASSUMPTION: ROM likes classic 128-byte XMODEM-CRC
UBOOT_XMODEM_BLOCK = 1024      # u-boot loadx handles 1K blocks -> much faster
YMODEM_BLOCK       = 1024
XFER_RETRIES       = 16
WAIT_C_TIMEOUT     = 120       # seconds to wait for the first 'C' of a stage

# --------------------------------------------------------------------------
# Protocol constants
# --------------------------------------------------------------------------

SOH = b"\x01"   # 128-byte block header
STX = b"\x02"   # 1024-byte block header
EOT = b"\x04"
ACK = b"\x06"
NAK = b"\x15"
CAN = b"\x18"
CRC = b"C"      # receiver requests CRC mode


def crc16_xmodem(data: bytes) -> int:
    """CRC-16/XMODEM: poly 0x1021, init 0x0000, no reflection."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
            crc &= 0xFFFF
    return crc


# --------------------------------------------------------------------------
# Low-level console helper
# --------------------------------------------------------------------------

class Console:
    """Thin wrapper over pyserial that logs traffic and does pattern waits."""

    def __init__(self, port: str, baud: int, verbose: bool = True):
        self.ser = serial.Serial(
            port=port,
            baudrate=baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.1,
            xonxoff=False,   # MUST be off: binary transfers contain XON/XOFF bytes
            rtscts=False,    # ASSUMPTION: no HW flow control wired on the adapter
            dsrdtr=False,
        )
        self.verbose = verbose

    # -- raw I/O ------------------------------------------------------------

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def read(self, n: int = 1) -> bytes:
        return self.ser.read(n)

    def purge_input(self):
        self.ser.reset_input_buffer()

    def _echo(self, data: bytes):
        """Mirror board output to our stdout so the user sees the boot log."""
        if self.verbose and data:
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            sys.stdout.flush()

    # -- pattern helpers ------------------------------------------------------

    def wait_for(self, pattern: str, timeout: float) -> bytes:
        """Read (and echo) console output until `pattern` shows up.

        Returns everything read. Raises TimeoutError on timeout.
        """
        want = pattern.encode()
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.ser.read(256)
            if chunk:
                self._echo(chunk)
                buf += chunk
                if want in buf:
                    return bytes(buf)
        raise TimeoutError(f"Timed out ({timeout}s) waiting for {pattern!r}. "
                           f"Last output: {bytes(buf[-200:])!r}")

    def wait_for_C(self, timeout: float) -> None:
        """Wait until the far end starts pinging 'C' (XMODEM/YMODEM-CRC start).

        Any other console text seen along the way (SPL banner etc.) is echoed.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.ser.read(64)
            if chunk:
                self._echo(chunk)
                if b"C" in chunk:
                    return
        raise TimeoutError(f"No 'C' seen within {timeout}s -- is the board in "
                           f"UART boot mode / did the previous stage start?")

    # -- U-Boot command helper -----------------------------------------------

    def command(self, cmd: str, prompt: str = UBOOT_PROMPT,
                timeout: float = 15) -> str:
        """Send one U-Boot command and wait for the prompt to come back."""
        self.purge_input()
        self.write(cmd.encode() + b"\n")
        out = self.wait_for(prompt, timeout)
        return out.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# XMODEM sender  (CRC or checksum mode, 128 or 1024 byte blocks)
# --------------------------------------------------------------------------

def _read_reply(con: Console, timeout: float) -> bytes:
    """Read one meaningful protocol byte, skipping stray 'C' pings."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        b = con.read(1)
        if b in (ACK, NAK, CAN):
            return b
        # stray 'C' or line noise between blocks -> keep looking
    return b""


def _send_block(con: Console, blknum: int, payload: bytes, use_crc: bool,
                block_size: int) -> bool:
    """Send a single (already padded) block; return True if ACKed."""
    header = STX if block_size == 1024 else SOH
    frame = header + bytes([blknum & 0xFF, 0xFF - (blknum & 0xFF)]) + payload
    if use_crc:
        frame += struct.pack(">H", crc16_xmodem(payload))
    else:
        frame += bytes([sum(payload) & 0xFF])

    for attempt in range(XFER_RETRIES):
        con.write(frame)
        reply = _read_reply(con, timeout=10)
        if reply == ACK:
            return True
        if reply == CAN:
            raise IOError("Receiver cancelled the transfer (CAN)")
        # NAK or timeout -> retransmit
    return False


def xmodem_send(con: Console, data: bytes, block_size: int,
                wait_for_start: bool = True, label: str = "xmodem"):
    """Send `data` using XMODEM-CRC (falls back to checksum if receiver NAKs).

    The AM335x ROM and U-Boot's `loadx` both request CRC mode with 'C'.
    Padding byte is 0x1A per the spec; the ROM simply ignores the tail
    because it knows nothing about file sizes.
    """
    use_crc = True
    if wait_for_start:
        # Figure out which mode the receiver wants: 'C' => CRC, NAK => checksum.
        deadline = time.monotonic() + WAIT_C_TIMEOUT
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("XMODEM: no start byte ('C'/NAK) from receiver")
            b = con.read(1)
            if b == CRC:
                use_crc = True
                break
            if b == NAK:
                use_crc = False
                break
            con._echo(b)

    con.purge_input()  # drop the queued-up burst of 'C's before block 1
    total = len(data)
    blocks = (total + block_size - 1) // block_size
    print(f"\n[{label}] sending {total} bytes in {blocks} "
          f"{block_size}-byte blocks ({'CRC' if use_crc else 'checksum'} mode)")

    for i in range(blocks):
        payload = data[i * block_size:(i + 1) * block_size]
        payload = payload.ljust(block_size, b"\x1a")
        if not _send_block(con, i + 1, payload, use_crc, block_size):
            raise IOError(f"XMODEM: block {i + 1}/{blocks} not ACKed after "
                          f"{XFER_RETRIES} retries")
        if (i + 1) % 16 == 0 or i + 1 == blocks:
            pct = 100 * (i + 1) // blocks
            print(f"\r[{label}] {i + 1}/{blocks} blocks ({pct}%)",
                  end="", flush=True)

    # End of transfer: EOT until ACKed (some receivers NAK the first EOT).
    for _ in range(XFER_RETRIES):
        con.write(EOT)
        if _read_reply(con, timeout=5) == ACK:
            print(f"\n[{label}] transfer complete")
            return
    raise IOError("XMODEM: EOT never ACKed")


# --------------------------------------------------------------------------
# YMODEM sender  (single file, 1K data blocks)
# --------------------------------------------------------------------------

def ymodem_send(con: Console, data: bytes, filename: str,
                label: str = "ymodem"):
    """Send one file via YMODEM (batch protocol U-Boot SPL / `loady` expect).

    Sequence:
      wait 'C' -> block 0 (name + size) -> wait ACK + 'C'
      -> data blocks (1K, CRC) -> EOT/NAK/EOT/ACK -> 'C'
      -> empty block 0 terminates the batch.
    """
    # ---- block 0: file header --------------------------------------------
    hdr = os.path.basename(filename).encode() + b"\x00" + str(len(data)).encode() + b"\x00"
    if len(hdr) > 128:
        raise ValueError("filename too long for YMODEM header block")
    hdr = hdr.ljust(128, b"\x00")

    con.wait_for_C(WAIT_C_TIMEOUT)
    con.purge_input()
    print(f"\n[{label}] sending header block for {filename!r} ({len(data)} bytes)")
    if not _send_block(con, 0, hdr, use_crc=True, block_size=128):
        raise IOError("YMODEM: header block (block 0) not ACKed")

    # Receiver now sends another 'C' to start the data phase.
    con.wait_for_C(30)
    con.purge_input()

    # ---- data blocks -------------------------------------------------------
    blocks = (len(data) + YMODEM_BLOCK - 1) // YMODEM_BLOCK
    for i in range(blocks):
        payload = data[i * YMODEM_BLOCK:(i + 1) * YMODEM_BLOCK]
        payload = payload.ljust(YMODEM_BLOCK, b"\x1a")
        if not _send_block(con, i + 1, payload, use_crc=True,
                           block_size=YMODEM_BLOCK):
            raise IOError(f"YMODEM: block {i + 1}/{blocks} not ACKed")
        if (i + 1) % 16 == 0 or i + 1 == blocks:
            pct = 100 * (i + 1) // blocks
            print(f"\r[{label}] {i + 1}/{blocks} blocks ({pct}%)",
                  end="", flush=True)

    # ---- EOT handshake ------------------------------------------------------
    # Canonical: EOT -> NAK -> EOT -> ACK. Some receivers ACK immediately.
    got_ack = False
    for _ in range(XFER_RETRIES):
        con.write(EOT)
        reply = _read_reply(con, timeout=5)
        if reply == ACK:
            got_ack = True
            break
        # NAK (or nothing) -> send EOT again
    if not got_ack:
        raise IOError("YMODEM: EOT never ACKed")

    # ---- terminate batch with an empty header block -------------------------
    try:
        con.wait_for_C(10)
        _send_block(con, 0, b"\x00" * 128, use_crc=True, block_size=128)
    except (TimeoutError, IOError):
        # Some receivers (incl. some SPL builds) don't bother with the final
        # null block -- if it isn't requested, the file already went through.
        pass
    print(f"\n[{label}] transfer complete")


# --------------------------------------------------------------------------
# EEPROM image (TI AM335x board-ID header layout)
# --------------------------------------------------------------------------

def build_eeprom_image() -> bytes:
    """TI-style board ID header (what U-Boot's board_detect code reads):

        offset 0..3   : magic 0xEE3355AA (little-endian -> AA 55 33 EE on wire)
        offset 4..11  : board name, 8 ASCII chars
        offset 12..15 : version, 4 ASCII chars
        offset 16..27 : serial number, 12 ASCII chars
        offset 28..31 : reserved / config flags (0xFF)

    ASSUMPTION: your board follows this layout. If your custom board uses its
    own format, just rewrite this function -- everything downstream only sees
    raw bytes.
    """
    img = struct.pack("<I", 0xEE3355AA)
    img += EEPROM_BOARD_NAME.encode().ljust(8, b"\x00")[:8]
    img += EEPROM_BOARD_VERSION.encode().ljust(4, b"\x00")[:4]
    img += EEPROM_BOARD_SERIAL.encode().ljust(12, b"\x00")[:12]
    img += b"\xFF" * 4
    return img


# --------------------------------------------------------------------------
# Boot stages
# --------------------------------------------------------------------------

def stage_rom_spl(con: Console, spl_path: str):
    """Stage 1: ROM bootloader pings 'C' fast -> push SPL via XMODEM."""
    print("=" * 60)
    print("STAGE 1: waiting for AM335x ROM 'C' pings.")
    print("         >>> Power-cycle / reset the board NOW (UART boot mode). <<<")
    print("=" * 60)
    data = open(spl_path, "rb").read()
    # ASSUMPTION: internal SRAM is ~109 KiB usable -- SPL must fit.
    if len(data) > 109 * 1024:
        print(f"WARNING: {spl_path} is {len(data)} bytes; AM335x SRAM holds "
              f"~109KiB. UART-boot SPL images larger than that will fail.")
    xmodem_send(con, data, block_size=ROM_XMODEM_BLOCK, label="SPL/xmodem")


def stage_spl_uboot(con: Console, uboot_path: str):
    """Stage 2: SPL pings 'C' slowly -> push u-boot.img via YMODEM."""
    print("\nSTAGE 2: waiting for SPL to request u-boot.img (slow 'C' pings)...")
    data = open(uboot_path, "rb").read()
    ymodem_send(con, data, uboot_path, label="u-boot/ymodem")


def stage_stop_autoboot(con: Console):
    """Stage 3: hammer Enter until we land on the U-Boot prompt."""
    print("\nSTAGE 3: waiting for U-Boot, stopping autoboot...")
    deadline = time.monotonic() + 60
    buf = bytearray()
    while time.monotonic() < deadline:
        chunk = con.read(128)
        if chunk:
            con._echo(chunk)
            buf += chunk
            if UBOOT_PROMPT.encode() in buf:
                # one clean prompt round-trip to make sure we really own it
                con.command("true", timeout=5)
                print("\n[uboot] prompt acquired")
                return
            if AUTOBOOT_HINT.encode() in buf:
                con.write(AUTOBOOT_STOP_KEY)
                buf.clear()
        else:
            # keep tapping the key -- harmless before the countdown starts
            con.write(AUTOBOOT_STOP_KEY)
            time.sleep(0.1)
    raise TimeoutError("Never reached the U-Boot prompt. Check UBOOT_PROMPT "
                       f"(currently {UBOOT_PROMPT!r}) matches your build.")


def stage_eeprom(con: Console):
    """Stage 4: program the board-ID EEPROM over i2c, then verify."""
    print("\nSTAGE 4: programming board-ID EEPROM over I2C...")
    img = build_eeprom_image()

    con.command(f"i2c dev {EEPROM_I2C_BUS}")
    probe_out = con.command("i2c probe")
    if f"{EEPROM_I2C_ADDR:02X}" not in probe_out and \
       f"{EEPROM_I2C_ADDR:02x}" not in probe_out:
        print(f"WARNING: 0x{EEPROM_I2C_ADDR:02x} did not show up in `i2c probe` "
              f"output -- continuing anyway, but writes may fail.")

    # Byte-by-byte writes: slow but avoids EEPROM page-boundary surprises.
    # ~32 bytes at 20ms/byte is under a second anyway.
    for offset, value in enumerate(img):
        con.command(
            f"i2c mw 0x{EEPROM_I2C_ADDR:02x} 0x{offset:02x}.{EEPROM_ADDR_LEN} "
            f"0x{value:02x} 1",
            timeout=5,
        )
        time.sleep(EEPROM_WRITE_DELAY)  # EEPROM internal write cycle

    print("[eeprom] wrote %d bytes, reading back:" % len(img))
    con.command(
        f"i2c md 0x{EEPROM_I2C_ADDR:02x} 0x00.{EEPROM_ADDR_LEN} 0x20"
    )
    # NOTE: read-back is printed for eyeballing; add strict compare if needed.


def _uboot_load(con: Console, path: str, addr: int, proto: str, label: str):
    """Run loadx/loady at `addr` and push the file with matching protocol."""
    data = open(path, "rb").read()
    cmd = {"xmodem": "loadx", "ymodem": "loady"}[proto]
    print(f"\n[load] {cmd} 0x{addr:08x}  <-  {path} ({len(data)} bytes)")
    con.purge_input()
    con.write(f"{cmd} 0x{addr:08x}\n".encode())
    con.wait_for_C(30)
    if proto == "xmodem":
        xmodem_send(con, data, block_size=UBOOT_XMODEM_BLOCK,
                    wait_for_start=False, label=label)
    else:
        # wait_for_C above already saw the first ping; ymodem_send waits again,
        # which is fine -- loady keeps pinging until block 0 arrives.
        ymodem_send(con, data, path, label=label)
    con.wait_for(UBOOT_PROMPT, timeout=30)


def stage_load_linux(con: Console, zimage: str, dtb: str, initramfs: str):
    """Stage 5: load kernel + dtb + initramfs into DDR via loadx/loady."""
    print("\nSTAGE 5: loading Linux images into RAM...")

    _uboot_load(con, zimage, KERNEL_ADDR, "xmodem", "zImage")
    con.command("setenv kernel_size ${filesize}")

    _uboot_load(con, dtb, FDT_ADDR, "xmodem", "dtb")
    con.command("setenv fdt_size ${filesize}")

    _uboot_load(con, initramfs, RAMDISK_ADDR, "ymodem", "initramfs")
    con.command("setenv rd_size ${filesize}")


def stage_boot(con: Console):
    """Stage 6: set bootargs and boot the kernel from RAM."""
    print("\nSTAGE 6: booting Linux...")
    con.command(f"setenv bootargs {BOOTARGS}")
    # Keep U-Boot from relocating the initramfs out from under the kernel.
    con.command("setenv initrd_high 0xffffffff")
    con.command("setenv fdt_high 0xffffffff")
    boot_cmd = (f"bootz 0x{KERNEL_ADDR:08x} "
                f"0x{RAMDISK_ADDR:08x}:${{rd_size}} 0x{FDT_ADDR:08x}")
    print(f"[boot] {boot_cmd}")
    con.purge_input()
    con.write(boot_cmd.encode() + b"\n")
    # From here the kernel owns the console; we just stream its output.


def console_mode(con: Console):
    """Stage 7: raw interactive console (exit with Ctrl-])."""
    import select
    import termios
    import tty

    print("\n--- interactive console (exit: Ctrl-]) " + "-" * 20)
    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            rlist, _, _ = select.select([con.ser, sys.stdin], [], [], 0.05)
            if con.ser in rlist:
                data = con.read(4096)
                if data:
                    os.write(sys.stdout.fileno(), data)
            if sys.stdin in rlist:
                data = os.read(fd, 4096)
                if b"\x1d" in data:  # Ctrl-]
                    break
                con.write(data)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    print("\n--- console closed " + "-" * 40)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

STAGES = ["rom", "uboot", "load", "boot"]


def main():
    ap = argparse.ArgumentParser(
        description="Automated UART boot of an AM335x board "
                    "(SPL -> U-Boot -> EEPROM -> Linux-in-RAM).")
    ap.add_argument("--port", default=DEFAULT_PORT)
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--spl", default="spl.bin", help="SPL binary (stage 1)")
    ap.add_argument("--uboot", default="u-boot.img", help="U-Boot image (stage 2)")
    ap.add_argument("--zimage", default="zImage")
    ap.add_argument("--dtb", default="am335x-custom.dtb")
    ap.add_argument("--initramfs", default="initramfs.cpio.gz")
    ap.add_argument("--from-stage", choices=STAGES, default="rom",
                    help="rom: full chain from power-on (default). "
                         "uboot: board already shows/reaches U-Boot. "
                         "load: already at prompt, just load+boot Linux. "
                         "boot: everything loaded, just bootz.")
    ap.add_argument("--skip-eeprom", action="store_true",
                    help="skip the I2C board-ID programming stage")
    ap.add_argument("--no-boot", action="store_true",
                    help="stop after loading images (don't run bootz)")
    ap.add_argument("--no-console", action="store_true",
                    help="exit after bootz instead of attaching the console")
    args = ap.parse_args()

    start = STAGES.index(args.from_stage)

    # Fail early on missing files rather than mid-chain.
    needed = []
    if start <= STAGES.index("rom"):
        needed += [args.spl, args.uboot]
    if start <= STAGES.index("load"):
        needed += [args.zimage, args.dtb, args.initramfs]
    for f in needed:
        if not os.path.isfile(f):
            sys.exit(f"File not found: {f}")

    con = Console(args.port, args.baud)
    print(f"Opened {args.port} @ {args.baud} 8N1 (no flow control)")

    try:
        if start <= STAGES.index("rom"):
            stage_rom_spl(con, args.spl)
            stage_spl_uboot(con, args.uboot)

        if start <= STAGES.index("uboot"):
            stage_stop_autoboot(con)
            if not args.skip_eeprom:
                stage_eeprom(con)

        if start <= STAGES.index("load"):
            stage_load_linux(con, args.zimage, args.dtb, args.initramfs)

        if not args.no_boot:
            stage_boot(con)
            if not args.no_console:
                console_mode(con)

        print("\nAll requested stages completed.")
    except (TimeoutError, IOError) as exc:
        sys.exit(f"\nFAILED: {exc}")
    finally:
        con.ser.close()


if __name__ == "__main__":
    main()
