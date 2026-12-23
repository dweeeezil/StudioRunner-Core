# Put the FPGAmixer's own software into the EDF disk image, from the layer
# rather than from local.conf, so what the image contains is tracked in git.
#
#   fpgamixer-osc            the OSC server + parameter store, started at boot
#   fpgamixer-usb-gadget     the board as a UAC2 soundcard on the Type-C port
#   fpgamixer-usb-bridge     gadget <-> link audio, steering the Mac's clock
#   kernel-module-fpgamixer-pool  the port pool's driver, /dev/fpgamixer-pool
#                            (D3: replaces the link cards; needs a D3 bitstream,
#                            bound by the DT)
#   alsa-utils-*             ALSA userspace: the genesys-zu3eg image ships none
#                            (checked in its manifest, 2026-09-25). alsaloop is
#                            the first candidate for the USB bridge; aplay
#                            (+ arecord), amixer and speaker-test are the bench
#                            tools for the gadget and the PL link cards.
#   fpgamixer-bench-network  bench addressing (end0 = 10.0.0.2/24 + DHCP),
#                            only with FPGAMIXER_BENCH = 1 (conf/layer.conf)
#   fpgamixer-gptp           ptp4l + phc2sys on end0 at boot (Phase 9, P9.1);
#                            pulls in linuxptp
#   linuxptp-configs ethtool the gPTP spike's bench tools (example configs,
#                            ethtool -T); were in the VM's local.conf until P9.1
#   fpgamixer-mediaclock     the loop locking mclk to gPTP (Phase 9, P9.4b),
#                            enabled at boot since its bench pass
#   fpgamixer-avb            AVB network setup + the AAF ALSA devices (Phase 9,
#                            P9.6); pulls in the AAF plugin, libavtp and tc
#   tcpdump                  bench tool: capturing the AVB streams (P9.6)
#   fpgamixer-usbhost        the USB-host front door's Linux half (Phase 11):
#                            a USB audio device on the Type-A ports <-> a link
#                            card, resampled (libsamplerate); one instance per
#                            device, started by fpgamixer-devd
#   fpgamixer-devd           device discovery (D1): every sound device, its
#                            ports, its bridge; pulls in fpgamixer-usbhost
#   fpgamixer-journal        the journal kept across reboots on the SD card,
#                            capped at 64 MB (hardening H-F7)
IMAGE_INSTALL:append = " fpgamixer-osc fpgamixer-usb-gadget fpgamixer-usb-bridge \
    kernel-module-fpgamixer-pool fpgamixer-gptp linuxptp-configs ethtool \
    fpgamixer-mediaclock fpgamixer-avb tcpdump fpgamixer-usbhost fpgamixer-devd fpgamixer-journal \
    alsa-utils-alsaloop alsa-utils-aplay alsa-utils-amixer alsa-utils-speakertest \
    ${@'fpgamixer-bench-network' if d.getVar('FPGAMIXER_BENCH') == '1' else ''}"

# ----- Bench login (FPGAMIXER_BENCH = 1 only) -----
# EDF's distro config creates 'amd-edf' with an EMPTY password that expires at
# once (useradd -p '' + passwd-expire), so every freshly flashed card needed a
# serial-console login to set a password before SSH would work. On the bench
# image the user instead gets a fixed password (chosen by the project owner,
# 2026-09-25) and no forced change, so the board is reachable over SSH
# straight after a flash.
#
# This replaces EDF's EXTRA_USERS_PARAMS (set there with ?=), keeping its
# groups; its sudoers rule (EXTRA_USERS_SUDOERS) is untouched. A non-bench
# build (FPGAMIXER_BENCH = "0") keeps EDF's behaviour.
#
# The password's hash is NOT in the repo (the repo is public; it was here until
# 2026-12-14, and that password is retired). It lives only in the build VM's
# local.conf, which scripts/sync_buildhost.sh never touches:
#   FPGAMIXER_BENCH_PW_HASH = "\$6\$<salt>\$<hash>"
# a SHA-512 crypt hash with every '$' escaped, as extrausers.bbclass documents
# (PASSWD = "\$X\$ab\$cd"). One way to add it, on the VM (openssl prompts, so
# the password stays out of the shell history):
#   h=$(openssl passwd -6) && printf 'FPGAMIXER_BENCH_PW_HASH = "%s"\n' \
#       "${h//\$/\\\$}" >> ~/edf/2026.1/build/conf/local.conf
# Without it a bench build skips this image (bitbake names the reason) rather
# than shipping a card nobody can log into; other targets are unaffected.
FPGAMIXER_BENCH_PW_HASH ??= ""

python () {
    if d.getVar('FPGAMIXER_BENCH') == '1' and not d.getVar('FPGAMIXER_BENCH_PW_HASH'):
        raise bb.parse.SkipRecipe("FPGAMIXER_BENCH = 1 needs FPGAMIXER_BENCH_PW_HASH in "
                                  "the build's local.conf (the bench login's password hash, "
                                  "see edf-linux-disk-image.bbappend); it is not in the repo")
}

FPGAMIXER_BENCH_USERS = "\
    useradd -p '${FPGAMIXER_BENCH_PW_HASH}' amd-edf; \
    groupadd -r aie; \
    groupadd -r wayland; \
    usermod -a -G aie,audio,input,users,video,wayland amd-edf; \
"

EXTRA_USERS_PARAMS := "${@d.getVar('FPGAMIXER_BENCH_USERS') if d.getVar('FPGAMIXER_BENCH') == '1' else d.getVar('EXTRA_USERS_PARAMS')}"
