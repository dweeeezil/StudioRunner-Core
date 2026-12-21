SUMMARY = "FPGAmixer AVB engine: benchmark and unit tests (step E2)"
DESCRIPTION = "The AVB engine's packet code (docs/avb_engine_proposal_2026-12-21.md) \
with the benchmark that measures it on the board, and its unit tests. NOT part \
of the image: built on its own and copied to the board. Needs nothing but libc."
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
    file://bench_avb.c \
    file://test_avb.c \
    file://avb-bench.sh \
"
S = "${WORKDIR}"

ENGINE = "${S}/aaf.c ${S}/avb_stream.c"

do_compile() {
    ${CC} ${CFLAGS} ${LDFLAGS} -Wall -Wextra -O3 -I${S} -o fpgamixer-avb-bench \
        ${S}/bench_avb.c ${S}/avb_engine.c ${S}/pkt_io.c ${ENGINE} -lpthread
    ${CC} ${CFLAGS} ${LDFLAGS} -Wall -Wextra -O3 -I${S} -o fpgamixer-avb-test \
        ${S}/test_avb.c ${ENGINE}
}

do_install() {
    install -d ${D}${bindir}
    install -m 0755 fpgamixer-avb-bench ${D}${bindir}/
}

# Also into deploy/images/<machine>/, to be copied to the board from there.
inherit deploy
do_deploy() {
    install -m 0755 ${B}/fpgamixer-avb-bench ${B}/fpgamixer-avb-test ${S}/avb-bench.sh ${DEPLOYDIR}/
}
addtask deploy after do_compile before do_build
