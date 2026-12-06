# detect if it's a hardware device or linuxport
import sys
import os
import pyb
import gc

simulator = (sys.platform in ["linux", "darwin"])
FLASH_QSPI_RESERVE_BYTES = 16 * 1024


# Build metadata injected at boot time. Defaults represent the minimum
# information we can know without platform-specific boot scripts.
bootloader_locked = None
build_type = "unknown"

if simulator:
    build_type = "unix"
    bootloader_locked = False

try:
    import config
except:
    import config_default as config

if not simulator:
    import sdram
    import stm

    sdram.init()
else:
    _PREALLOCATED = bytes(0x100000)
    stm = None

# injected by the boot.py
i2c = None # I2C to talk to the battery


class CriticalErrorWipeImmediately(Exception):
    """
    This exception should be raised when device needs to be wiped
    because something terrible happened
    """

    pass


def maybe_mkdir(path):
    # Check before allocating a directory or growing its parent on the shared
    # internal-flash fallback. Existing directories need no new allocation.
    if is_qspi_path(path):
        try:
            os.stat(path)
            return
        except OSError as e:
            if not e.args or e.args[0] != 2:  # ENOENT
                raise
            ensure_qspi_space(1)
        os.mkdir(path)
        os.sync()
        return
    try:
        os.mkdir(path)
    except:
        pass
    if not simulator:
        os.sync()


class SDCard:
    _mounted = False

    def __init__(self, sd = None, led = None):
        self._sd = sd
        self._led = led
        if led is not None:
            led.off()

    @property
    def is_present(self):
        """
        Checks if SD card is inserted
        """
        # simulator
        if self._sd is None:
            return True
        return self._sd.present()

    def mount(self):
        """Mounts SD card"""
        if not self.is_present:
            raise RuntimeError("SD card is not present")
        if self._sd is None:
            return
        if self._led is not None:
            self._led.on()
        self._sd.power(True)
        os.mount(self._sd, "/sd")
        self._mounted = True

    def open(self, filename, *args, **kwargs):
        return open(
            fpath("/sd/" + filename.lstrip("/")),
            *args, **kwargs
        )

    def file_exists(self, filename) -> bool:
        return file_exists(fpath("/sd/" + filename.lstrip("/")))

    def unmount(self):
        """Unmounts SD card"""
        # sync file system before unmounting
        if not self._mounted:
            return
        self._mounted = False
        if self._sd is None:
            return
        os.sync()
        os.umount("/sd")
        self._sd.power(False)
        if self._led is not None:
            self._led.off()

    def __enter__(self):
        self.mount()
        return self

    def __exit__(self, *args, **kwargs):
        self.unmount()


def fpath(fname):
    """A small function to avoid % storage_root everywhere"""
    # Only the explicitly configured defective-board firmware may redirect
    # QSPI. A mount failure on a normal build must remain visible.
    if not simulator and (fname == "/qspi" or fname.startswith("/qspi/")):
        if getattr(pyb, "f469_qspi_disabled", 0):
            fname = "/flash/qspi" + fname[5:]
        else:
            os.stat("/qspi")
    return "%s%s" % (config.storage_root, fname)


def is_qspi_path(path):
    """Return whether path belongs to the limited QSPI replacement area."""
    return (not simulator and
            (path == "/flash/qspi" or path.startswith("/flash/qspi/")))


