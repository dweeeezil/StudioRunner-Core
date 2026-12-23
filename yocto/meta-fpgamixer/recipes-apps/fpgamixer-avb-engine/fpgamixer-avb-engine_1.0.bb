SUMMARY = "FPGAmixer AVB engine: AAF streams between the network and the port pool"
DESCRIPTION = "Moves AVB audio in blocks, one wake-up per 2 ms for all streams, \
timed by the network clock directly (docs/avb_engine_proposal_2026-12-21.md, \
step E3). Replaces fpgamixer-avb-bridge and the ALSA AAF plugin in the audio \
path. The network set-up and the AVDECC entity are fpgamixer-avb's; they tell \
it what to do through /run/fpgamixer/avb-streams. Since D3 its link to the core \
is a block of the port pool (link_pool.c, libpcmpool from fpgamixer-bridge-core). \
Tests: files/run_tests.sh."
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

FILESEXTRAPATHS:prepend := "${THISDIR}/files:${THISDIR}/../fpgamixer-bridge-core:"
SRC_URI = " \
    file://aaf.c \
    file://aaf.h \
    file://avb_stream.c \
    file://avb_stream.h \
    file://pkt_io.c \
    file://pkt_io.h \
    file://avb_engine.c \
    file://avb_engine.h \
    file://table.c \
    file://table.h \
    file://link.h \
    file://link_pool.c \
    file://pcmpool.c \
    file://pcmpool.h \
    file://fpgamixer-avb-engine.c \
"
S = "${WORKDIR}"


do_compile() {
    ${CC} ${CFLAGS} ${LDFLAGS} -Wall -Wextra -O3 -I${S} -o fpgamixer-avb-engine \
        ${S}/fpgamixer-avb-engine.c ${S}/avb_engine.c ${S}/avb_stream.c ${S}/aaf.c \
        ${S}/pkt_io.c ${S}/table.c ${S}/link_pool.c ${S}/pcmpool.c -lpthread
}

do_install() {
    install -d ${D}${bindir}
    install -m 0755 fpgamixer-avb-engine ${D}${bindir}/
}
