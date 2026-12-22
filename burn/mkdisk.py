#!/usr/bin/env python3
"""mkdisk.py — assemble the NMS-SM-RK3568 raw disk images.

Two layouts are supported, selected by SLOTS in layout.env (single source of
truth for both builds):

    SLOTS=2 (Buildroot, A/B)          SLOTS=1 (Ubuntu, single rootfs)
    sector 0     MBR (disk id)        sector 0     MBR (disk id)
    sector 64    u-boot-rockchip.bin  sector 64    u-boot-rockchip.bin
    p1  FAT32    /boot.scr, /ab.state p1  FAT32    /boot.scr
    p2  ext4     rootfs_a             p2  ext4     rootfs   -> /
    p3  ext4     rootfs_b             p3  ext4     store    -> /opt
    p4  ext4     store    -> /opt

PARTUUID is "<disk id>-<partition number>", so the medium is told apart by the
disk id alone (DISK_ID_EMMC for eMMC, DISK_ID_SD for SD).

The boot logic lives in /boot.scr, a legacy uImage script on the FAT32
partition. With SLOTS=2 it keeps the slot and the retry counter in /ab.state,
so nothing depends on the U-Boot environment; with SLOTS=1 it only loads the
kernel and the DTB from p2. The script reads the system from an mmc device
(SD or eMMC), so booting from a USB stick is not supported yet.

U-Boot is built by Buildroot (configs/uboot.defconfig); a prebuilt binary works
too, which is why the build checks that it fits between UBOOT_SEEK and p1.

The rootfs image may contain placeholders, substituted per slot:

    /etc/fstab                     PARTUUID=__BOOT_PARTUUID__ /boot/firmware ...
                                   PARTUUID=__DATA_PARTUUID__ /opt ...
    /boot/extlinux/extlinux.conf   root=PARTUUID=__ROOT_PARTUUID__   (legacy)

Examples:

    ./mkdisk.py build --medium emmc --rootfs rootfs.ext2 \
        --uboot u-boot-rockchip.bin --out rk3568-emmc.dd
    ./mkdisk.py boot --medium emmc --slot b --pending 1 --out boot.img
    ./mkdisk.py check rk3568-emmc.dd
"""

import argparse
import binascii
import errno
import os
import shutil
import struct
import subprocess
import sys
import tempfile

MiB = 1024 * 1024
SECTOR = 512
EXT4_LABEL_OFFSET = 0x478
EXT4_LABEL_LEN = 16
FAT_LABEL_OFFSET = 71
UIMAGE_MAGIC = 0x27051956


# ---------------------------------------------------------------- layout

def read_layout(path):
    layout = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            layout[key.strip()] = value.strip().strip('"').strip("'")
    required = ("DISK_ID_EMMC", "DISK_ID_SD", "UBOOT_SEEK", "P1_START",
                "BOOT_MIB", "SLOT_MIB", "STORE_MIB", "DTB_NAME")
    missing = [key for key in required if key not in layout]
    if missing:
        raise SystemExit("layout.env: missing keys: " + ", ".join(missing))
    return layout