def ensure_qspi_space(required_bytes):
    """Keep a reserved internal-flash area available for keystore writes."""
    if simulator or required_bytes <= 0:
        return
    stats = os.statvfs("/flash")
    block_size = stats[0]
    free_bytes = block_size * stats[3]
    # Round up the file allocation and budget two additional filesystem
    # blocks for a directory entry, parent growth and allocation metadata.
    allocation = ((required_bytes + block_size - 1) // block_size + 2) * block_size
    if free_bytes < FLASH_QSPI_RESERVE_BYTES + allocation:
        raise OSError(28)  # ENOSPC


if simulator:
    # create folders for simulator
    maybe_mkdir(config.storage_root)
    maybe_mkdir(fpath("/flash"))
    maybe_mkdir(fpath("/qspi"))
    maybe_mkdir(fpath("/sd"))
    sdcard = SDCard(None, None)
else:
    storage_root = ""
    sdcard = SDCard(pyb.SDCard(), pyb.LED(4))

def get_git_info():
    """Return repository metadata embedded into the firmware build."""

    repo = "unknown"
    branch = "unknown"
    commit = "unknown"

    try:
        from git_info import REPOSITORY, BRANCH, COMMIT

        if REPOSITORY:
            repo = REPOSITORY
        if BRANCH:
            branch = BRANCH
        if COMMIT:
            commit = COMMIT
    except:
        pass

    return repo, branch, commit


def get_version() -> str:
    # version is coming from boot.py if running on the hardware
    try:
        ver = version.split(">")[1].split("</")[0]
        major = int(ver[:2])
        minor = int(ver[2:5])
        patch = int(ver[5:8])
        rc = int(ver[8:])
        ver = "%d.%d.%d" % (major, minor, patch)
        if rc != 99:
            ver += "-rc%d" % rc
        return ver
    except:
        return "unknown"


def get_bootloader_lock_status() -> str:
    if bootloader_locked is True:
        return "locked"
    if bootloader_locked is False:
        return "unlocked"
    return "unknown"


def get_build_type() -> str:
    return build_type


def get_firmware_boot_mode() -> str:
    """Return boot mode based on the current vector table address."""

    if simulator:
        return "simulator"

    try:
        vtor = stm.mem32[0xE000ED08]
    except Exception:
        return "unknown"

    if vtor >= 0x08020000:
        return "bootloader"
    if vtor >= 0x08000000:
        return "open"
    return "unknown"


def get_flash_read_protection_status() -> str:
    """Return human readable read protection status."""

    if simulator:
        return "not applicable"

    try:
        option_control = stm.mem32[0x40023C14]
    except Exception:
        return "unknown"

    read_level = (option_control >> 8) & 0xFF

    if read_level == 0xAA:
        return "disabled"
    if read_level == 0xCC:
        return "enabled (level 2)"
    return "enabled (level 1)"


def get_flash_write_protection_status() -> str:
    """Return human readable write protection status."""

    if simulator:
        return "not applicable"

    try:
        option_control = stm.mem32[0x40023C14]
    except Exception:
        return "unknown"

    lower = (option_control >> 16) & 0xFFFF
    upper = 0xFFFF

    if stm is not None:
        try:
            option_control_1 = stm.mem32[0x40023C18]
            upper = option_control_1 & 0xFFFF
        except Exception:
            pass

    if lower == 0xFFFF and upper == 0xFFFF:
        return "disabled"
    return "enabled"

def mount_sdram():
    path = fpath("/ramdisk")
    if simulator:
        # not a real RAM on simulator
        maybe_mkdir(path)
        # cleanup
        delete_recursively(path)
    else:
        bdev = sdram.RAMDevice(512)
        os.VfsFat.mkfs(bdev)
        os.mount(bdev, path)
    return path

def get_preallocated_ram():
    """Returns pointer and size of preallocated memory"""
    if simulator:
        import ctypes
        return ctypes.addressof(_PREALLOCATED), len(_PREALLOCATED)
    else:
        return sdram.preallocated_ptr(), sdram.preallocated_size()

def sync():
    # The Unix simulator has no os.sync(); its files are test fixtures and do
    # not need a hardware persistence barrier. On-device, propagate failures so
    # callers never treat an unflushed write as durable.
    if simulator:
        return
    os.sync()


def file_exists(fname: str) -> bool:
    try:
        with open(fname, "rb"):
            pass
        return True
    except:
        return False


def delete_recursively(path, include_self=False):
    # remove trailing slash
    if path is None:
        raise RuntimeError("Path is not specified")
    path = path.rstrip("/")
    files = os.ilistdir(path)
    for _file in files:
        if _file[0] in [".", ".."]:
            continue
        f = "%s/%s" % (path, _file[0])
        # regular file
        if _file[1] == 0x8000:
            os.remove(f)
        # directory
        elif _file[1] == 0x4000:
            delete_recursively(f)
            os.rmdir(f)

    files = os.ilistdir(path)
    num_of_files = sum(1 for _ in files)
    if (num_of_files == 2 and simulator) or num_of_files == 0:
        """
        Directory is empty - it contains exactly 2 directories -
        current directory and parent directory (unix) or
        0 directories (stm32)
        """
        if include_self:
            os.rmdir(path)
        return True
    raise RuntimeError("Failed to delete folder %s" % path)


if not simulator:
    stlk = pyb.UART("YB", 9600)

def enable_usb():
    pyb.usb_mode("VCP")

def disable_usb():
    pyb.usb_mode(None)

def set_usb_mode(dev=False, usb=False):
    if simulator:
        print("dev:", dev, ", usb:", usb)
    # now get correct mode
    if usb: # and not dev:
        pyb.usb_mode("VCP")
        if not simulator:
            os.dupterm(None, 0)
            os.dupterm(None, 1)
    # elif usb and dev:
    #     pyb.usb_mode("VCP+MSC")
    #     if not simulator:
    #         # duplicate repl to stlink
    #         # as usb is busy for communication
    #         os.dupterm(stlk, 0)
    #         os.dupterm(None, 1)
    # elif not usb and dev:
    #     pyb.usb_mode("VCP+MSC")
    #     usb = pyb.USB_VCP()
    #     if not simulator:
    #         os.dupterm(None, 0)
    #         os.dupterm(usb, 1)
    else:
        pyb.usb_mode(None)
        if not simulator:
            os.dupterm(None, 0)
            os.dupterm(None, 1)


def reboot():
    if simulator:
        sys.exit()
    else:
        pyb.hard_reset()


def wipe():
    """
    Blocks map in disco board
    0: MBR
    1   - 255:   reserved
    256 - 447:   internal flash
    448 - 33215: QSPI
    """
    qspi_mounted = False
    if not simulator:
        try:
            os.stat("/qspi")
            qspi_mounted = True
        except:
            pass
    # delete files normally in simulator
    try:
        delete_recursively(fpath("/flash"))
        delete_recursively(fpath("/qspi"))
    except:
        pass
    # on real hardware overwrite flash with random data
    if not simulator:
        os.umount("/flash")
        if qspi_mounted:
            os.umount("/qspi")
        f = pyb.Flash()
        block_size = f.ioctl(5, None)
        block_count = f.ioctl(4, None)
        if block_size <= 0 or block_count < 448:
            raise OSError("Flash block map is invalid; wipe aborted")

        # Internal flash occupies blocks 256-447. The block count is reported
        # by pyb.Flash and includes QSPI only when that device is enabled.
        qspi_disabled = bool(getattr(pyb, "f469_qspi_disabled", 0))
        wipe_ranges = [(256, 448)]
        if not qspi_disabled:
            if block_count <= 448:
                raise OSError("QSPI is enabled but is missing from the flash map")
            wipe_ranges.append((448, block_count))
        else:
            print("Warning: QSPI is disabled; only internal flash can be wiped.")

        for first_block, end_block in wipe_ranges:
            block = first_block
            while block < end_block:
                blocks = min(8, end_block - block)
                data = os.urandom(blocks * block_size)
                if f.writeblocks(block, data) != 0:
                    raise OSError("Failed to overwrite flash block %d" % block)
                # The regular block read may return the dirty writeback cache.
                # Flush first, then verify using the driver path that bypasses it.
                if f.ioctl(3, None) != 0:
                    raise OSError("Failed to flush flash blocks %d-%d" % (block, block + blocks - 1))
                verify = bytearray(len(data))
                if (not hasattr(f, "readblocks_persistent") or
                        f.readblocks_persistent(block, verify) != 0 or verify != data):
                    raise OSError("Flash wipe verification failed at block %d" % block)
                block += blocks
                del data
                del verify
                gc.collect()

        if f.ioctl(3, None) != 0:
            raise OSError("Failed to flush flash after wipe")
    # mpy will reformat fs on reboot
    reboot()


def usb_connected():
    if simulator:
        return True
    return bool(pyb.Pin.board.USB_VBUS.value())

BATTERY_TABLE = [
    (4.2,  100),
    (4.0,  75),
    (3.85, 50),
    (3.75, 35),
    (3.6,  0),
]

def get_battery_status():
    # simulator or no i2c
    if i2c is None:
        return None, None
    try:
        # check if battery monitor exists
        if 112 not in i2c.scan():
            return None, None
        voltage = int.from_bytes(i2c.mem_read(2, 112, 8),'little')*2.44e-3
        level = 0
        for i, (v, lvl) in enumerate(BATTERY_TABLE):
            if voltage > v:
                # max voltage
                if i == 0:
                    level = lvl
                    break
                # linear interpolation
                prevV, prevLvl = BATTERY_TABLE[i-1]
                level = int(lvl + (prevLvl-lvl)*(voltage-v)/(prevV-v))
                break
        charging = (int.from_bytes(i2c.mem_read(2, 112, 6),'little') < 8192)
        return level, charging
    except Exception as e:
        print(e)
        return None, None
