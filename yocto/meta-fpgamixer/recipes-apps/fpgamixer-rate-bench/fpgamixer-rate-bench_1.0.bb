SUMMARY = "FPGAmixer D0 resampler benchmark (cost and quality of rate stages)"
DESCRIPTION = "Benchmarks the USB host front door's possible rate stages: \
libsamplerate (today's), speexdsp's resampler and our polyphase prototype \
(bridge_rate_poly.c), at 2 to 38 channels. NOT part of the image: built on \
its own and copied to the board for step D0 of \
docs/discovery_proposal_2026-12-15.md (sec. 12.2). speexdsp's resample.c is \
compiled in from its release tarball, so the binary needs only libsamplerate, \
which the image already has."
LICENSE = "MIT & BSD-3-Clause"
LIC_FILES_CHKSUM = " \
    file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302 \
    file://speexdsp-1.2.1/COPYING;md5=eff3f76350f52a99a3df5eec6b79c02a \
"

FILESEXTRAPATHS:prepend := "${THISDIR}/../fpgamixer-bridge-core:"
SRC_URI = " \
    file://bench_rate.c \
    file://bridge_rate_poly.c \
    file://bridge_rate_poly.h \
    file://bridge_rate_src.c \
    file://bridge_rate_src.h \
    file://bridge_core.h \
    http://downloads.xiph.org/releases/speex/speexdsp-1.2.1.tar.gz;name=speexdsp \
"
# the same tarball and checksum as poky's speexdsp_1.2.1.bb
SRC_URI[speexdsp.sha256sum] = "8c777343e4a6399569c72abc38a95b24db56882c83dbdb6c6424a5f4aeb54d3d"
S = "${WORKDIR}"

# alsa-lib for bridge_core.h's types only; nothing links it
DEPENDS = "alsa-lib libsamplerate0"

SPX = "${S}/speexdsp-1.2.1"

do_compile() {
    # what speexdsp's configure would generate
    printf '%s\n' '#include <stdint.h>' \
        'typedef int16_t spx_int16_t;' 'typedef uint16_t spx_uint16_t;' \
        'typedef int32_t spx_int32_t;' 'typedef uint32_t spx_uint32_t;' \
        > ${SPX}/include/speex/speexdsp_config_types.h
    ${CC} ${CFLAGS} ${LDFLAGS} -Wall -Wextra -O3 -I${S} \
        -I${SPX}/include -I${SPX}/libspeexdsp \
        -DHAVE_SPEEX -DFLOATING_POINT -DUSE_NEON -DEXPORT= \
        -o fpgamixer-rate-bench \
        ${S}/bench_rate.c ${S}/bridge_rate_poly.c ${S}/bridge_rate_src.c \
        ${SPX}/libspeexdsp/resample.c -lsamplerate -lm
}

do_install() {
    install -d ${D}${bindir}
    install -m 0755 fpgamixer-rate-bench ${D}${bindir}/
}

# The binary also lands in deploy/images/<machine>/, where it's picked up to be
# copied to the board (it isn't in any image).
inherit deploy
do_deploy() {
    install -m 0755 ${B}/fpgamixer-rate-bench ${DEPLOYDIR}/
}
addtask deploy after do_compile before do_build