class Geometry:
    """Partition layout derived from layout.env.

    SLOTS=2 (Buildroot): p1 boot, p2 rootfs_a, p3 rootfs_b, p4 data.
    SLOTS=1 (Ubuntu):    p1 boot, p2 rootfs,   p3 data.
    """

    def __init__(self, layout, medium):
        self.layout = layout
        self.medium = medium
        self.disk_id = layout["DISK_ID_EMMC" if medium == "emmc" else "DISK_ID_SD"]
        self.uboot_seek = int(layout["UBOOT_SEEK"], 0)
        self.p1_start = int(layout["P1_START"], 0)
        self.boot_mib = int(layout["BOOT_MIB"], 0)
        self.slot_mib = int(layout["SLOT_MIB"], 0)
        self.store_mib = int(layout["STORE_MIB"], 0)
        self.slots = int(layout.get("SLOTS", "2"), 0)
        self.dtb = layout["DTB_NAME"]
        self.mmcdev = "0" if medium == "emmc" else "1"
        self.store_label = "store" if medium == "emmc" else "store_sd"

        if self.slots not in (1, 2):
            raise SystemExit("layout: SLOTS must be 1 or 2, got %d" % self.slots)

        self.boot_sectors = self.boot_mib * (MiB // SECTOR)
        self.slot_sectors = self.slot_mib * (MiB // SECTOR)
        self.store_sectors = self.store_mib * (MiB // SECTOR)

        # Partition table: the boot partition, one or two system partitions
        # and the data partition, in this order.
        self.parts = [dict(num=1, start=self.p1_start, sectors=self.boot_sectors,
                           type=0x0C, label="BOOT", role="boot")]
        start = self.p1_start + self.boot_sectors
        for index in range(self.slots):
            self.parts.append(dict(num=2 + index, start=start, sectors=self.slot_sectors,
                                   type=0x83, label=self.slot_label(index + 1),
                                   role="slot", slot=index + 1))
            start += self.slot_sectors
        self.data_part = 2 + self.slots
        self.parts.append(dict(num=self.data_part, start=start, sectors=self.store_sectors,
                               type=0x83, label=self.store_label, role="store"))
        self.total_sectors = start + self.store_sectors
        self.total_bytes = self.total_sectors * SECTOR

    def part(self, num):
        for part in self.parts:
            if part["num"] == num:
                return part
        raise SystemExit("layout: no partition %d" % num)

    def slot_part(self, slot):
        """1-based slot number -> partition number."""
        return slot + 1

    def slot_label(self, slot):
        """Filesystem label of a system partition."""
        return "rootfs_%s" % "ab"[slot - 1] if self.slots > 1 else "rootfs"

    def partuuid(self, part):
        return "%s-%02d" % (self.disk_id, part)

    def offset(self, part):
        return self.part(part)["start"] * SECTOR

    def size_bytes(self, part):
        return self.part(part)["sectors"] * SECTOR

    def describe(self):
        rows = [
            ("MBR", 0, "512 B", "disk id 0x" + self.disk_id),
            ("U-Boot", self.uboot_seek * SECTOR, "-", "u-boot-rockchip.bin"),
        ]
        for part in self.parts:
            if part["role"] == "boot":
                note = "FAT32, boot.scr" + (" + ab.state" if self.slots > 1 else "")
                name = "p1 boot"
            elif part["role"] == "slot":
                note = "%s, %s" % (part["label"], self.partuuid(part["num"]))
                name = "p%d %s" % (part["num"], part["label"])
            else:
                note = "%s, %s" % (part["label"], self.partuuid(part["num"]))
                name = "p%d data" % part["num"]
            if part["role"] == "boot":
                note = "%s, %s" % (note, self.partuuid(part["num"]))
            rows.append((name, self.offset(part["num"]), "%d MiB" % (part["sectors"] // (MiB // SECTOR)), note))
        out = ["layout: %s (disk id 0x%s, mmc %s, slots %d)"
               % (self.medium, self.disk_id, self.mmcdev, self.slots)]
        for name, off, size, note in rows:
            out.append("  %-12s %10d  %10s  %s" % (name, off, size, note))
        out.append("  total: %d MiB" % (self.total_bytes // MiB))
        return "\n".join(out)


# ---------------------------------------------------------------- MBR

def mbr_bytes(disk_id, partitions):
    """partitions: [(lba_start, sectors, type, bootable)] - at most 4 entries."""
    table = bytearray(SECTOR)
    struct.pack_into("<I", table, 440, int(disk_id, 16))
    for index, (start, count, ptype, bootable) in enumerate(partitions):
        entry = bytearray(16)
        entry[0] = 0x80 if bootable else 0x00
        entry[1:4] = b"\xfe\xff\xff"
        entry[4] = ptype
        entry[5:8] = b"\xfe\xff\xff"
        struct.pack_into("<I", entry, 8, start)
        struct.pack_into("<I", entry, 12, count)
        table[446 + index * 16: 446 + (index + 1) * 16] = entry
    table[510:512] = b"\x55\xaa"
    return bytes(table)


def parse_mbr(data):
    if data[510:512] != b"\x55\xaa":
        raise SystemExit("MBR: signature 0x55AA not found")
    disk_id = struct.unpack_from("<I", data, 440)[0]
    parts = []
    for index in range(4):
        entry = data[446 + index * 16: 446 + (index + 1) * 16]
        ptype = entry[4]
        if ptype == 0:
            continue
        start, count = struct.unpack_from("<II", entry, 8)
        parts.append((index + 1, ptype, start, count))
    return disk_id, parts


# ---------------------------------------------------------------- FAT32

def _fat_dirent(name, attr, cluster, size, date=0x5C21, time=0):
    entry = bytearray(32)
    entry[0:11] = name
    entry[11] = attr
    struct.pack_into("<H", entry, 14, time)
    struct.pack_into("<H", entry, 16, date)
    struct.pack_into("<H", entry, 18, date)
    struct.pack_into("<H", entry, 20, (cluster >> 16) & 0xFFFF)
    struct.pack_into("<H", entry, 22, time)
    struct.pack_into("<H", entry, 24, date)
    struct.pack_into("<H", entry, 26, cluster & 0xFFFF)
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


def fat32_image(path, size_bytes, label, files):
    """Create a FAT32 image with files in the root directory. files: {"NAME.EXT": bytes}."""
    if len(label) > 11:
        raise SystemExit("FAT: label too long: %s" % label)
    label11 = label.encode().ljust(11, b" ")

    total = size_bytes // SECTOR
    reserved, nfats, spc = 32, 2, 1

    fat_sectors = 1
    for _ in range(16):
        clusters = (total - reserved - nfats * fat_sectors) // spc
        need = ((clusters + 2) * 4 + SECTOR - 1) // SECTOR
        if need == fat_sectors:
            break
        fat_sectors = need
    data_start = reserved + nfats * fat_sectors
    clusters = (total - data_start) // spc
    if clusters < 65525:
        raise SystemExit("FAT32: %d clusters is too few (need >= 65525)" % clusters)

    fat = bytearray(fat_sectors * SECTOR)
    struct.pack_into("<I", fat, 0, 0x0FFFFFF8)
    struct.pack_into("<I", fat, 4, 0x0FFFFFFF)
    struct.pack_into("<I", fat, 8, 0x0FFFFFFF)      # cluster 2 = root directory

    root = bytearray(SECTOR)
    root[0:32] = _fat_dirent(label11, 0x08, 0, 0)   # volume label entry

    next_cluster = 3
    placements = []
    for index, (name, data) in enumerate(sorted(files.items())):
        count = max(1, (len(data) + spc * SECTOR - 1) // (spc * SECTOR))
        if next_cluster + count > clusters + 2:
            raise SystemExit("FAT32: no space for %s" % name)
        first = next_cluster
        for i in range(count):
            cluster = first + i
            struct.pack_into("<I", fat, cluster * 4,
                             0x0FFFFFFF if i == count - 1 else cluster + 1)
        next_cluster += count
        root[(index + 1) * 32:(index + 2) * 32] = _fat_dirent(
            name.encode().ljust(11, b" "), 0x20, first, len(data))
        placements.append((first, data))

    vol_id = 0x35680001
    bs = bytearray(SECTOR)
    bs[0:3] = b"\xeb\x58\x90"
    bs[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", bs, 11, SECTOR)
    bs[13] = spc
    struct.pack_into("<H", bs, 14, reserved)
    bs[16] = nfats
    struct.pack_into("<H", bs, 17, 0)
    struct.pack_into("<H", bs, 19, 0)
    bs[21] = 0xF8
    struct.pack_into("<H", bs, 22, 0)
    struct.pack_into("<H", bs, 24, 63)
    struct.pack_into("<H", bs, 26, 255)
    struct.pack_into("<I", bs, 28, 0)
    struct.pack_into("<I", bs, 32, total)
    struct.pack_into("<I", bs, 36, fat_sectors)
    struct.pack_into("<H", bs, 40, 0)
    struct.pack_into("<H", bs, 42, 0)
    struct.pack_into("<I", bs, 44, 2)
    struct.pack_into("<H", bs, 48, 1)
    struct.pack_into("<H", bs, 50, 6)
    bs[64] = 0x80
    bs[66] = 0x29
    struct.pack_into("<I", bs, 67, vol_id)
    bs[71:82] = label11
    bs[82:90] = b"FAT32   "
    bs[510:512] = b"\x55\xaa"

    free = clusters - (next_cluster - 3)
    fsinfo = bytearray(SECTOR)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<I", fsinfo, 484, 0x61417272)
    struct.pack_into("<I", fsinfo, 488, free)
    struct.pack_into("<I", fsinfo, 492, next_cluster)
    struct.pack_into("<I", fsinfo, 508, 0xAA550000)

    with open(path, "wb") as fh:
        fh.truncate(size_bytes)
        fh.write(bs)
        fh.write(fsinfo)
        fh.seek(6 * SECTOR)
        fh.write(bs)
        fh.write(fsinfo)
        for i in range(nfats):
            fh.seek((reserved + i * fat_sectors) * SECTOR)
            fh.write(fat)
        fh.seek(data_start * SECTOR)
        fh.write(root)
        for first, data in placements:
            fh.seek((data_start + (first - 2) * spc) * SECTOR)
            fh.write(data)
    return path


def fat_read_files(part):
    """Read the root directory of a FAT32 partition image: {NAME.EXT: bytes}."""
    bs = part[:512]
    if bs[510:512] != b"\x55\xaa":
        raise ValueError("no FAT boot signature")
    if bs[82:87] != b"FAT32":
        raise ValueError("not a FAT32 volume")
    reserved = struct.unpack_from("<H", bs, 14)[0]
    nfats = bs[16]
    spc = bs[13]
    fatsz = struct.unpack_from("<I", bs, 36)[0]
    root_clus = struct.unpack_from("<I", bs, 44)[0]
    data_start = (reserved + nfats * fatsz) * spc
    fat = part[reserved * SECTOR:(reserved + fatsz) * SECTOR]

    def chain(cluster):
        out = []
        while 2 <= cluster < 0x0FFFFFF8:
            out.append(cluster)
            cluster = struct.unpack_from("<I", fat, cluster * 4)[0]
        return out

    def read_chain(cluster):
        return b"".join(part[(data_start + (c - 2) * spc) * SECTOR:
                             (data_start + (c - 2) * spc + 1) * SECTOR]
                        for c in chain(cluster))

    files = {}
    root = read_chain(root_clus)
    for i in range(0, len(root), 32):
        entry = root[i:i + 32]
        if entry[0] == 0:
            break
        if entry[11] == 0x0F or entry[11] & 0x08:      # LFN entry or volume label
            continue
        name = entry[0:11].decode("ascii", "replace").strip()
        cluster = (struct.unpack_from("<H", entry, 20)[0] << 16) | \
                  struct.unpack_from("<H", entry, 26)[0]
        size = struct.unpack_from("<I", entry, 28)[0]
        files[name] = read_chain(cluster)[:size] if size else b""
    return files


def fat_label(path, offset=0):
    with open(path, "rb") as fh:
        fh.seek(offset + FAT_LABEL_OFFSET)
        return fh.read(11).decode("utf-8", "replace").strip()


# ---------------------------------------------------------------- boot.scr

def uimage_script(data, name=b"boot.scr"):
    """Wrap a script into a legacy uImage exactly as "mkimage -T script" does.

    The payload is not the bare script: mkimage writes a length table first,
    because scripts are multi-image files with a single component:

        4 bytes  script length, big endian
        4 bytes  zero, end of the table
        N bytes  script itself

    U-Boot's image_locate_script() reads the first word as the length, then
    skips the table by scanning for the zero word, and only then runs the
    script. A bare script here makes U-Boot run garbage and fail with
    "Boot failed (err=1)" and no message.
    """
    payload = struct.pack(">II", len(data), 0) + data
    header = bytearray(64)
    struct.pack_into(">I", header, 0, UIMAGE_MAGIC)
    struct.pack_into(">I", header, 8, 0)                 # timestamp
    struct.pack_into(">I", header, 12, len(payload))     # payload size
    struct.pack_into(">I", header, 16, 0)                # load address
    struct.pack_into(">I", header, 20, 0)                # entry point
    struct.pack_into(">I", header, 24, binascii.crc32(payload) & 0xFFFFFFFF)
    header[28] = 5                                       # IH_OS_LINUX
    header[29] = 22                                      # IH_ARCH_ARM64
    header[30] = 6                                       # IH_TYPE_SCRIPT
    header[31] = 0                                       # IH_COMP_NONE
    header[32:32 + len(name)] = name
    struct.pack_into(">I", header, 4, 0)
    struct.pack_into(">I", header, 4, binascii.crc32(bytes(header)) & 0xFFFFFFFF)
    return bytes(header) + payload


def uimage_script_check(img):
    """Validate a script uImage the way U-Boot does; returns the script text."""
    if len(img) < 72:
        raise ValueError("script image is too short")
    if struct.unpack_from(">I", img, 0)[0] != UIMAGE_MAGIC:
        raise ValueError("bad magic")
    hdr = bytearray(img[:64])
    hcrc = struct.unpack_from(">I", hdr, 4)[0]
    struct.pack_into(">I", hdr, 4, 0)
    if binascii.crc32(bytes(hdr)) & 0xFFFFFFFF != hcrc:
        raise ValueError("bad header crc")
    size = struct.unpack_from(">I", img, 12)[0]
    payload = img[64:64 + size]
    if binascii.crc32(payload) & 0xFFFFFFFF != struct.unpack_from(">I", img, 24)[0]:
        raise ValueError("bad data crc")
    if img[30] != 6:
        raise ValueError("not a script image")
    length, term = struct.unpack_from(">II", payload, 0)
    if length == 0:
        raise ValueError("empty script")
    if term != 0:
        raise ValueError("length table is not terminated")
    if length != size - 8:
        raise ValueError("length table says %d bytes, payload has %d" % (length, size - 8))
    return payload[8:]


def render_boot_script(template_path, geometry):
    with open(template_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    text = (text.replace("__MMCDEV__", geometry.mmcdev)
                .replace("__ROOT_A__", geometry.partuuid(2))
                .replace("__ROOT_B__", geometry.partuuid(geometry.slot_part(2)))
                .replace("__ROOT__", geometry.partuuid(2))
                .replace("__DTB__", geometry.dtb))
    return text.encode()


def state_file(slot="a", tries=0, pending=0):
    return ("slot=%s\ntries=%d\npending=%d\n" % (slot, tries, pending)).encode()


def prepare_boot(geometry, workdir, slot="a", tries=0, pending=0, template=None):
    """Build the p1 FAT32 image.

    With SLOTS=2 the boot script selects a slot and keeps /ab.state;
    with SLOTS=1 it just loads the single rootfs and there is no state file.
    """
    path = os.path.join(workdir, "boot.img")
    here = os.path.dirname(os.path.abspath(__file__))
    if template is None:
        template = os.path.join(here, "boot.cmd.in" if geometry.slots > 1
                                else "boot-single.cmd.in")
    files = {"BOOT.SCR": uimage_script(render_boot_script(template, geometry))}
    if geometry.slots > 1:
        files["AB.STATE"] = state_file(slot, tries, pending)
    fat32_image(path, geometry.size_bytes(1), "BOOT", files)
    return path


# ---------------------------------------------------------------- ext4 helpers

def run(cmd, **kwargs):
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        raise SystemExit("command failed: %s\n%s%s" % (" ".join(cmd), result.stdout, result.stderr))
    return result.stdout


def ext4_label(path, offset=0):
    with open(path, "rb") as fh:
        fh.seek(offset + EXT4_LABEL_OFFSET)
        raw = fh.read(EXT4_LABEL_LEN)
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")


def debugfs_read(image, path):
    result = subprocess.run(["debugfs", "-R", "cat %s" % path, image],
                            capture_output=True)
    if result.returncode != 0:
        return None
    return result.stdout or None


def ext4_list_dir(image, path="/boot"):
    """Names in a directory of an unmounted ext2/ext4 image, or None."""
    result = subprocess.run(["debugfs", "-R", "ls -l %s" % path, image],
                            capture_output=True, text=True)
    if result.returncode != 0:
        return None
    names = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if parts:
            names.add(parts[-1])
    names.discard(".")
    names.discard("..")
    return names


def debugfs_write(image, path, content):
    with tempfile.NamedTemporaryFile("wb", delete=False) as tmp:
        tmp.write(content)
        tmp_name = tmp.name
    try:
        subprocess.run(["debugfs", "-w", "-R", "rm %s" % path, image],
                       capture_output=True)
        run(["debugfs", "-w", "-R", "write %s %s" % (tmp_name, path), image])
        subprocess.run(["debugfs", "-w", "-R", "sif %s mode 0100644" % path, image],
                       capture_output=True)
    finally:
        os.unlink(tmp_name)


def patch_placeholders(image, geometry, slot):
    replacements = {
        b"__ROOT_PARTUUID__": geometry.partuuid(slot + 1).encode(),
        b"__BOOT_PARTUUID__": geometry.partuuid(1).encode(),
        b"__DATA_PARTUUID__": geometry.partuuid(geometry.data_part).encode(),
    }
    touched = []
    for path in ("/boot/extlinux/extlinux.conf", "/etc/fstab"):
        content = debugfs_read(image, path)
        if content is None:
            continue
        updated = content
        for old, new in replacements.items():
            updated = updated.replace(old, new)
        if updated != content:
            debugfs_write(image, path, updated)
            touched.append(path)
    return touched


def check_fit(path, size_bytes, what):
    """Make sure the filesystem fits into its partition.

    The filesystem is never grown: the image stays as small as the rootfs that
    Buildroot produced. Need more room in the slot - raise SLOT_MIB in
    layout.env and BR2_TARGET_ROOTFS_EXT2_SIZE together.
    """
    have = os.path.getsize(path)
    if have > size_bytes:
        raise SystemExit(
            "%s: rootfs is %d MiB, larger than the %d MiB partition; "
            "raise SLOT_MIB in layout.env (and keep BR2_TARGET_ROOTFS_EXT2_SIZE "
            "in sync)" % (what, have // MiB, size_bytes // MiB))


def prepare_slot(rootfs, geometry, slot, workdir):
    """slot: 1 = A, 2 = B (with SLOTS=1 only slot 1 exists)."""
    name = "slot-%s.img" % "ab"[slot - 1] if geometry.slots > 1 else "rootfs.img"
    target = os.path.join(workdir, name)
    run(["cp", "--sparse=always", "--reflink=auto", rootfs, target])
    what = "slot %s" % "ab"[slot - 1] if geometry.slots > 1 else "rootfs"
    check_fit(target, geometry.size_bytes(slot + 1), what)
    run(["tune2fs", "-L", geometry.slot_label(slot), target])
    touched = patch_placeholders(target, geometry, slot)
    return target, touched


def prepare_store(geometry, workdir, source=None):
    target = os.path.join(workdir, "store.img")
    if source:
        run(["cp", "--sparse=always", "--reflink=auto", source, target])
        check_fit(target, geometry.size_bytes(geometry.data_part), "data partition")
        run(["tune2fs", "-L", geometry.store_label, target])
        return target
    run(["truncate", "-s", "%dM" % geometry.store_mib, target])
    run(["mkfs.ext4", "-q", "-F", "-m", "0", "-E", "lazy_itable_init=1",
         "-L", geometry.store_label, target])
    return target


def write_at(image, source, offset):
    """Copy source into image at offset, skipping holes (SEEK_DATA/SEEK_HOLE)."""
    size = os.path.getsize(source)
    with open(image, "r+b") as dst, open(source, "rb") as src:
        try:
            pos = 0
            while pos < size:
                try:
                    data_start = os.lseek(src.fileno(), pos, os.SEEK_DATA)
                except OSError as exc:
                    # ENXIO: the rest of the file is a hole, nothing to copy.
                    # Anything else: SEEK_DATA is not supported, copy it all.
                    if exc.errno == errno.ENXIO:
                        break
                    raise
                hole_start = os.lseek(src.fileno(), data_start, os.SEEK_HOLE)
                src.seek(data_start)
                dst.seek(offset + data_start)
                remaining = hole_start - data_start
                while remaining > 0:
                    chunk = src.read(min(8 * MiB, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    remaining -= len(chunk)
                pos = hole_start
        except OSError:
            src.seek(0)
            dst.seek(offset)
            shutil.copyfileobj(src, dst, 8 * MiB)


# ---------------------------------------------------------------- build

def cmd_build(args):
    layout = read_layout(args.layout)
    geometry = Geometry(layout, args.medium)

    for path in (args.rootfs, args.uboot):
        if not os.path.isfile(path):
            raise SystemExit("input not found: %s" % path)

    uboot_size = os.path.getsize(args.uboot)
    uboot_room = geometry.offset(1) - geometry.uboot_seek * SECTOR
    if uboot_size > uboot_room:
        raise SystemExit(
            "u-boot-rockchip.bin (%d KiB) does not fit before p1 at sector %d: "
            "only %d KiB after sector %d" % (
                uboot_size // 1024, geometry.part(1)["start"],
                uboot_room // 1024, geometry.uboot_seek))

    rootfs_size = os.path.getsize(args.rootfs)
    if rootfs_size > geometry.slot_mib * MiB:
        raise SystemExit(
            "rootfs (%d MiB) does not fit into the system partition (%d MiB); "
            "raise SLOT_MIB in layout.env (and keep BR2_TARGET_ROOTFS_EXT2_SIZE "
            "in sync)" % (rootfs_size // MiB, geometry.slot_mib))

    # boot.scr loads /boot/Image and /boot/<DTB_NAME> out of the slot, so a
    # missing file means a kernel that was not rebuilt or a typo in layout.env.
    # Failing here is cheaper than finding it on the board.
    boot_files = ext4_list_dir(args.rootfs)
    if boot_files is not None:
        missing = [name for name in ("Image", geometry.dtb)
                   if name not in boot_files]
        if missing:
            raise SystemExit(
                "rootfs has no %s in /boot: rebuild it (Buildroot: "
                "'make -C ../../output linux-rebuild' and 'make force-rootfs'; "
                "Ubuntu: './scripts/build_images.sh') and check DTB_NAME in "
                "layout.env" % ", ".join(missing))

    print(geometry.describe())

    workdir = tempfile.mkdtemp(prefix="mkdisk-")
    try:
        slots = []
        for slot in range(1, geometry.slots + 1):
            path, touched = prepare_slot(args.rootfs, geometry, slot, workdir)
            slots.append(path)
            if geometry.slots > 1:
                print("  slot %s: %s (label %s, patched: %s)"
                      % ("ab"[slot - 1], os.path.basename(path),
                         geometry.slot_label(slot), ", ".join(touched) or "nothing"))
            else:
                print("  rootfs: %s (label %s, patched: %s)"
                      % (os.path.basename(path), geometry.slot_label(slot),
                         ", ".join(touched) or "nothing"))

        boot = prepare_boot(geometry, workdir, args.slot, args.tries, args.pending)
        if geometry.slots > 1:
            print("  boot:   boot.img (FAT32 BOOT, boot.scr + ab.state slot=%s pending=%d)"
                  % (args.slot, args.pending))
        else:
            print("  boot:   boot.img (FAT32 BOOT, boot.scr, single rootfs)")

        store = prepare_store(geometry, workdir, args.store)
        print("  data:   %s (label %s)" % (os.path.basename(store), geometry.store_label))

        out = args.out
        tmp_out = out + ".part"
        with open(tmp_out, "wb") as fh:
            fh.truncate(geometry.total_bytes)

        partitions = [(part["start"], part["sectors"], part["type"], part["num"] == 1)
                      for part in geometry.parts]
        mbr = mbr_bytes(geometry.disk_id, partitions)
        with open(tmp_out, "r+b") as fh:
            fh.write(mbr)
            fh.seek(geometry.uboot_seek * SECTOR)
            with open(args.uboot, "rb") as ub:
                fh.write(ub.read())

        write_at(tmp_out, boot, geometry.offset(1))
        for index, path in enumerate(slots):
            write_at(tmp_out, path, geometry.offset(2 + index))
        write_at(tmp_out, store, geometry.offset(geometry.data_part))

        if args.keep:
            os.makedirs(args.keep, exist_ok=True)
            names = [("boot.img", boot), ("store.img", store)]
            for index, path in enumerate(slots):
                if geometry.slots > 1:
                    names.append(("slot-%s.img" % "ab"[index], path))
                else:
                    names.append(("rootfs.img", path))
            for name, src in names:
                run(["cp", "--sparse=always", "--reflink=auto", src,
                     os.path.join(args.keep, name)])
            with open(os.path.join(args.keep, "mbr.dat"), "wb") as fh:
                fh.write(mbr)

        os.replace(tmp_out, out)
        print("  image:  %s (%d MiB)" % (out, geometry.total_bytes // MiB))
        verify(out, geometry)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def cmd_boot(args):
    """Build only the boot partition (used to update p1)."""
    layout = read_layout(args.layout)
    geometry = Geometry(layout, args.medium)
    workdir = tempfile.mkdtemp(prefix="mkboot-")
    try:
        boot = prepare_boot(geometry, workdir, args.slot, args.tries, args.pending)
        shutil.copyfile(boot, args.out)
        if geometry.slots > 1:
            print("[+] %s (FAT32 BOOT, slot=%s tries=%d pending=%d)"
                  % (args.out, args.slot, args.tries, args.pending))
        else:
            print("[+] %s (FAT32 BOOT, single rootfs)" % args.out)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- verify

def verify(path, geometry):
    with open(path, "rb") as fh:
        head = fh.read(SECTOR)
        disk_id, parts = parse_mbr(head)
        fh.seek(geometry.uboot_seek * SECTOR)
        magic = fh.read(4)

    if int(geometry.disk_id, 16) != disk_id:
        raise SystemExit("verify: disk id mismatch (0x%08x)" % disk_id)
    if magic != b"RKNS":
        raise SystemExit("verify: no RKNS magic at sector %d" % geometry.uboot_seek)

    expected = [(part["num"], part["start"], part["sectors"], part["type"])
                for part in geometry.parts]
    if len(parts) != len(expected):
        raise SystemExit("verify: expected %d partitions, found %d"
                         % (len(expected), len(parts)))
    for (num, ptype, start, count), (enum, estart, ecount, etype) in zip(parts, expected):
        if (start, count, ptype) != (estart, ecount, etype):
            raise SystemExit("verify: partition %d is %d+%d type 0x%02x, "
                             "expected %d+%d type 0x%02x"
                             % (num, start, count, ptype, estart, ecount, etype))

    if fat_label(path, geometry.offset(1)) != "BOOT":
        raise SystemExit("verify: p1 is not a FAT32 volume labelled BOOT")
    for part in geometry.parts:
        if part["role"] == "boot":
            continue
        got = ext4_label(path, geometry.offset(part["num"]))
        if got != part["label"]:
            raise SystemExit("verify: partition %d label '%s', expected '%s'"
                             % (part["num"], got, part["label"]))

    with open(path, "rb") as fh:
        fh.seek(geometry.offset(1))
        boot = fh.read(geometry.size_bytes(1))
    pos = boot.find(struct.pack(">I", UIMAGE_MAGIC))
    if pos < 0:
        raise SystemExit("verify: boot.scr (uImage) not found on p1")
    try:
        check_boot_partition(boot, geometry.slots)
    except ValueError as exc:
        raise SystemExit("verify: boot partition is invalid: %s" % exc)
    print("  verify: MBR, RKNS, %d partitions, FAT32 BOOT, boot.scr, labels - OK"
          % len(geometry.parts))


def check_boot_partition(data, slots=2):
    """Validate a p1 image: FAT32, label BOOT, valid boot.scr, ab.state if A/B."""
    files = fat_read_files(data)
    bs = data[:512]
    label = bs[71:82].decode("ascii", "replace").strip()
    if label != "BOOT":
        raise ValueError("volume label is '%s', expected BOOT" % label)
    if "BOOT.SCR" not in files:
        raise ValueError("boot.scr is missing")
    script = uimage_script_check(files["BOOT.SCR"])
    if b"booti" not in script:
        raise ValueError("boot.scr does not boot a kernel")
    if slots > 1:
        if b"fatload" not in script or b"ab.state" not in script:
            raise ValueError("boot.scr is not the A/B script")
        if "AB.STATE" not in files:
            raise ValueError("ab.state is missing")
        state = files["AB.STATE"].decode()
        keys = dict(line.split("=", 1) for line in state.split() if "=" in line)
        for key in ("slot", "tries", "pending"):
            if key not in keys:
                raise ValueError("ab.state has no '%s'" % key)
        if keys["slot"] not in ("a", "b"):
            raise ValueError("ab.state slot is '%s'" % keys["slot"])
        return keys, len(script)
    if "AB.STATE" in files:
        raise ValueError("ab.state must not be present with a single rootfs")
    return {}, len(script)


def cmd_check_boot(args):
    layout = read_layout(args.layout)
    slots = int(layout.get("SLOTS", "2"), 0)
    with open(args.image, "rb") as fh:
        data = fh.read()
    try:
        keys, size = check_boot_partition(data, slots)
    except ValueError as exc:
        raise SystemExit("check-boot: %s" % exc)
    print("boot partition: %s (%d MiB, slots %d)"
          % (args.image, len(data) // MiB, slots))
    if slots > 1:
        print("  FAT32 BOOT, boot.scr %d bytes, ab.state slot=%s tries=%s pending=%s"
              % (size, keys["slot"], keys["tries"], keys["pending"]))
    else:
        print("  FAT32 BOOT, boot.scr %d bytes, single rootfs" % size)
    # Show the command line the script will pass to the kernel, so it can be
    # checked without booting the board.
    try:
        script = uimage_script_check(fat_read_files(data)["BOOT.SCR"])
    except (ValueError, KeyError):
        script = b""
    for line in script.decode("utf-8", "replace").splitlines():
        if line.strip().startswith("setenv bootargs"):
            print("  " + line.strip())
            break
    print("  check-boot: OK")


def cmd_check(args):
    with open(args.image, "rb") as fh:
        head = fh.read(SECTOR)
    disk_id, parts = parse_mbr(head)
    print("image: %s (%d MiB)" % (args.image, os.path.getsize(args.image) // MiB))
    print("disk id: 0x%08x" % disk_id)
    for num, ptype, start, count in parts:
        if ptype == 0x0C:
            label = fat_label(args.image, start * SECTOR)
            kind = "fat32"
        else:
            label = ext4_label(args.image, start * SECTOR)
            kind = "ext4"
        print("  p%d: start=%d size=%d (%d MiB) type=0x%02x %s label=%s partuuid=%08x-%02d"
              % (num, start, count, count * SECTOR // MiB, ptype, kind, label,
                 disk_id, num))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    default_layout = os.path.join(os.path.dirname(os.path.abspath(__file__)), "layout.env")

    build = sub.add_parser("build", help="assemble the raw disk image")
    build.add_argument("--medium", choices=("emmc", "sd"), required=True)
    build.add_argument("--rootfs", required=True)
    build.add_argument("--uboot", required=True)
    build.add_argument("--store", help="prebuilt data partition image (otherwise empty)")
    build.add_argument("--out", required=True)
    build.add_argument("--slot", choices=("a", "b"), default="a",
                       help="slot to boot from (default: a)")
    build.add_argument("--tries", type=int, default=0)
    build.add_argument("--pending", type=int, default=0)
    build.add_argument("--keep", help="directory for boot.img/slot-a/slot-b/store/mbr.dat")
    build.add_argument("--layout", default=default_layout)
    build.set_defaults(func=cmd_build)

    boot = sub.add_parser("boot", help="build only the p1 boot partition")
    boot.add_argument("--medium", choices=("emmc", "sd"), required=True)
    boot.add_argument("--out", required=True)
    boot.add_argument("--slot", choices=("a", "b"), default="a")
    boot.add_argument("--tries", type=int, default=0)
    boot.add_argument("--pending", type=int, default=0)
    boot.add_argument("--layout", default=default_layout)
    boot.set_defaults(func=cmd_boot)

    cb = sub.add_parser("check-boot", help="validate a p1 boot partition image")
    cb.add_argument("image")
    cb.add_argument("--layout", default=default_layout)
    cb.set_defaults(func=cmd_check_boot)

    check = sub.add_parser("check", help="print the layout of a finished image")
    check.add_argument("image")
    check.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
