# burn/Makefile — build raw disk images for NMS-SM-RK3568 with two system slots.
#
#   make                 build rk3568-br-emmc.dd and rk3568-br-sd.dd
#   make boot            only the p1 boot partition (FAT32: boot.scr + ab.state)
#   make check           print the layout of the finished images
#   make slots-only      image without the data partition (for eMMC updates)
#   make force-rootfs    rebuild rootfs.ext2 in Buildroot and the images
#   make clean           remove generated files in burn/
#   make force           clean + all
#
# The layout comes from layout.env — the same file used by the Ubuntu build
# (scripts/build_images.sh), so the two schemes cannot diverge.
#
# U-Boot is built by Buildroot (BR2_TARGET_UBOOT, version 2024.01) and lands in
# output/images/u-boot-rockchip.bin. The A/B logic lives in boot.scr and the
# /ab.state file, so U-Boot itself does not need A/B support.

include layout.env

BUNDLE   := $(CURDIR)/rk3568-br-release.tar.xz
SHA256   := $(CURDIR)/SHA256SUMS

CURDIR   := $(shell pwd)
OUTPUT   ?= $(CURDIR)/../../output
IMAGES   := $(OUTPUT)/images
ROOTFS_IN := $(IMAGES)/rootfs.ext2
UBOOT_IN  := $(IMAGES)/u-boot-rockchip.bin

PYTHON   ?= python3
MKDISK   := $(CURDIR)/mkdisk.py
LAYOUT   := $(CURDIR)/layout.env
BOOTCMD  := $(CURDIR)/boot.cmd.in
BURN_SH  := $(CURDIR)/burn.sh

STORE_IMG := $(CURDIR)/store.img
BOOT_IMG  := $(CURDIR)/boot.img
SLOT_A    := $(CURDIR)/slot-a.img
SLOT_B    := $(CURDIR)/slot-b.img
MBR_DAT   := $(CURDIR)/mbr.dat
UBOOT     := $(CURDIR)/u-boot-rockchip.bin
DDR_BIN   := $(CURDIR)/rk3568_ddr_1332MHz_v1.23.bin
USBPLUG   := $(CURDIR)/rk356x_usbplug_v1.17.bin

DD_EMMC  := $(CURDIR)/rk3568-br-emmc.dd
DD_SD    := $(CURDIR)/rk3568-br-sd.dd
DD_SLOTS := $(CURDIR)/rk3568-br-emmc-slots.dd

# Everything burn.sh needs at runtime.  The full .dd images already contain
# the data partition, so store.img is not shipped separately.
RELEASE_FILES := $(BURN_SH) $(DD_EMMC) $(DD_SD) \
                 $(BOOT_IMG) $(SLOT_A) $(SLOT_B) $(MBR_DAT) \
                 $(UBOOT) $(DDR_BIN) $(USBPLUG) \
                 $(LAYOUT) $(MKDISK) $(BOOTCMD) $(CURDIR)/README.txt

RELEASE_DIR := $(CURDIR)/release-stage

.PHONY: all release check clean force force-rootfs slots-only rootfs uboot boot

all: $(DD_EMMC) $(DD_SD)
	@echo "[+] done:"
	@ls -lh $(DD_EMMC) $(DD_SD)

# --- release bundle --------------------------------------------------------

release: $(BUNDLE)
	@echo "[+] release bundle ready:"
	@ls -lh $(BUNDLE)

$(BUNDLE): $(RELEASE_FILES)
	rm -rf $(RELEASE_DIR)
	mkdir -p $(RELEASE_DIR)/burn
	cp -a $(RELEASE_FILES) $(RELEASE_DIR)/burn/
	cd $(RELEASE_DIR)/burn && sha256sum $(notdir $(RELEASE_FILES)) > SHA256SUMS
	tar -cSJf $@ -C $(RELEASE_DIR) burn
	rm -rf $(RELEASE_DIR)


# --- Buildroot inputs ------------------------------------------------------

rootfs: $(ROOTFS_IN)

$(ROOTFS_IN):
	$(MAKE) -C $(OUTPUT)

uboot: $(UBOOT)

$(UBOOT): $(UBOOT_IN)
	cp -f $< $@

$(UBOOT_IN):
	@echo "ERROR: $@ not found" >&2
	@echo "U-Boot is built by Buildroot: run 'make -C $(OUTPUT)' first." >&2
	@exit 1

# --- images ----------------------------------------------------------------

# The empty data partition is built once and reused: the label
# (store / store_sd) is set while assembling each image.
$(STORE_IMG): $(LAYOUT)
	truncate -s $(STORE_MIB)M $@
	mkfs.ext4 -q -F -m 0 -E lazy_itable_init=1 $@

# Boot partition: FAT32 with boot.scr and the initial ab.state (slot=a, pending=0).
boot: $(BOOT_IMG)

$(BOOT_IMG): $(LAYOUT) $(MKDISK) $(BOOTCMD)
	$(PYTHON) $(MKDISK) boot --medium emmc --slot a --tries 0 --pending 0 --out $@

$(DD_EMMC): $(ROOTFS_IN) $(UBOOT) $(STORE_IMG) $(LAYOUT) $(MKDISK) $(BOOTCMD)
	$(PYTHON) $(MKDISK) build --medium emmc --rootfs $(ROOTFS_IN) \
		--uboot $(UBOOT) --store $(STORE_IMG) --out $@ --keep $(CURDIR)

$(DD_SD): $(ROOTFS_IN) $(UBOOT) $(STORE_IMG) $(LAYOUT) $(MKDISK) $(BOOTCMD)
	$(PYTHON) $(MKDISK) build --medium sd --rootfs $(ROOTFS_IN) \
		--uboot $(UBOOT) --store $(STORE_IMG) --out $@

# Update image: everything up to the start of the data partition, which is
# left untouched.
slots-only: $(DD_EMMC)
	@start=$$(( $(P1_START) * 512 )); boot=$$(( $(BOOT_MIB) * 1048576 )); \
	slot=$$(( $(SLOT_MIB) * 1048576 )); size=$$(( start + boot + $(SLOTS) * slot )); \
	cp --sparse=always $(DD_EMMC) $(DD_SLOTS); \
	truncate -s $$size $(DD_SLOTS); \
	echo "[+] $(DD_SLOTS) ($$(( size / 1048576 )) MiB)"

# --- verification and cleanup ----------------------------------------------

check: $(DD_EMMC) $(DD_SD)
	@for img in $(DD_EMMC) $(DD_SD); do \
		echo "== $$img"; \
		$(PYTHON) $(MKDISK) check $$img; \
	done

force-rootfs:
	rm -f $(ROOTFS_IN)
	$(MAKE) -C $(OUTPUT)
	$(MAKE) all

clean:
	rm -f $(DD_EMMC) $(DD_SD) $(DD_SLOTS) $(BUNDLE) $(SHA256) \
		boot.img slot-a.img slot-b.img store.img mbr.dat \
		u-boot-rockchip.bin
	rm -rf $(RELEASE_DIR)


force: clean all