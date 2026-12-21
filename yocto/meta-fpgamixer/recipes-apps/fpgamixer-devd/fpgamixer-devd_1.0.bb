SUMMARY = "FPGAmixer device discovery: the board's sound devices and their ports"
DESCRIPTION = "fpgamixer-devd (D1, docs/discovery_proposal_2026-12-15.md sec. 13 \
in the repo): finds every class-compliant USB audio device on the Type-A ports \
and the board's own (the computer, the network), names them from what the USB \
audio class standard reports, gives them ports from the pool, starts a USB host \
bridge per device, and reports them to the server in /run/fpgamixer/devices.json. \
Nothing in it knows a vendor or a model."
LICENSE = "CLOSED"

FILESEXTRAPATHS:prepend := "${FPGAMIXER_TOOLS}:${THISDIR}/files:"
SRC_URI = " \
    file://devd.py \
    file://devd_scan.py \
    file://devd_pool.py \
    file://fpgamixer-devd.service \
"
S = "${WORKDIR}"

inherit systemd
SYSTEMD_SERVICE:${PN} = "fpgamixer-devd.service"
SYSTEMD_AUTO_ENABLE:${PN} = "enable"

# socket: python3-io; json; ctypes + fcntl: the usbfs string request (devd_scan.UsbStrings).
# fpgamixer-usbhost: the bridge it starts (fpgamixer-usbhost-bridge@.service).
RDEPENDS:${PN} = "python3-core python3-io python3-json python3-ctypes python3-fcntl fpgamixer-usbhost"

APPDIR = "${libdir}/fpgamixer"
FPGAMIXER_SYNCED_FROM = "${FPGAMIXER_TOOLS}/../.synced-from"
do_install[file-checksums] += "${FPGAMIXER_SYNCED_FROM}:True"

do_install() {
    install -d ${D}${APPDIR}
    install -m 0644 ${S}/devd.py ${S}/devd_scan.py ${S}/devd_pool.py ${D}${APPDIR}/
    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${S}/fpgamixer-devd.service ${D}${systemd_system_unitdir}/
}

FILES:${PN} += "${APPDIR}"
