#!/bin/bash
# burn.sh — flash NMS-SM-RK3568 (A/B layout).
#
#   sudo ./burn.sh emmc                 full eMMC flash (rk3568-br-emmc.dd)
#   sudo ./burn.sh emmc update          update MBR + U-Boot + p1 + slot A, keep slot B and data
#   sudo ./burn.sh emmc update b        same, but into slot B
#   sudo ./burn.sh emmc update both     update both slots, keep the data partition
#   sudo ./burn.sh emmc boot [a|b]      rewrite p1 only (boot.scr and ab.state)
#   sudo ./burn.sh sd /dev/sdX          write rk3568-br-sd.dd to an SD card
#   ./burn.sh verify                    check the images without flashing
#
# Layout (layout.env):
#   p1 FAT32  — boot.scr + ab.state (A/B logic, independent of the U-Boot env)
#   p2 ext4   — rootfs A
#   p3 ext4   — rootfs B
#   p4 ext4   — data (/opt)
#
# U-Boot is built by Buildroot (BR2_TARGET_UBOOT, 2024.01).

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=layout.env
. "$DIR/layout.env"

IMG_EMMC="$DIR/rk3568-br-emmc.dd"
IMG_SD="$DIR/rk3568-br-sd.dd"
MBR="$DIR/mbr.dat"
UBOOT="$DIR/u-boot-rockchip.bin"
SLOT_A="$DIR/slot-a.img"
SLOT_B="$DIR/slot-b.img"
DDR="$DIR/rk3568_ddr_1332MHz_v1.23.bin"
USBPLUG="$DIR/rk356x_usbplug_v1.17.bin"

P2_START=$(( P1_START + BOOT_MIB * 2048 ))
P3_START=$(( P2_START + SLOT_MIB * 2048 ))

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "[*] $*"; }
ok()   { echo "[+] $*"; }

need_root() { [ "$(id -u)" -eq 0 ] || die "root privileges required: sudo $0 $*"; }

# --- image checks without flashing -----------------------------------------

check_image() {
    local img="$1"
    [ -f "$img" ] || die "missing $img (build it: make -C $DIR)"
    python3 "$DIR/mkdisk.py" check "$img"
    local total need
    total=$(stat -c%s "$img")
    need=$(( (P1_START + BOOT_MIB * 2048 + 2 * SLOT_MIB * 2048) * 512 ))
    [ "$total" -ge "$need" ] || die "$img is smaller than the layout in layout.env"
    ok "$(basename "$img") matches layout.env"
}

cmd_verify() {
    check_image "$IMG_EMMC"
    check_image "$IMG_SD"
}

# --- SD card ---------------------------------------------------------------

cmd_sd() {
    local dev="${1:-}"
    [ -n "$dev" ] || die "usage: $0 sd /dev/sdX"
    [ -b "$dev" ] || die "$dev is not a block device"
    need_root "sd $dev"
    check_image "$IMG_SD"

    local root_src
    root_src=$(findmnt -no SOURCE / 2>/dev/null || true)
    case "$root_src" in
        "$dev"|"$dev"*) die "$dev holds the host root filesystem" ;;
    esac

    local isz dsz
    isz=$(stat -c%s "$IMG_SD")
    dsz=$(blockdev --getsize64 "$dev")
    [ "$dsz" -ge "$isz" ] || die "medium ($((dsz / 1048576)) MiB) is smaller than the image ($((isz / 1048576)) MiB)"

    lsblk "$dev"
    echo
    read -rp "This will destroy all data on $dev. Type the device path to continue: " answer
    [ "$answer" = "$dev" ] || die "cancelled"

    local nodes node
    nodes=$(part_nodes "$dev")
    for node in $nodes; do
        if findmnt -no TARGET "$node" >/dev/null 2>&1; then
            umount "$node" || die "$node is busy: unmount it and retry"
        fi
    done

    info "writing $IMG_SD -> $dev"
    dd if="$IMG_SD" of="$dev" bs=4M conv=fsync status=progress
    sync
    command -v partprobe >/dev/null && partprobe "$dev" 2>/dev/null || true
    command -v udevadm >/dev/null && udevadm settle 2>/dev/null || true

    [ -n "$nodes" ] && blkid $nodes || true
    ok "SD card is ready"
}

# --- eMMC through Maskrom --------------------------------------------------

maskrom_init() {
    need_root "emmc"
    command -v xrock >/dev/null || die "xrock not found in PATH"
    [ -f "$DDR" ]     || die "missing $DDR"
    [ -f "$USBPLUG" ] || die "missing $USBPLUG"
    lsusb | grep -q "2207:350a" || die "board is not in Maskrom mode (2207:350a)"
    ok "board is in Maskrom mode"
    xrock maskrom "$DDR" "$USBPLUG" --rc4-off || die "failed to initialise Maskrom"
    sleep 2
}

xrock_write() {
    local sector="$1" file="$2" what="$3"
    [ -f "$file" ] || die "missing $file"
    info "writing $what ($(basename "$file"), $(stat -c%s "$file") bytes) to sector $sector"
    xrock flash write "$sector" "$file" || die "write failed: $what"
}

