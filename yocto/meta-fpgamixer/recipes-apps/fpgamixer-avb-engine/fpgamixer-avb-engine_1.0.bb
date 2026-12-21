SUMMARY = "FPGAmixer AVB engine: AAF streams between the network and link #2"
DESCRIPTION = "Moves AVB audio in blocks, one wake-up per 2 ms for all streams, \
timed by the network clock directly (docs/avb_engine_proposal_2026-12-21.md, \
step E3). Replaces fpgamixer-avb-bridge and the ALSA AAF plugin in the audio \
path. The network set-up and the AVDECC entity are fpgamixer-avb's; they tell \
it what to do through /run/fpgamixer/avb-streams. Tests: files/run_tests.sh."
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COMMON_LICENSE_DIR}/MIT;md5=0835ade698e0bcf8506ecda2f7b4f302"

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
    file://link_alsa.c \
    file://fpgamixer-avb-engine.c \
"
S = "${WORKDIR}"

DEPENDS = "alsa-lib"

do_compile() {
    ${CC} ${CFLAGS} ${LDFLAGS} -Wall -Wextra -O3 -I${S} -o fpgamixer-avb-engine \
        ${S}/fpgamixer-avb-engine.c ${S}/avb_engine.c ${S}/avb_stream.c ${S}/aaf.c \
        ${S}/pkt_io.c ${S}/table.c ${S}/link_alsa.c -lasound -lpthread
}

do_install() {
    install -d ${D}${bindir}
    install -m 0755 fpgamixer-avb-engine ${D}${bindir}/
}
