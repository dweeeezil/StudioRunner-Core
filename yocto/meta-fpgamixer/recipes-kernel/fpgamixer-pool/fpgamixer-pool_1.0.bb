SUMMARY = "FPGAmixer port pool driver: the rings between the PL and the bridges"
DESCRIPTION = "Out-of-tree platform driver for the FPGAmixer port pool (D3): \
allocates the two DDR rings of the PL's pcm_pool_link, programs and enables it, \
and gives userspace /dev/fpgamixer-pool (mmap of the status window and the \
rings, read/poll for its interrupt). Bound by the device tree (compatible \
fpgamixer,pcm-pool, in system-user.dtsi) and loaded by udev from its modalias. \
Replaces fpgamixer-link-card. See docs/discovery_proposal_2026-12-15.md sec. 15 \
in the repo."
LICENSE = "GPL-2.0-only"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/GPL-2.0-only;md5=801f80980d171dd6425610833a22dbe6"

inherit module

FILESEXTRAPATHS:prepend := "${THISDIR}/files:"
SRC_URI = " \
    file://Makefile \
    file://fpgamixer-pool.c \
"

S = "${WORKDIR}"

RPROVIDES:${PN} += "kernel-module-fpgamixer-pool"