check_mbr_file() {
    local f="$1"
    [ -f "$f" ] || die "missing $f"
    [ "$(od -An -tx1 -j510 -N2 "$f" | tr -d ' \n')" = "55aa" ] || \
        die "$f is not a valid MBR (no 55AA signature)"
}

check_uboot_file() {
    local f="$1"
    [ -f "$f" ] || die "missing $f"
    [ "$(head -c4 "$f")" = "RKNS" ] || die "$f has no RKNS signature at offset 0"
}

check_boot_file() {
    local f="$1"
    [ -f "$f" ] || die "missing $f"
    python3 "$DIR/mkdisk.py" check-boot "$f" >/dev/null || \
        die "$f is not a valid boot partition"
}

# Best-effort read-back: the maskrom loader does not always support reading
# flash, and xrock exits 0 even when the read fails, so a missing or short
# file is reported as a warning instead of a hard error.
readback() {
    local sector="$1" want="$2" what="$3" tmp got
    tmp=$(mktemp)
    if xrock flash read "$sector" 1 "$tmp" >/dev/null 2>&1 && [ -s "$tmp" ]; then
        got=$(stat -c%s "$tmp")
        if [ "$got" -lt 512 ]; then
            echo "[!] read-back: $what returned $got bytes, skipped" >&2
        elif head -c 512 "$want" | cmp -s - <(head -c 512 "$tmp"); then
            ok "read-back: $what matches"
        else
            echo "[!] read-back: $what differs from the source file" >&2
        fi
    else
        echo "[!] read-back not available from this loader, $what not re-read" >&2
    fi
    rm -f "$tmp"
}

# Boot partition with the requested state: slot and the unconfirmed-update flag.
make_boot_partition() {
    local slot="$1" pending="$2" out="$3"
    python3 "$DIR/mkdisk.py" boot --medium emmc --slot "$slot" \
        --tries 0 --pending "$pending" --out "$out" >/dev/null
}

cmd_emmc() {
    local mode="${1:-full}" what="${2:-a}" tmpdir boot_img
    case "$mode" in
        full|"")
            check_image "$IMG_EMMC"
            maskrom_init
            info "full flash: $IMG_EMMC"
            xrock_write 0 "$IMG_EMMC" "whole image"
            readback 0 "$IMG_EMMC" "MBR"
            ;;
        update)
            check_mbr_file "$MBR"
            check_uboot_file "$UBOOT"
            maskrom_init
            tmpdir=$(mktemp -d)
            boot_img="$tmpdir/boot.img"

            info "update: MBR + U-Boot + p1 + slot(s) $what; the data partition is untouched"
            xrock_write 0 "$MBR" "MBR"
            readback 0 "$MBR" "MBR"
            xrock_write "$UBOOT_SEEK" "$UBOOT" "U-Boot"
            readback "$UBOOT_SEEK" "$UBOOT" "U-Boot"

            case "$what" in
                a)
                    make_boot_partition a 0 "$boot_img"
                    check_boot_file "$boot_img"
                    xrock_write "$P1_START" "$boot_img" "p1 (slot=a)"
                    xrock_write "$P2_START" "$SLOT_A" "rootfs A"
                    ;;
                b)
                    # Boot into B right after flashing: pending=1, rollback after 2 attempts.
                    make_boot_partition b 1 "$boot_img"
                    check_boot_file "$boot_img"
                    xrock_write "$P1_START" "$boot_img" "p1 (slot=b, pending=1)"
                    xrock_write "$P3_START" "$SLOT_B" "rootfs B"
                    ;;
                both)
                    make_boot_partition a 0 "$boot_img"
                    check_boot_file "$boot_img"
                    xrock_write "$P1_START" "$boot_img" "p1 (slot=a)"
                    xrock_write "$P2_START" "$SLOT_A" "rootfs A"
                    xrock_write "$P3_START" "$SLOT_B" "rootfs B"
                    ;;
                *)
                    rm -rf "$tmpdir"
                    die "unknown slot: $what (a | b | both)"
                    ;;
            esac
            readback "$P1_START" "$boot_img" "p1"
            rm -rf "$tmpdir"
            ;;
        boot)
            # p1 only: iterate on boot.scr without rewriting a 6 GiB slot.
            maskrom_init
            tmpdir=$(mktemp -d)
            boot_img="$tmpdir/boot.img"
            make_boot_partition "$what" 0 "$boot_img"
            check_boot_file "$boot_img"
            info "update: p1 only (slot=$what, pending=0)"
            xrock_write "$P1_START" "$boot_img" "p1 (slot=$what)"
            readback "$P1_START" "$boot_img" "p1"
            rm -rf "$tmpdir"
            ;;
        *)
            die "unknown mode: $mode (full | update [a|b|both] | boot [a|b])"
            ;;
    esac
    ok "done. Power off, remove jumper X2 and power on."
}

case "${1:-}" in
    emmc)   shift; cmd_emmc "$@" ;;
    sd)     shift; cmd_sd "$@" ;;
    verify) shift; cmd_verify ;;
    *)
        sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
        exit 1
        ;;
esac
