// -----------------------------------------------------------------------------
// fpgamixer_top.sv
//
// Platform layer (docs/architecture_modules.md): wires the blocks together and
// holds nothing else. Formerly phase3_top.
//
//   sysclk -> audio_clocking -> mclk, rst_n, frame  (shared by everything)
//
//   PS (Audio Formatter #3) <-> pcm_link u_link3 <-> port 0..3 ----.  (Phase 11: the
//                                     USB-host interface, e.g. the MOTU M2)
//   PS (Audio Formatter #1) <-> pcm_link u_link  <-> port 4..11 ---+-> mixer_core
//   PS (Audio Formatter #2) <-> pcm_link u_link2 <-> port 12..19 --'   u_core
//   (ports 0..3 were the Pmod I2S2 modules on JB/JC until Phase 11, decision P1)
//                    (Phase 12: 20 in -> levels -> input matrix -> 20 buses
//                     -> levels -> bus matrix -> levels -> 20 out;
//                     Phase 15: between the input and output patch, which
//                     say which I/O port each channel uses)
//   control plane (INCLUDE_PS): PS -> M_AXI_CTRL -> matrix_regs_axil u_regs
//                                   -> input matrix read port -> u_core
//                  Phase 12: M_AXI_BUSMX -> matrix_regs_axil u_busmx_regs,
//                  M_AXI_INLVL / BUSLVL / OUTLVL -> gain_regs_axil
//                  u_inlvl_regs / u_buslvl_regs / u_outlvl_regs
//                  Phase 13: the core's tap ports -> peak_regs_axil
//                  u_inmtr_regs / u_busmtr_regs / u_outmtr_regs <-
//                  M_AXI_INMTR / BUSMTR / OUTMTR (the meters)
//                  Phase 15: M_AXI_INPATCH / OUTPATCH -> patch_regs_axil
//                  u_inpatch_regs / u_outpatch_regs (the I/O patch)
//                  LF8: M_AXI_INSERT -> insert_router_regs_axil
//                  u_insert_regs (the routing tables), M_AXI_GPOOL ->
//                  lib_template_regs_axil u_gpool_regs (the gain pool);
//                  M_AXI_EQPOOL (8 KB) -> lib_svf_eq_regs_axil u_eqpool_regs (the EQ)
//                  M_AXI_TIMECODE -> timecode_regs_axil u_timecode_regs (LTC from
//                  one I/O port: a listener on io_in, nothing goes back)
//                  (without the PS: coef_flat_readers over the reset banks;
//                  no inserts)
//   inserts (LF8): the core's insert ports -> insert_router u_router ->
//                  pools (pool 0: lib_template u_pool_gain, 32 slots;
//                  pool 1: lib_svf_eq u_pool_eq, 32 slots x 8 bands)
//                  (INCLUDE_LINK): PS -> M_AXI_LINKSTAT -> pcm_link_stat_regs
//                  (INCLUDE_LINK2): PS -> M_AXI_LINK2STAT -> pcm_link_stat_regs
//                  (INCLUDE_LINK3): PS -> M_AXI_LINK3STAT -> pcm_link_stat_regs
//   platform (INCLUDE_MCLK, phase9): PS tsu_timer_cnt[45] (1PPS) ->
//                  media_clock_meter -> media_clock_stat_regs <- M_AXI_MCLKSTAT
//
// Everything this file decides:
//   - the I/O port map: which front-door channel is which I/O port (Phase 15;
//     until then it was the channel map: port k WAS core channel k);
//   - N (channels), N_BUS (= N, decision L2) and the reset state:
//     IN_MX_GAINS, BUS_MX_GAINS (identity), LEVEL_GAINS (unity), the patch
//     (all None with the PS, decision CS5; identity without);
//   - where the coefficients come from: the PS (INCLUDE_PS builds), or the
//     reset banks tied on directly (non-PS projects and the Icarus/XSim
//     integration TBs);
//   - whether the PS<->PL links exist (INCLUDE_LINK, phase8 builds; link #2,
//     INCLUDE_LINK2, phase9 builds: the AVB front door's PL half; link #3,
//     INCLUDE_LINK3, phase9 builds since Phase 11: the USB-host front door's).
//     Without a link its ports read as silence, so the core has 20 ports and
//     20 x 20 x 20 channels in every build.
//
// Phase 11 (decision P1): the Pmod I2S2 front doors are gone, with their pins,
// their codec timing constraints and the frame strobe they provided (now
// audio_clocking's). Their core channels 0..3 are link #3's first four
// (the board's analog I/O is now a USB interface; user decision 2026-10-07).
//
// Constraint paths: the board XDC (constraints/fpgamixer_genesys_zu.xdc) names
// u_clk/u_mmcm. Renaming it, or adding hierarchy ABOVE this module, means
// updating that file in the same change -- a missed path is only a critical
// warning at XDC parse time, and the build then fails in IO clock placement
// (seen 2026-09-22).
// -----------------------------------------------------------------------------
module fpgamixer_top #(
    // LF2/LF3: the coefficient smoothers' time constant, 2^SMOOTH_K frames.
    // 8 in every build (the user, 2026-10-26: 5.3 ms); a parameter only so
    // that a TB of the whole top can settle in a few frames.
    parameter int SMOOTH_K = 8
) (
    input  logic sysclk        // 25 MHz PL ref, pin E12 (LVCMOS18)
);

    localparam int N_LINK3 = 8;             // PS<->PL link #3 (USB host), each way
    localparam int N_HOST  = 4;             // ... of which core channels 0..3 (the Pmods' slots)
    localparam int N_LINK  = 8;             // PS<->PL link #1 (USB), each way
    localparam int N_LINK2 = 8;             // PS<->PL link #2 (AVB), each way
    localparam int P  = N_HOST + N_LINK + N_LINK2;  // I/O ports in = out (20)
    localparam int N  = 20;    // core channels in = out: the maximum the runtime
                               // counts reach (Phase 15, CS6); no longer = P
    localparam int PW = $clog2(P + 1);      // a patch entry: 0 = None, port + 1
    localparam int SW = 24;
    localparam int GW = 18;    // gain width,  Q2.16
    localparam int GF = 16;    // gain fraction bits

    // ----- Clock domain -----
    logic mclk, rst_n, frame, mmcm_locked;
    // MMCM fine phase shift: driven by media_clock_steer in INCLUDE_MCLK
    // builds (PSCLK = pl_clk0, decision S1), tied off otherwise.
    logic ps_clk, ps_en, ps_incdec, ps_done;

    audio_clocking u_clk (
        .sysclk (sysclk),
        .mclk (mclk), .rst_n (rst_n), .frame (frame),
        .mmcm_locked (mmcm_locked),
        .psclk (ps_clk), .psen (ps_en), .psincdec (ps_incdec), .psdone (ps_done)
    );

`ifndef INCLUDE_MCLK
    assign ps_clk    = 1'b0;
    assign ps_en     = 1'b0;
    assign ps_incdec = 1'b0;
`endif

    // ----- PS<->PL link front doors (PCM side) -----
    logic [N_LINK*SW-1:0]  link_rx,  link_tx;   // rx = into the core, from the PS
    logic [N_LINK2*SW-1:0] link2_rx, link2_tx;
    logic [N_LINK3*SW-1:0] link3_rx, link3_tx;

    // ----- I/O port map (port 0 at the LSB) -----
    // Since Phase 15 the core's packed sides are the I/O PORTS, and its input /
    // output patch says which port each channel uses (OSC "source" /
    // "destination" = port + 1, 0 = None). Ports, the same numbers each way:
    //   port 0..3   = link #3 channels 0..3 (Phase 11: the USB-host front door,
    //                 card FPGAmixerLink3; the MOTU M2 uses 0..1): "Analog 1-4".
    //                 Link #3's channels 4..7 are not ports: dropped in, zero out.
    //                 (Until Phase 11: the Pmods, JB_L, JB_R, JC_L, JC_R.)
    //   port 4..11  = link #1 channels 0..7: in = what the PS plays (USB: the
    //                 Mac's outputs 1-8), out = what the PS records: "USB 1-8"
    //   port 12..19 = link #2 channels 0..7 (Phase 9, P9.5: the AVB front door's
    //                 ALSA card FPGAmixerLink2): "AVB 1-8"
    // New ports are appended, never interleaved, so stored patch entries keep
    // their meaning. The server's copy of this table, with the labels, is
    // tools/mixer_hw.py IO_PORTS.
    logic [P*SW-1:0] io_in, io_out;
    logic [N_HOST*SW-1:0] host_tx;
    assign io_in = { link2_rx, link_rx, link3_rx[N_HOST*SW-1:0] };
    assign { link2_tx, link_tx, host_tx } = io_out;
    assign link3_tx = { {(N_LINK3 - N_HOST)*SW{1'b0}}, host_tx };

    // ----- Buses (Phase 12, decision L2): one per output -----
    // With the bus matrix at identity, bus k feeds output k, so input -> bus k
    // sounds exactly like the old input -> output k (L3: saved inputMatrix
    // crosspoints keep their meaning).
    localparam int N_BUS = N;

    // ----- Reset state (Q2.16; a matrix's gain k = dst*N_src + src) -----
    localparam logic signed [GW-1:0] G_UNITY = 18'sh10000;

    // IDENTITY: input k -> bus k -> output k at unity, every level at unity
    // (L7): for each link, the PS's playback returned to its capture. EXCEPT
    // the USB-host channels 0..N_HOST-1 (Phase 11, decision H5): their input
    // matrix starts all off, because an interface's inputs are live mics and
    // its outputs real headphones/speakers. (The bus matrix stays identity:
    // bus k -> output k carries nothing until an input is routed to bus k.)
    // Runtime control (INCLUDE_PS) starts from these banks, and the OSC server
    // seeds missing parameters with the same rule (--identity-from).
    function automatic logic [N_BUS*N*GW-1:0] identity_in_mx();     // rows = buses
        logic [N_BUS*N*GW-1:0] g = '0;
        for (int b = N_HOST; b < N_BUS && b < N; b++) g[(b*N + b)*GW +: GW] = G_UNITY;
        return g;
    endfunction
    function automatic logic [N*N_BUS*GW-1:0] identity_bus_mx();    // rows = outputs
        logic [N*N_BUS*GW-1:0] g = '0;
        for (int o = 0; o < N && o < N_BUS; o++) g[(o*N_BUS + o)*GW +: GW] = G_UNITY;
        return g;
    endfunction
    function automatic logic [N*GW-1:0] unity_levels();             // N in = N_BUS = N out
        logic [N*GW-1:0] g;
        for (int c = 0; c < N; c++) g[c*GW +: GW] = G_UNITY;
        return g;
    endfunction
    localparam logic [N_BUS*N*GW-1:0] IN_MX_GAINS  = identity_in_mx();
    localparam logic [N*N_BUS*GW-1:0] BUS_MX_GAINS = identity_bus_mx();
    localparam logic [N*GW-1:0]       LEVEL_GAINS  = unity_levels();

    // The patch (Phase 15). PS builds start with NOTHING patched (decision
    // CS5, "a blank slate should be a blank slate"): every source and
    // destination None, so nothing is heard until the server patches. Builds
    // without the PS can never be patched, so they read the identity patch
    // (channel k <-> port k), which with the banks above is today's routing.
    function automatic logic [N*PW-1:0] identity_patch();
        logic [N*PW-1:0] t = '0;
        for (int c = 0; c < N && c < P; c++) t[c*PW +: PW] = PW'(c + 1);
        return t;
    endfunction
    localparam logic [N*PW-1:0] PATCH_NONE     = '0;
    localparam logic [N*PW-1:0] PATCH_IDENTITY = identity_patch();

    // ----- Control plane: where the coefficients come from -----
    // The core reads each block's coefficients through a read port
    // (docs/architecture_modules.md 3): from the PS's register windows
    // (coef_bank_ram inside matrix_regs_axil / gain_regs_axil), or from the
    // reset banks above through coef_flat_readers. Matrix stores are sized by
    // the same lane counts as the core (mixer_core_pkg's chooser).
    localparam int L1     = mixer_core_pkg::chain_l1(N, N_BUS, N);
    localparam int L2     = mixer_core_pkg::chain_l2(N, N_BUS, N);
    localparam int IMX_AW = $clog2(pcm_matrix_pkg::matrix_passes(N_BUS, L1) * N);
    localparam int BMX_AW = $clog2(pcm_matrix_pkg::matrix_passes(N, L2) * N_BUS);
    localparam int CW     = $clog2(N);
    logic [CW-1:0]     in_lvl_addr, bus_lvl_addr, out_lvl_addr;
    logic [GW-1:0]     in_lvl_data, bus_lvl_data, out_lvl_data;
    logic [IMX_AW-1:0] in_mx_addr;
    logic [L1*GW-1:0]  in_mx_data;
    logic [BMX_AW-1:0] bus_mx_addr;
    logic [L2*GW-1:0]  bus_mx_data;
    logic [CW-1:0]     in_patch_addr, out_patch_addr;   // Phase 15
    logic [PW-1:0]     in_patch_data, out_patch_data;
    // LF1 (2026-10-26): each bank swaps on its block's own frame boundary,
    // given by the core (mixer_core: the block's input's last beat), not on
    // the global strobe, so a chain that spans frames still gives every
    // frame one whole bank per block.
    logic in_patch_swap, in_lvl_swap, in_mx_swap, bus_lvl_swap, bus_mx_swap,
          out_lvl_swap, out_patch_swap;
    // LF2/LF3 (2026-10-26): click-free levels and matrices. A coef_smooth on
    // each of the five gain/matrix ports, between its bank (the *_bk_* side)
    // and the core; the core's read strobes (*_rd) tell it the real reads.
    // tau = 2^SMOOTH_K frames (the module parameter; the user, Q1: K = 8,
    // 5.3 ms, exact within ~70 ms). The patches aren't smoothed: a routing
    // change switches at once.
    logic [CW-1:0]     in_lvl_bk_addr, bus_lvl_bk_addr, out_lvl_bk_addr;
    logic [GW-1:0]     in_lvl_bk_data, bus_lvl_bk_data, out_lvl_bk_data;
    logic [IMX_AW-1:0] in_mx_bk_addr;
    logic [L1*GW-1:0]  in_mx_bk_data;
    logic [BMX_AW-1:0] bus_mx_bk_addr;
    logic [L2*GW-1:0]  bus_mx_bk_data;
    logic in_lvl_rd, in_mx_rd, bus_lvl_rd, bus_mx_rd, out_lvl_rd;

    // the core's tap ports (Phase 13): the level stages' output streams,
    // metered in PS builds (unused without the PS)
    logic                 tap_in_valid, tap_bus_valid, tap_out_valid;
    logic [CW-1:0]        tap_in_ch, tap_out_ch;
    logic [$clog2(N_BUS)-1:0] tap_bus_ch;
    logic [SW-1:0]        tap_in_data, tap_bus_data, tap_out_data;
    // LF1: a meter's window closes on its tap's own frame boundary (the
    // stream's last beat), which stays between two of its frames when the
    // chain spans frames; the global strobe might not.
    wire tap_in_last  = tap_in_valid  && (tap_in_ch  == CW'(N - 1));
    wire tap_bus_last = tap_bus_valid && (tap_bus_ch == $clog2(N_BUS)'(N_BUS - 1));
    wire tap_out_last = tap_out_valid && (tap_out_ch == CW'(N - 1));

    // ----- inserts (LF8, docs/insert_architecture_proposal_2026-10-31.md) -----
    // The core's three insert ports close on the insert router, which feeds
    // the processor pools: pool 0 a gain pool (the library's template block
    // at 32 slots), pool 1 the parametric EQ (lib_svf_eq: 32 slots x 8
    // bands; docs/eq_proposal_2026-11-17.md), pool 2 dynamics (lib_dynamics:
    // compressor / expander / gate per slot, keyed through the router's KEY
    // table; docs/dynamics_proposal_2026-11-22.md). K = 8 inserts per channel
    // at most (the user, Q1): every channel at every insert point is 9 frames
    // late, inserted or not. The pool order is mixer_hw.POOLS'.
    localparam int INS_K  = 8;
    localparam int SLOTS  = 32;                   // per pool (the user: "32 channels worth")
    localparam int NPOOL  = 3;
    localparam logic [15:0] KEYED_POOLS = 16'b100;   // the dynamics has a key
    localparam int NKEY   = insert_router_pkg::nkeyed(KEYED_POOLS, NPOOL);
    localparam int NTR    = 3 + NPOOL + NKEY;     // the router's table readers
    localparam int SLW    = $clog2(SLOTS);
    localparam int N_TAB  = 3 * N + NPOOL * SLOTS + NKEY * SLOTS;
    localparam int TAW    = $clog2(N_TAB);
    localparam int POOL_GAIN = 0;                 // pool index of the gain pool
    localparam int POOL_EQ   = 1;                 // ... of the EQ
    localparam int POOL_DYN  = 2;                 // ... and of the dynamics
    localparam int DY_NL     = lib_dynamics_pkg::NL;
    localparam int DY_CW     = lib_dynamics_pkg::CW;
    localparam int DY_CAW    = SLW + 1;           // two entries per slot
    localparam int EQ_B      = 8;                 // bands (the user, 2026-11-09)
    localparam int EQ_CW     = lib_svf_eq_pkg::CW;
    localparam int EQ_NC     = lib_svf_eq_pkg::NC;
    localparam int EQ_CAW    = $clog2(SLOTS * EQ_B);
    localparam int EQ_NCOEF  = SLOTS * EQ_B * EQ_NC;
    // the routers' rule takes the slowest pool's latency (the EQ's)
    localparam int POOL_LAT  = (lib_svf_eq_pkg::lat_last(SLOTS, EQ_B) > lib_template_pkg::LAT)
                               ? lib_svf_eq_pkg::lat_last(SLOTS, EQ_B) : lib_template_pkg::LAT;
    logic                 ins_in_sv,  ins_in_rv,  ins_bus_sv, ins_bus_rv, ins_out_sv, ins_out_rv;
    logic [CW-1:0]        ins_in_sc,  ins_in_rc,  ins_out_sc, ins_out_rc;
    logic [$clog2(N_BUS)-1:0] ins_bus_sc, ins_bus_rc;
    logic [SW-1:0]        ins_in_sd,  ins_in_rd,  ins_bus_sd, ins_bus_rd, ins_out_sd, ins_out_rd;
    logic [NPOOL-1:0]       pool_in_v, pool_out_v;
    logic [NPOOL*SLW-1:0]   pool_in_c, pool_out_c;
    logic [NPOOL*SW-1:0]    pool_in_d, pool_out_d, pool_key_d;
    logic                   tab_swap;
    logic [NTR*TAW-1:0]                tab_addr;
    logic [NTR*insert_router_pkg::EW-1:0] tab_data;
    // the dynamics' coefficient port: bank (dy_bk_*) -> coef_smooth (its
    // NOSMOOTH lanes) -> block; its meters (the reduction per slot)
    logic [DY_CAW-1:0]       dy_addr, dy_bk_addr;
    logic [DY_NL*DY_CW-1:0]  dy_data, dy_bk_data;
    logic                    dy_rd, dy_swap, dy_err;
    logic                    dy_mtr_v;
    logic [SLW-1:0]          dy_mtr_c;
    logic [SW-1:0]           dy_mtr_d;
    // the gain pool's coefficient port: bank (gp_bk_*) -> coef_smooth -> block
    logic [SLW-1:0] gp_addr, gp_bk_addr;
    logic [GW-1:0]  gp_data, gp_bk_data;
    logic           gp_rd, gp_swap;
    function automatic logic [SLOTS*GW-1:0] unity_slots();
        logic [SLOTS*GW-1:0] g;
        for (int s = 0; s < SLOTS; s++) g[s*GW +: GW] = G_UNITY;
        return g;
    endfunction
    localparam logic [SLOTS*GW-1:0] POOL_GAINS = unity_slots();   // every slot identity
    // the EQ's two coefficient ports (one per lane): bank (eq_bk_*) -> a
    // coef_smooth each -> block
    logic [2*EQ_CAW-1:0]       eq_addr;
    logic [2*EQ_NC*EQ_CW-1:0]  eq_data, eq_bk_data;
    logic [1:0]                eq_rd;
    logic                      eq_swap, eq_err;
    function automatic logic [EQ_NCOEF*EQ_CW-1:0] eq_flat_bank();   // every section flat
        logic [EQ_NCOEF*EQ_CW-1:0] c = '0;
        for (int sec = 0; sec < SLOTS * EQ_B; sec++) begin
            c[(sec*EQ_NC + 0)*EQ_CW +: EQ_CW] = lib_svf_eq_pkg::A1_FLAT;
            c[(sec*EQ_NC + 1)*EQ_CW +: EQ_CW] = lib_svf_eq_pkg::A2_FLAT;
            c[(sec*EQ_NC + 2)*EQ_CW +: EQ_CW] = lib_svf_eq_pkg::A3_FLAT;
            c[(sec*EQ_NC + 3)*EQ_CW +: EQ_CW] = lib_svf_eq_pkg::M0_ONE;
        end
        return c;
    endfunction

`ifdef INCLUDE_PS
    // ps_sys_wrapper (the BD) exports M_AXI_CTRL (AXI4-Lite, through a
    // SmartConnect off M_AXI_HPM0_LPD), its clock (pl_clk0) and a synchronized
    // reset. Only the low 12 bits of the address reach the register block;
    // the BD maps a 4 KB window at 0x8000_0000.
    //
    // Guarded by a define, not a parameter, so the text is removed by the
    // preprocessor: non-PS projects and the command-line sims never reference
    // a module that only exists once scripts/create_project.tcl builds the BD.
    logic        ctrl_aclk, ctrl_aresetn;
    logic [31:0] ctrl_awaddr, ctrl_araddr;
    logic [2:0]  ctrl_awprot, ctrl_arprot;
    logic        ctrl_awvalid, ctrl_awready, ctrl_wvalid, ctrl_wready;
    logic [31:0] ctrl_wdata, ctrl_rdata;
    logic [3:0]  ctrl_wstrb;
    logic [1:0]  ctrl_bresp, ctrl_rresp;
    logic        ctrl_bvalid, ctrl_bready, ctrl_arvalid, ctrl_arready;
    logic        ctrl_rvalid, ctrl_rready;

    // Phase 12 (decision L6): the bus matrix and the three level stages, one
    // AXI4-Lite window each, on the same clock and reset as M_AXI_CTRL:
    //   M_AXI_BUSMX  0x8000_5000  bmx_*   M_AXI_INLVL  0x8000_6000  ilv_*
    //   M_AXI_BUSLVL 0x8000_7000  blv_*   M_AXI_OUTLVL 0x8000_8000  olv_*
    logic [31:0] bmx_awaddr, bmx_araddr, bmx_wdata, bmx_rdata;
    logic [2:0]  bmx_awprot, bmx_arprot;
    logic [3:0]  bmx_wstrb;
    logic [1:0]  bmx_bresp, bmx_rresp;
    logic        bmx_awvalid, bmx_awready, bmx_wvalid, bmx_wready;
    logic        bmx_bvalid, bmx_bready, bmx_arvalid, bmx_arready;
    logic        bmx_rvalid, bmx_rready;
    logic [31:0] ilv_awaddr, ilv_araddr, ilv_wdata, ilv_rdata;
    logic [2:0]  ilv_awprot, ilv_arprot;
    logic [3:0]  ilv_wstrb;
    logic [1:0]  ilv_bresp, ilv_rresp;
    logic        ilv_awvalid, ilv_awready, ilv_wvalid, ilv_wready;
    logic        ilv_bvalid, ilv_bready, ilv_arvalid, ilv_arready;
    logic        ilv_rvalid, ilv_rready;
    logic [31:0] blv_awaddr, blv_araddr, blv_wdata, blv_rdata;
    logic [2:0]  blv_awprot, blv_arprot;
    logic [3:0]  blv_wstrb;
    logic [1:0]  blv_bresp, blv_rresp;
    logic        blv_awvalid, blv_awready, blv_wvalid, blv_wready;
    logic        blv_bvalid, blv_bready, blv_arvalid, blv_arready;
    logic        blv_rvalid, blv_rready;
    logic [31:0] olv_awaddr, olv_araddr, olv_wdata, olv_rdata;
    logic [2:0]  olv_awprot, olv_arprot;
    logic [3:0]  olv_wstrb;
    logic [1:0]  olv_bresp, olv_rresp;
    logic        olv_awvalid, olv_awready, olv_wvalid, olv_wready;
    logic        olv_bvalid, olv_bready, olv_arvalid, olv_arready;
    logic        olv_rvalid, olv_rready;

    // Phase 13 (decision M4): the three peak-meter windows, the same way:
    //   M_AXI_INMTR 0x8000_9000 imt_*   M_AXI_BUSMTR 0x8000_A000 bmt_*
    //   M_AXI_OUTMTR 0x8000_B000 omt_*
    logic [31:0] imt_awaddr, imt_araddr, imt_wdata, imt_rdata;
    logic [2:0]  imt_awprot, imt_arprot;
    logic [3:0]  imt_wstrb;
    logic [1:0]  imt_bresp, imt_rresp;
    logic        imt_awvalid, imt_awready, imt_wvalid, imt_wready;
    logic        imt_bvalid, imt_bready, imt_arvalid, imt_arready;
    logic        imt_rvalid, imt_rready;
    logic [31:0] bmt_awaddr, bmt_araddr, bmt_wdata, bmt_rdata;
    logic [2:0]  bmt_awprot, bmt_arprot;
    logic [3:0]  bmt_wstrb;
    logic [1:0]  bmt_bresp, bmt_rresp;
    logic        bmt_awvalid, bmt_awready, bmt_wvalid, bmt_wready;
    logic        bmt_bvalid, bmt_bready, bmt_arvalid, bmt_arready;
    logic        bmt_rvalid, bmt_rready;
    logic [31:0] omt_awaddr, omt_araddr, omt_wdata, omt_rdata;
    logic [2:0]  omt_awprot, omt_arprot;
    logic [3:0]  omt_wstrb;
    logic [1:0]  omt_bresp, omt_rresp;
    logic        omt_awvalid, omt_awready, omt_wvalid, omt_wready;
    logic        omt_bvalid, omt_bready, omt_arvalid, omt_arready;
    logic        omt_rvalid, omt_rready;

    // Phase 15 (decision CS10): the two patch windows, the same way, behind
    // the BD's second SmartConnect (the clock and reset are the same):
    //   M_AXI_INPATCH 0x8000_D000 ipt_*   M_AXI_OUTPATCH 0x8000_E000 opt_*
    logic [31:0] ipt_awaddr, ipt_araddr, ipt_wdata, ipt_rdata;
    logic [2:0]  ipt_awprot, ipt_arprot;
    logic [3:0]  ipt_wstrb;
    logic [1:0]  ipt_bresp, ipt_rresp;
    logic        ipt_awvalid, ipt_awready, ipt_wvalid, ipt_wready;
    logic        ipt_bvalid, ipt_bready, ipt_arvalid, ipt_arready;
    logic        ipt_rvalid, ipt_rready;
    logic [31:0] opt_awaddr, opt_araddr, opt_wdata, opt_rdata;
    logic [2:0]  opt_awprot, opt_arprot;
    logic [3:0]  opt_wstrb;
    logic [1:0]  opt_bresp, opt_rresp;
    logic        opt_awvalid, opt_awready, opt_wvalid, opt_wready;
    logic        opt_bvalid, opt_bready, opt_arvalid, opt_arready;
    logic        opt_rvalid, opt_rready;

    // LF8 (2026-10-31): the insert router's tables and the gain pool, the
    // same way, behind the second SmartConnect:
    //   M_AXI_INSERT 0x8000_F000 irt_*   M_AXI_GPOOL 0x8001_0000 gpl_*
    logic [31:0] irt_awaddr, irt_araddr, irt_wdata, irt_rdata;
    logic [2:0]  irt_awprot, irt_arprot;
    logic [3:0]  irt_wstrb;
    logic [1:0]  irt_bresp, irt_rresp;
    logic        irt_awvalid, irt_awready, irt_wvalid, irt_wready;
    logic        irt_bvalid, irt_bready, irt_arvalid, irt_arready;
    logic        irt_rvalid, irt_rready;
    logic [31:0] gpl_awaddr, gpl_araddr, gpl_wdata, gpl_rdata;
    logic [2:0]  gpl_awprot, gpl_arprot;
    logic [3:0]  gpl_wstrb;
    logic [1:0]  gpl_bresp, gpl_rresp;
    logic        gpl_awvalid, gpl_awready, gpl_wvalid, gpl_wready;
    logic        gpl_bvalid, gpl_bready, gpl_arvalid, gpl_arready;
    logic        gpl_rvalid, gpl_rready;
    // the EQ (2026-11-17): M_AXI_EQPOOL 0x8001_2000, 8 KB (1,536 coefficients) eqp_*
    logic [31:0] eqp_awaddr, eqp_araddr, eqp_wdata, eqp_rdata;
    logic [2:0]  eqp_awprot, eqp_arprot;
    logic [3:0]  eqp_wstrb;
    logic [1:0]  eqp_bresp, eqp_rresp;
    logic        eqp_awvalid, eqp_awready, eqp_wvalid, eqp_wready;
    logic        eqp_bvalid, eqp_bready, eqp_arvalid, eqp_arready;
    logic        eqp_rvalid, eqp_rready;
    // the timecode display (2026-11-18): M_AXI_TIMECODE 0x8001_1000, 4 KB, tcd_*
    logic [31:0] tcd_awaddr, tcd_araddr, tcd_wdata, tcd_rdata;
    logic [2:0]  tcd_awprot, tcd_arprot;
    logic [3:0]  tcd_wstrb;
    logic [1:0]  tcd_bresp, tcd_rresp;
    logic        tcd_awvalid, tcd_awready, tcd_wvalid, tcd_wready;
    logic        tcd_bvalid, tcd_bready, tcd_arvalid, tcd_arready;
    logic        tcd_rvalid, tcd_rready;
    // the dynamics (2026-11-22): M_AXI_DYNPOOL 0x8001_4000, 4 KB, dyp_*; its
    // gain-reduction meters M_AXI_DYNMTR 0x8001_5000, 4 KB, dym_*
    logic [31:0] dyp_awaddr, dyp_araddr, dyp_wdata, dyp_rdata;
    logic [2:0]  dyp_awprot, dyp_arprot;
    logic [3:0]  dyp_wstrb;
    logic [1:0]  dyp_bresp, dyp_rresp;
    logic        dyp_awvalid, dyp_awready, dyp_wvalid, dyp_wready;
    logic        dyp_bvalid, dyp_bready, dyp_arvalid, dyp_arready;
    logic        dyp_rvalid, dyp_rready;
    logic [31:0] dym_awaddr, dym_araddr, dym_wdata, dym_rdata;
    logic [2:0]  dym_awprot, dym_arprot;
    logic [3:0]  dym_wstrb;
    logic [1:0]  dym_bresp, dym_rresp;
    logic        dym_awvalid, dym_awready, dym_wvalid, dym_wready;
    logic        dym_bvalid, dym_bready, dym_arvalid, dym_arready;
    logic        dym_rvalid, dym_rready;

`ifdef INCLUDE_LINK
    // Link: formatter streams (pl_clk0) and the status window's AXI4-Lite port
    logic [31:0] mm2s_tdata, s2mm_tdata;
    logic [7:0]  mm2s_tid,   s2mm_tid;
    logic        mm2s_tvalid, mm2s_tready, s2mm_tvalid, s2mm_tready;

    logic [31:0] stat_awaddr, stat_araddr, stat_wdata, stat_rdata;
    logic [2:0]  stat_awprot, stat_arprot;
    logic [3:0]  stat_wstrb;
    logic [1:0]  stat_bresp, stat_rresp;
    logic        stat_awvalid, stat_awready, stat_wvalid, stat_wready;
    logic        stat_bvalid, stat_bready, stat_arvalid, stat_arready;
    logic        stat_rvalid, stat_rready;
`endif

`ifdef INCLUDE_LINK2
    // Link #2 (Phase 9, P9.5): the same set of ports as link #1
    logic [31:0] mm2s2_tdata, s2mm2_tdata;
    logic [7:0]  mm2s2_tid,   s2mm2_tid;
    logic        mm2s2_tvalid, mm2s2_tready, s2mm2_tvalid, s2mm2_tready;

    logic [31:0] stat2_awaddr, stat2_araddr, stat2_wdata, stat2_rdata;
    logic [2:0]  stat2_awprot, stat2_arprot;
    logic [3:0]  stat2_wstrb;
    logic [1:0]  stat2_bresp, stat2_rresp;
    logic        stat2_awvalid, stat2_awready, stat2_wvalid, stat2_wready;
    logic        stat2_bvalid, stat2_bready, stat2_arvalid, stat2_arready;
    logic        stat2_rvalid, stat2_rready;
`endif

`ifdef INCLUDE_LINK3
    // Link #3 (Phase 11): the same set of ports again
    logic [31:0] mm2s3_tdata, s2mm3_tdata;
    logic [7:0]  mm2s3_tid,   s2mm3_tid;
    logic        mm2s3_tvalid, mm2s3_tready, s2mm3_tvalid, s2mm3_tready;

    logic [31:0] stat3_awaddr, stat3_araddr, stat3_wdata, stat3_rdata;
    logic [2:0]  stat3_awprot, stat3_arprot;
    logic [3:0]  stat3_wstrb;
    logic [1:0]  stat3_bresp, stat3_rresp;
    logic        stat3_awvalid, stat3_awready, stat3_wvalid, stat3_wready;
    logic        stat3_bvalid, stat3_bready, stat3_arvalid, stat3_arready;
    logic        stat3_rvalid, stat3_rready;
`endif

`ifdef INCLUDE_MCLK
    // Media-clock meter (Phase 9, P9.3): the GEM TSU counter from the PS and
    // the meter's status window (0x8000_2000)
    logic [93:0] tsu_timer_cnt;
    // ... and the steering window (0x8000_3000, P9.4b)
    logic [31:0] ms_awaddr, ms_araddr, ms_wdata, ms_rdata;
    logic [2:0]  ms_awprot, ms_arprot;
    logic [3:0]  ms_wstrb;
    logic [1:0]  ms_bresp, ms_rresp;
    logic        ms_awvalid, ms_awready, ms_wvalid, ms_wready;
    logic        ms_bvalid, ms_bready, ms_arvalid, ms_arready;
    logic        ms_rvalid, ms_rready;
    logic [31:0] mc_awaddr, mc_araddr, mc_wdata, mc_rdata;
    logic [2:0]  mc_awprot, mc_arprot;
    logic [3:0]  mc_wstrb;
    logic [1:0]  mc_bresp, mc_rresp;
    logic        mc_awvalid, mc_awready, mc_wvalid, mc_wready;
    logic        mc_bvalid, mc_bready, mc_arvalid, mc_arready;
    logic        mc_rvalid, mc_rready;
`endif

    ps_sys_wrapper u_ps (
`ifdef INCLUDE_MCLK
        .tsu_timer_cnt              (tsu_timer_cnt),
        .M_AXI_MCLKCTRL_awaddr      (ms_awaddr),
        .M_AXI_MCLKCTRL_awprot      (ms_awprot),
        .M_AXI_MCLKCTRL_awvalid     (ms_awvalid),
        .M_AXI_MCLKCTRL_awready     (ms_awready),
        .M_AXI_MCLKCTRL_wdata       (ms_wdata),
        .M_AXI_MCLKCTRL_wstrb       (ms_wstrb),
        .M_AXI_MCLKCTRL_wvalid      (ms_wvalid),
        .M_AXI_MCLKCTRL_wready      (ms_wready),
        .M_AXI_MCLKCTRL_bresp       (ms_bresp),
        .M_AXI_MCLKCTRL_bvalid      (ms_bvalid),
        .M_AXI_MCLKCTRL_bready      (ms_bready),
        .M_AXI_MCLKCTRL_araddr      (ms_araddr),
        .M_AXI_MCLKCTRL_arprot      (ms_arprot),
        .M_AXI_MCLKCTRL_arvalid     (ms_arvalid),
        .M_AXI_MCLKCTRL_arready     (ms_arready),
        .M_AXI_MCLKCTRL_rdata       (ms_rdata),
        .M_AXI_MCLKCTRL_rresp       (ms_rresp),
        .M_AXI_MCLKCTRL_rvalid      (ms_rvalid),
        .M_AXI_MCLKCTRL_rready      (ms_rready),
        .M_AXI_MCLKSTAT_awaddr      (mc_awaddr),
        .M_AXI_MCLKSTAT_awprot      (mc_awprot),
        .M_AXI_MCLKSTAT_awvalid     (mc_awvalid),
        .M_AXI_MCLKSTAT_awready     (mc_awready),
        .M_AXI_MCLKSTAT_wdata       (mc_wdata),
        .M_AXI_MCLKSTAT_wstrb       (mc_wstrb),
        .M_AXI_MCLKSTAT_wvalid      (mc_wvalid),
        .M_AXI_MCLKSTAT_wready      (mc_wready),
        .M_AXI_MCLKSTAT_bresp       (mc_bresp),
        .M_AXI_MCLKSTAT_bvalid      (mc_bvalid),
        .M_AXI_MCLKSTAT_bready      (mc_bready),
        .M_AXI_MCLKSTAT_araddr      (mc_araddr),
        .M_AXI_MCLKSTAT_arprot      (mc_arprot),
        .M_AXI_MCLKSTAT_arvalid     (mc_arvalid),
        .M_AXI_MCLKSTAT_arready     (mc_arready),
        .M_AXI_MCLKSTAT_rdata       (mc_rdata),
        .M_AXI_MCLKSTAT_rresp       (mc_rresp),
        .M_AXI_MCLKSTAT_rvalid      (mc_rvalid),
        .M_AXI_MCLKSTAT_rready      (mc_rready),
`endif
`ifdef INCLUDE_LINK
        .link_mclk                  (mclk),
        .link_mreset                (!rst_n),
        .M_AXIS_LINK_MM2S_tdata     (mm2s_tdata),
        .M_AXIS_LINK_MM2S_tid       (mm2s_tid),
        .M_AXIS_LINK_MM2S_tvalid    (mm2s_tvalid),
        .M_AXIS_LINK_MM2S_tready    (mm2s_tready),
        .S_AXIS_LINK_S2MM_tdata     (s2mm_tdata),
        .S_AXIS_LINK_S2MM_tid       (s2mm_tid),
        .S_AXIS_LINK_S2MM_tvalid    (s2mm_tvalid),
        .S_AXIS_LINK_S2MM_tready    (s2mm_tready),
        .M_AXI_LINKSTAT_awaddr      (stat_awaddr),
        .M_AXI_LINKSTAT_awprot      (stat_awprot),
        .M_AXI_LINKSTAT_awvalid     (stat_awvalid),
        .M_AXI_LINKSTAT_awready     (stat_awready),
        .M_AXI_LINKSTAT_wdata       (stat_wdata),
        .M_AXI_LINKSTAT_wstrb       (stat_wstrb),
        .M_AXI_LINKSTAT_wvalid      (stat_wvalid),
        .M_AXI_LINKSTAT_wready      (stat_wready),
        .M_AXI_LINKSTAT_bresp       (stat_bresp),
        .M_AXI_LINKSTAT_bvalid      (stat_bvalid),
        .M_AXI_LINKSTAT_bready      (stat_bready),
        .M_AXI_LINKSTAT_araddr      (stat_araddr),
        .M_AXI_LINKSTAT_arprot      (stat_arprot),
        .M_AXI_LINKSTAT_arvalid     (stat_arvalid),
        .M_AXI_LINKSTAT_arready     (stat_arready),
        .M_AXI_LINKSTAT_rdata       (stat_rdata),
        .M_AXI_LINKSTAT_rresp       (stat_rresp),
        .M_AXI_LINKSTAT_rvalid      (stat_rvalid),
        .M_AXI_LINKSTAT_rready      (stat_rready),
`endif
`ifdef INCLUDE_LINK2
        .M_AXIS_LINK2_MM2S_tdata    (mm2s2_tdata),
        .M_AXIS_LINK2_MM2S_tid      (mm2s2_tid),
        .M_AXIS_LINK2_MM2S_tvalid   (mm2s2_tvalid),
        .M_AXIS_LINK2_MM2S_tready   (mm2s2_tready),
        .S_AXIS_LINK2_S2MM_tdata    (s2mm2_tdata),
        .S_AXIS_LINK2_S2MM_tid      (s2mm2_tid),
        .S_AXIS_LINK2_S2MM_tvalid   (s2mm2_tvalid),
        .S_AXIS_LINK2_S2MM_tready   (s2mm2_tready),
        .M_AXI_LINK2STAT_awaddr     (stat2_awaddr),
        .M_AXI_LINK2STAT_awprot     (stat2_awprot),
        .M_AXI_LINK2STAT_awvalid    (stat2_awvalid),
        .M_AXI_LINK2STAT_awready    (stat2_awready),
        .M_AXI_LINK2STAT_wdata      (stat2_wdata),
        .M_AXI_LINK2STAT_wstrb      (stat2_wstrb),
        .M_AXI_LINK2STAT_wvalid     (stat2_wvalid),
        .M_AXI_LINK2STAT_wready     (stat2_wready),
        .M_AXI_LINK2STAT_bresp      (stat2_bresp),
        .M_AXI_LINK2STAT_bvalid     (stat2_bvalid),
        .M_AXI_LINK2STAT_bready     (stat2_bready),
        .M_AXI_LINK2STAT_araddr     (stat2_araddr),
        .M_AXI_LINK2STAT_arprot     (stat2_arprot),
        .M_AXI_LINK2STAT_arvalid    (stat2_arvalid),
        .M_AXI_LINK2STAT_arready    (stat2_arready),
        .M_AXI_LINK2STAT_rdata      (stat2_rdata),
        .M_AXI_LINK2STAT_rresp      (stat2_rresp),
        .M_AXI_LINK2STAT_rvalid     (stat2_rvalid),
        .M_AXI_LINK2STAT_rready     (stat2_rready),
`endif
`ifdef INCLUDE_LINK3
        .M_AXIS_LINK3_MM2S_tdata    (mm2s3_tdata),
        .M_AXIS_LINK3_MM2S_tid      (mm2s3_tid),
        .M_AXIS_LINK3_MM2S_tvalid   (mm2s3_tvalid),
        .M_AXIS_LINK3_MM2S_tready   (mm2s3_tready),
        .S_AXIS_LINK3_S2MM_tdata    (s2mm3_tdata),
        .S_AXIS_LINK3_S2MM_tid      (s2mm3_tid),
        .S_AXIS_LINK3_S2MM_tvalid   (s2mm3_tvalid),
        .S_AXIS_LINK3_S2MM_tready   (s2mm3_tready),
        .M_AXI_LINK3STAT_awaddr     (stat3_awaddr),
        .M_AXI_LINK3STAT_awprot     (stat3_awprot),
        .M_AXI_LINK3STAT_awvalid    (stat3_awvalid),
        .M_AXI_LINK3STAT_awready    (stat3_awready),
        .M_AXI_LINK3STAT_wdata      (stat3_wdata),
        .M_AXI_LINK3STAT_wstrb      (stat3_wstrb),
        .M_AXI_LINK3STAT_wvalid     (stat3_wvalid),
        .M_AXI_LINK3STAT_wready     (stat3_wready),
        .M_AXI_LINK3STAT_bresp      (stat3_bresp),
        .M_AXI_LINK3STAT_bvalid     (stat3_bvalid),
        .M_AXI_LINK3STAT_bready     (stat3_bready),
        .M_AXI_LINK3STAT_araddr     (stat3_araddr),
        .M_AXI_LINK3STAT_arprot     (stat3_arprot),
        .M_AXI_LINK3STAT_arvalid    (stat3_arvalid),
        .M_AXI_LINK3STAT_arready    (stat3_arready),
        .M_AXI_LINK3STAT_rdata      (stat3_rdata),
        .M_AXI_LINK3STAT_rresp      (stat3_rresp),
        .M_AXI_LINK3STAT_rvalid     (stat3_rvalid),
        .M_AXI_LINK3STAT_rready     (stat3_rready),
`endif
        .M_AXI_BUSMX_awaddr   (bmx_awaddr),
        .M_AXI_BUSMX_awprot   (bmx_awprot),
        .M_AXI_BUSMX_awvalid  (bmx_awvalid),
        .M_AXI_BUSMX_awready  (bmx_awready),
        .M_AXI_BUSMX_wdata    (bmx_wdata),
        .M_AXI_BUSMX_wstrb    (bmx_wstrb),
        .M_AXI_BUSMX_wvalid   (bmx_wvalid),
        .M_AXI_BUSMX_wready   (bmx_wready),
        .M_AXI_BUSMX_bresp    (bmx_bresp),
        .M_AXI_BUSMX_bvalid   (bmx_bvalid),
        .M_AXI_BUSMX_bready   (bmx_bready),
        .M_AXI_BUSMX_araddr   (bmx_araddr),
        .M_AXI_BUSMX_arprot   (bmx_arprot),
        .M_AXI_BUSMX_arvalid  (bmx_arvalid),
        .M_AXI_BUSMX_arready  (bmx_arready),
        .M_AXI_BUSMX_rdata    (bmx_rdata),
        .M_AXI_BUSMX_rresp    (bmx_rresp),
        .M_AXI_BUSMX_rvalid   (bmx_rvalid),
        .M_AXI_BUSMX_rready   (bmx_rready),
        .M_AXI_INLVL_awaddr   (ilv_awaddr),
        .M_AXI_INLVL_awprot   (ilv_awprot),
        .M_AXI_INLVL_awvalid  (ilv_awvalid),
        .M_AXI_INLVL_awready  (ilv_awready),
        .M_AXI_INLVL_wdata    (ilv_wdata),
        .M_AXI_INLVL_wstrb    (ilv_wstrb),
        .M_AXI_INLVL_wvalid   (ilv_wvalid),
        .M_AXI_INLVL_wready   (ilv_wready),
        .M_AXI_INLVL_bresp    (ilv_bresp),
        .M_AXI_INLVL_bvalid   (ilv_bvalid),
        .M_AXI_INLVL_bready   (ilv_bready),
        .M_AXI_INLVL_araddr   (ilv_araddr),
        .M_AXI_INLVL_arprot   (ilv_arprot),
        .M_AXI_INLVL_arvalid  (ilv_arvalid),
        .M_AXI_INLVL_arready  (ilv_arready),
        .M_AXI_INLVL_rdata    (ilv_rdata),
        .M_AXI_INLVL_rresp    (ilv_rresp),
        .M_AXI_INLVL_rvalid   (ilv_rvalid),
        .M_AXI_INLVL_rready   (ilv_rready),
        .M_AXI_BUSLVL_awaddr  (blv_awaddr),
        .M_AXI_BUSLVL_awprot  (blv_awprot),
        .M_AXI_BUSLVL_awvalid (blv_awvalid),
        .M_AXI_BUSLVL_awready (blv_awready),
        .M_AXI_BUSLVL_wdata   (blv_wdata),
        .M_AXI_BUSLVL_wstrb   (blv_wstrb),
        .M_AXI_BUSLVL_wvalid  (blv_wvalid),
        .M_AXI_BUSLVL_wready  (blv_wready),
        .M_AXI_BUSLVL_bresp   (blv_bresp),
        .M_AXI_BUSLVL_bvalid  (blv_bvalid),
        .M_AXI_BUSLVL_bready  (blv_bready),
        .M_AXI_BUSLVL_araddr  (blv_araddr),
        .M_AXI_BUSLVL_arprot  (blv_arprot),
        .M_AXI_BUSLVL_arvalid (blv_arvalid),
        .M_AXI_BUSLVL_arready (blv_arready),
        .M_AXI_BUSLVL_rdata   (blv_rdata),
        .M_AXI_BUSLVL_rresp   (blv_rresp),
        .M_AXI_BUSLVL_rvalid  (blv_rvalid),
        .M_AXI_BUSLVL_rready  (blv_rready),
        .M_AXI_OUTLVL_awaddr  (olv_awaddr),
        .M_AXI_OUTLVL_awprot  (olv_awprot),
        .M_AXI_OUTLVL_awvalid (olv_awvalid),
        .M_AXI_OUTLVL_awready (olv_awready),
        .M_AXI_OUTLVL_wdata   (olv_wdata),
        .M_AXI_OUTLVL_wstrb   (olv_wstrb),
        .M_AXI_OUTLVL_wvalid  (olv_wvalid),
        .M_AXI_OUTLVL_wready  (olv_wready),
        .M_AXI_OUTLVL_bresp   (olv_bresp),
        .M_AXI_OUTLVL_bvalid  (olv_bvalid),
        .M_AXI_OUTLVL_bready  (olv_bready),
        .M_AXI_OUTLVL_araddr  (olv_araddr),
        .M_AXI_OUTLVL_arprot  (olv_arprot),
        .M_AXI_OUTLVL_arvalid (olv_arvalid),
        .M_AXI_OUTLVL_arready (olv_arready),
        .M_AXI_OUTLVL_rdata   (olv_rdata),
        .M_AXI_OUTLVL_rresp   (olv_rresp),
        .M_AXI_OUTLVL_rvalid  (olv_rvalid),
        .M_AXI_OUTLVL_rready  (olv_rready),
        .M_AXI_INMTR_awaddr   (imt_awaddr),
        .M_AXI_INMTR_awprot   (imt_awprot),
        .M_AXI_INMTR_awvalid  (imt_awvalid),
        .M_AXI_INMTR_awready  (imt_awready),
        .M_AXI_INMTR_wdata    (imt_wdata),
        .M_AXI_INMTR_wstrb    (imt_wstrb),
        .M_AXI_INMTR_wvalid   (imt_wvalid),
        .M_AXI_INMTR_wready   (imt_wready),
        .M_AXI_INMTR_bresp    (imt_bresp),
        .M_AXI_INMTR_bvalid   (imt_bvalid),
        .M_AXI_INMTR_bready   (imt_bready),
        .M_AXI_INMTR_araddr   (imt_araddr),
        .M_AXI_INMTR_arprot   (imt_arprot),
        .M_AXI_INMTR_arvalid  (imt_arvalid),
        .M_AXI_INMTR_arready  (imt_arready),
        .M_AXI_INMTR_rdata    (imt_rdata),
        .M_AXI_INMTR_rresp    (imt_rresp),
        .M_AXI_INMTR_rvalid   (imt_rvalid),
        .M_AXI_INMTR_rready   (imt_rready),
        .M_AXI_BUSMTR_awaddr  (bmt_awaddr),
        .M_AXI_BUSMTR_awprot  (bmt_awprot),
        .M_AXI_BUSMTR_awvalid (bmt_awvalid),
        .M_AXI_BUSMTR_awready (bmt_awready),
        .M_AXI_BUSMTR_wdata   (bmt_wdata),
        .M_AXI_BUSMTR_wstrb   (bmt_wstrb),
        .M_AXI_BUSMTR_wvalid  (bmt_wvalid),
        .M_AXI_BUSMTR_wready  (bmt_wready),
        .M_AXI_BUSMTR_bresp   (bmt_bresp),
        .M_AXI_BUSMTR_bvalid  (bmt_bvalid),
        .M_AXI_BUSMTR_bready  (bmt_bready),
        .M_AXI_BUSMTR_araddr  (bmt_araddr),
        .M_AXI_BUSMTR_arprot  (bmt_arprot),
        .M_AXI_BUSMTR_arvalid (bmt_arvalid),
        .M_AXI_BUSMTR_arready (bmt_arready),
        .M_AXI_BUSMTR_rdata   (bmt_rdata),
        .M_AXI_BUSMTR_rresp   (bmt_rresp),
        .M_AXI_BUSMTR_rvalid  (bmt_rvalid),
        .M_AXI_BUSMTR_rready  (bmt_rready),
        .M_AXI_OUTMTR_awaddr  (omt_awaddr),
        .M_AXI_OUTMTR_awprot  (omt_awprot),
        .M_AXI_OUTMTR_awvalid (omt_awvalid),
        .M_AXI_OUTMTR_awready (omt_awready),
        .M_AXI_OUTMTR_wdata   (omt_wdata),
        .M_AXI_OUTMTR_wstrb   (omt_wstrb),
        .M_AXI_OUTMTR_wvalid  (omt_wvalid),
        .M_AXI_OUTMTR_wready  (omt_wready),
        .M_AXI_OUTMTR_bresp   (omt_bresp),
        .M_AXI_OUTMTR_bvalid  (omt_bvalid),
        .M_AXI_OUTMTR_bready  (omt_bready),
        .M_AXI_OUTMTR_araddr  (omt_araddr),
        .M_AXI_OUTMTR_arprot  (omt_arprot),
        .M_AXI_OUTMTR_arvalid (omt_arvalid),
        .M_AXI_OUTMTR_arready (omt_arready),
        .M_AXI_OUTMTR_rdata   (omt_rdata),
        .M_AXI_OUTMTR_rresp   (omt_rresp),
        .M_AXI_OUTMTR_rvalid  (omt_rvalid),
        .M_AXI_OUTMTR_rready  (omt_rready),
        .M_AXI_INPATCH_awaddr   (ipt_awaddr),
        .M_AXI_INPATCH_awprot   (ipt_awprot),
        .M_AXI_INPATCH_awvalid  (ipt_awvalid),
        .M_AXI_INPATCH_awready  (ipt_awready),
        .M_AXI_INPATCH_wdata    (ipt_wdata),
        .M_AXI_INPATCH_wstrb    (ipt_wstrb),
        .M_AXI_INPATCH_wvalid   (ipt_wvalid),
        .M_AXI_INPATCH_wready   (ipt_wready),
        .M_AXI_INPATCH_bresp    (ipt_bresp),
        .M_AXI_INPATCH_bvalid   (ipt_bvalid),
        .M_AXI_INPATCH_bready   (ipt_bready),
        .M_AXI_INPATCH_araddr   (ipt_araddr),
        .M_AXI_INPATCH_arprot   (ipt_arprot),
        .M_AXI_INPATCH_arvalid  (ipt_arvalid),
        .M_AXI_INPATCH_arready  (ipt_arready),
        .M_AXI_INPATCH_rdata    (ipt_rdata),
        .M_AXI_INPATCH_rresp    (ipt_rresp),
        .M_AXI_INPATCH_rvalid   (ipt_rvalid),
        .M_AXI_INPATCH_rready   (ipt_rready),
        .M_AXI_OUTPATCH_awaddr  (opt_awaddr),
        .M_AXI_OUTPATCH_awprot  (opt_awprot),
        .M_AXI_OUTPATCH_awvalid (opt_awvalid),
        .M_AXI_OUTPATCH_awready (opt_awready),
        .M_AXI_OUTPATCH_wdata   (opt_wdata),
        .M_AXI_OUTPATCH_wstrb   (opt_wstrb),
        .M_AXI_OUTPATCH_wvalid  (opt_wvalid),
        .M_AXI_OUTPATCH_wready  (opt_wready),
        .M_AXI_OUTPATCH_bresp   (opt_bresp),
        .M_AXI_OUTPATCH_bvalid  (opt_bvalid),
        .M_AXI_OUTPATCH_bready  (opt_bready),
        .M_AXI_OUTPATCH_araddr  (opt_araddr),
        .M_AXI_OUTPATCH_arprot  (opt_arprot),
        .M_AXI_OUTPATCH_arvalid (opt_arvalid),
        .M_AXI_OUTPATCH_arready (opt_arready),
        .M_AXI_OUTPATCH_rdata   (opt_rdata),
        .M_AXI_OUTPATCH_rresp   (opt_rresp),
        .M_AXI_OUTPATCH_rvalid  (opt_rvalid),
        .M_AXI_OUTPATCH_rready  (opt_rready),
        .M_AXI_INSERT_awaddr    (irt_awaddr),
        .M_AXI_INSERT_awprot    (irt_awprot),
        .M_AXI_INSERT_awvalid   (irt_awvalid),
        .M_AXI_INSERT_awready   (irt_awready),
        .M_AXI_INSERT_wdata     (irt_wdata),
        .M_AXI_INSERT_wstrb     (irt_wstrb),
        .M_AXI_INSERT_wvalid    (irt_wvalid),
        .M_AXI_INSERT_wready    (irt_wready),
        .M_AXI_INSERT_bresp     (irt_bresp),
        .M_AXI_INSERT_bvalid    (irt_bvalid),
        .M_AXI_INSERT_bready    (irt_bready),
        .M_AXI_INSERT_araddr    (irt_araddr),
        .M_AXI_INSERT_arprot    (irt_arprot),
        .M_AXI_INSERT_arvalid   (irt_arvalid),
        .M_AXI_INSERT_arready   (irt_arready),
        .M_AXI_INSERT_rdata     (irt_rdata),
        .M_AXI_INSERT_rresp     (irt_rresp),
        .M_AXI_INSERT_rvalid    (irt_rvalid),
        .M_AXI_INSERT_rready    (irt_rready),
        .M_AXI_GPOOL_awaddr     (gpl_awaddr),
        .M_AXI_GPOOL_awprot     (gpl_awprot),
        .M_AXI_GPOOL_awvalid    (gpl_awvalid),
        .M_AXI_GPOOL_awready    (gpl_awready),
        .M_AXI_GPOOL_wdata      (gpl_wdata),
        .M_AXI_GPOOL_wstrb      (gpl_wstrb),
        .M_AXI_GPOOL_wvalid     (gpl_wvalid),
        .M_AXI_GPOOL_wready     (gpl_wready),
        .M_AXI_GPOOL_bresp      (gpl_bresp),
        .M_AXI_GPOOL_bvalid     (gpl_bvalid),
        .M_AXI_GPOOL_bready     (gpl_bready),
        .M_AXI_GPOOL_araddr     (gpl_araddr),
        .M_AXI_GPOOL_arprot     (gpl_arprot),
        .M_AXI_GPOOL_arvalid    (gpl_arvalid),
        .M_AXI_GPOOL_arready    (gpl_arready),
        .M_AXI_GPOOL_rdata      (gpl_rdata),
        .M_AXI_GPOOL_rresp      (gpl_rresp),
        .M_AXI_GPOOL_rvalid     (gpl_rvalid),
        .M_AXI_GPOOL_rready     (gpl_rready),
        .M_AXI_EQPOOL_awaddr    (eqp_awaddr),
        .M_AXI_EQPOOL_awprot    (eqp_awprot),
        .M_AXI_EQPOOL_awvalid   (eqp_awvalid),
        .M_AXI_EQPOOL_awready   (eqp_awready),
        .M_AXI_EQPOOL_wdata     (eqp_wdata),
        .M_AXI_EQPOOL_wstrb     (eqp_wstrb),
        .M_AXI_EQPOOL_wvalid    (eqp_wvalid),
        .M_AXI_EQPOOL_wready    (eqp_wready),
        .M_AXI_EQPOOL_bresp     (eqp_bresp),
        .M_AXI_EQPOOL_bvalid    (eqp_bvalid),
        .M_AXI_EQPOOL_bready    (eqp_bready),
        .M_AXI_EQPOOL_araddr    (eqp_araddr),
        .M_AXI_EQPOOL_arprot    (eqp_arprot),
        .M_AXI_EQPOOL_arvalid   (eqp_arvalid),
        .M_AXI_EQPOOL_arready   (eqp_arready),
        .M_AXI_EQPOOL_rdata     (eqp_rdata),
        .M_AXI_EQPOOL_rresp     (eqp_rresp),
        .M_AXI_EQPOOL_rvalid    (eqp_rvalid),
        .M_AXI_EQPOOL_rready    (eqp_rready),
        .M_AXI_TIMECODE_awaddr  (tcd_awaddr),
        .M_AXI_TIMECODE_awprot  (tcd_awprot),
        .M_AXI_TIMECODE_awvalid (tcd_awvalid),
        .M_AXI_TIMECODE_awready (tcd_awready),
        .M_AXI_TIMECODE_wdata   (tcd_wdata),
        .M_AXI_TIMECODE_wstrb   (tcd_wstrb),
        .M_AXI_TIMECODE_wvalid  (tcd_wvalid),
        .M_AXI_TIMECODE_wready  (tcd_wready),
        .M_AXI_TIMECODE_bresp   (tcd_bresp),
        .M_AXI_TIMECODE_bvalid  (tcd_bvalid),
        .M_AXI_TIMECODE_bready  (tcd_bready),
        .M_AXI_TIMECODE_araddr  (tcd_araddr),
        .M_AXI_TIMECODE_arprot  (tcd_arprot),
        .M_AXI_TIMECODE_arvalid (tcd_arvalid),
        .M_AXI_TIMECODE_arready (tcd_arready),
        .M_AXI_TIMECODE_rdata   (tcd_rdata),
        .M_AXI_TIMECODE_rresp   (tcd_rresp),
        .M_AXI_TIMECODE_rvalid  (tcd_rvalid),
        .M_AXI_TIMECODE_rready  (tcd_rready),
        .M_AXI_DYNPOOL_awaddr   (dyp_awaddr),
        .M_AXI_DYNPOOL_awprot   (dyp_awprot),
        .M_AXI_DYNPOOL_awvalid  (dyp_awvalid),
        .M_AXI_DYNPOOL_awready  (dyp_awready),
        .M_AXI_DYNPOOL_wdata    (dyp_wdata),
        .M_AXI_DYNPOOL_wstrb    (dyp_wstrb),
        .M_AXI_DYNPOOL_wvalid   (dyp_wvalid),
        .M_AXI_DYNPOOL_wready   (dyp_wready),
        .M_AXI_DYNPOOL_bresp    (dyp_bresp),
        .M_AXI_DYNPOOL_bvalid   (dyp_bvalid),
        .M_AXI_DYNPOOL_bready   (dyp_bready),
        .M_AXI_DYNPOOL_araddr   (dyp_araddr),
        .M_AXI_DYNPOOL_arprot   (dyp_arprot),
        .M_AXI_DYNPOOL_arvalid  (dyp_arvalid),
        .M_AXI_DYNPOOL_arready  (dyp_arready),
        .M_AXI_DYNPOOL_rdata    (dyp_rdata),
        .M_AXI_DYNPOOL_rresp    (dyp_rresp),
        .M_AXI_DYNPOOL_rvalid   (dyp_rvalid),
        .M_AXI_DYNPOOL_rready   (dyp_rready),
        .M_AXI_DYNMTR_awaddr    (dym_awaddr),
        .M_AXI_DYNMTR_awprot    (dym_awprot),
        .M_AXI_DYNMTR_awvalid   (dym_awvalid),
        .M_AXI_DYNMTR_awready   (dym_awready),
        .M_AXI_DYNMTR_wdata     (dym_wdata),
        .M_AXI_DYNMTR_wstrb     (dym_wstrb),
        .M_AXI_DYNMTR_wvalid    (dym_wvalid),
        .M_AXI_DYNMTR_wready    (dym_wready),
        .M_AXI_DYNMTR_bresp     (dym_bresp),
        .M_AXI_DYNMTR_bvalid    (dym_bvalid),
        .M_AXI_DYNMTR_bready    (dym_bready),
        .M_AXI_DYNMTR_araddr    (dym_araddr),
        .M_AXI_DYNMTR_arprot    (dym_arprot),
        .M_AXI_DYNMTR_arvalid   (dym_arvalid),
        .M_AXI_DYNMTR_arready   (dym_arready),
        .M_AXI_DYNMTR_rdata     (dym_rdata),
        .M_AXI_DYNMTR_rresp     (dym_rresp),
        .M_AXI_DYNMTR_rvalid    (dym_rvalid),
        .M_AXI_DYNMTR_rready    (dym_rready),
        .ctrl_aclk            (ctrl_aclk),
        .ctrl_aresetn         (ctrl_aresetn),
        .M_AXI_CTRL_awaddr    (ctrl_awaddr),
        .M_AXI_CTRL_awprot    (ctrl_awprot),
        .M_AXI_CTRL_awvalid   (ctrl_awvalid),
        .M_AXI_CTRL_awready   (ctrl_awready),
        .M_AXI_CTRL_wdata     (ctrl_wdata),
        .M_AXI_CTRL_wstrb     (ctrl_wstrb),
        .M_AXI_CTRL_wvalid    (ctrl_wvalid),
        .M_AXI_CTRL_wready    (ctrl_wready),
        .M_AXI_CTRL_bresp     (ctrl_bresp),
        .M_AXI_CTRL_bvalid    (ctrl_bvalid),
        .M_AXI_CTRL_bready    (ctrl_bready),
        .M_AXI_CTRL_araddr    (ctrl_araddr),
        .M_AXI_CTRL_arprot    (ctrl_arprot),
        .M_AXI_CTRL_arvalid   (ctrl_arvalid),
        .M_AXI_CTRL_arready   (ctrl_arready),
        .M_AXI_CTRL_rdata     (ctrl_rdata),
        .M_AXI_CTRL_rresp     (ctrl_rresp),
        .M_AXI_CTRL_rvalid    (ctrl_rvalid),
        .M_AXI_CTRL_rready    (ctrl_rready)
    );

    // The input matrix (zone inputMatrix: input -> bus since Phase 12), at
    // 0x8000_0000 as before.
    matrix_regs_axil #(
        .N_IN (N), .N_OUT (N_BUS), .GAIN_WIDTH (GW), .GAIN_FRAC (GF), .LANES (L1),
        .ADDR_WIDTH (12), .RESET_GAINS (IN_MX_GAINS)
    ) u_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (ctrl_awaddr[11:0]), .s_axi_awvalid (ctrl_awvalid),
        .s_axi_awready (ctrl_awready),
        .s_axi_wdata   (ctrl_wdata),  .s_axi_wstrb  (ctrl_wstrb),
        .s_axi_wvalid  (ctrl_wvalid), .s_axi_wready (ctrl_wready),
        .s_axi_bresp   (ctrl_bresp),  .s_axi_bvalid (ctrl_bvalid),
        .s_axi_bready  (ctrl_bready),
        .s_axi_araddr  (ctrl_araddr[11:0]), .s_axi_arvalid (ctrl_arvalid),
        .s_axi_arready (ctrl_arready),
        .s_axi_rdata   (ctrl_rdata),  .s_axi_rresp  (ctrl_rresp),
        .s_axi_rvalid  (ctrl_rvalid), .s_axi_rready (ctrl_rready),
        .mclk (mclk), .frame_i (in_mx_swap),
        .coef_addr (in_mx_bk_addr), .coef_data (in_mx_bk_data)
    );

    // Phase 12: the bus matrix (zone busMatrix, bus -> output) ...
    matrix_regs_axil #(
        .N_IN (N_BUS), .N_OUT (N), .GAIN_WIDTH (GW), .GAIN_FRAC (GF), .LANES (L2),
        .ADDR_WIDTH (12), .RESET_GAINS (BUS_MX_GAINS)
    ) u_busmx_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (bmx_awaddr[11:0]), .s_axi_awvalid (bmx_awvalid),
        .s_axi_awready (bmx_awready),
        .s_axi_wdata   (bmx_wdata),  .s_axi_wstrb  (bmx_wstrb),
        .s_axi_wvalid  (bmx_wvalid), .s_axi_wready (bmx_wready),
        .s_axi_bresp   (bmx_bresp),  .s_axi_bvalid (bmx_bvalid),
        .s_axi_bready  (bmx_bready),
        .s_axi_araddr  (bmx_araddr[11:0]), .s_axi_arvalid (bmx_arvalid),
        .s_axi_arready (bmx_arready),
        .s_axi_rdata   (bmx_rdata),  .s_axi_rresp  (bmx_rresp),
        .s_axi_rvalid  (bmx_rvalid), .s_axi_rready (bmx_rready),
        .mclk (mclk), .frame_i (bus_mx_swap),
        .coef_addr (bus_mx_bk_addr), .coef_data (bus_mx_bk_data)
    );

    // ... and the three level stages (zones inputChannel, busChannel,
    // outputChannel); TAP in CONFIG says which is which.
    gain_regs_axil #(
        .N (N), .TAP (0), .GAIN_WIDTH (GW), .GAIN_FRAC (GF),
        .ADDR_WIDTH (12), .RESET_GAINS (LEVEL_GAINS)
    ) u_inlvl_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (ilv_awaddr[11:0]), .s_axi_awvalid (ilv_awvalid),
        .s_axi_awready (ilv_awready),
        .s_axi_wdata   (ilv_wdata),  .s_axi_wstrb  (ilv_wstrb),
        .s_axi_wvalid  (ilv_wvalid), .s_axi_wready (ilv_wready),
        .s_axi_bresp   (ilv_bresp),  .s_axi_bvalid (ilv_bvalid),
        .s_axi_bready  (ilv_bready),
        .s_axi_araddr  (ilv_araddr[11:0]), .s_axi_arvalid (ilv_arvalid),
        .s_axi_arready (ilv_arready),
        .s_axi_rdata   (ilv_rdata),  .s_axi_rresp  (ilv_rresp),
        .s_axi_rvalid  (ilv_rvalid), .s_axi_rready (ilv_rready),
        .mclk (mclk), .frame_i (in_lvl_swap),
        .coef_addr (in_lvl_bk_addr), .coef_data (in_lvl_bk_data)
    );

    gain_regs_axil #(
        .N (N_BUS), .TAP (1), .GAIN_WIDTH (GW), .GAIN_FRAC (GF),
        .ADDR_WIDTH (12), .RESET_GAINS (LEVEL_GAINS)
    ) u_buslvl_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (blv_awaddr[11:0]), .s_axi_awvalid (blv_awvalid),
        .s_axi_awready (blv_awready),
        .s_axi_wdata   (blv_wdata),  .s_axi_wstrb  (blv_wstrb),
        .s_axi_wvalid  (blv_wvalid), .s_axi_wready (blv_wready),
        .s_axi_bresp   (blv_bresp),  .s_axi_bvalid (blv_bvalid),
        .s_axi_bready  (blv_bready),
        .s_axi_araddr  (blv_araddr[11:0]), .s_axi_arvalid (blv_arvalid),
        .s_axi_arready (blv_arready),
        .s_axi_rdata   (blv_rdata),  .s_axi_rresp  (blv_rresp),
        .s_axi_rvalid  (blv_rvalid), .s_axi_rready (blv_rready),
        .mclk (mclk), .frame_i (bus_lvl_swap),
        .coef_addr (bus_lvl_bk_addr), .coef_data (bus_lvl_bk_data)
    );

    gain_regs_axil #(
        .N (N), .TAP (2), .GAIN_WIDTH (GW), .GAIN_FRAC (GF),
        .ADDR_WIDTH (12), .RESET_GAINS (LEVEL_GAINS)
    ) u_outlvl_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (olv_awaddr[11:0]), .s_axi_awvalid (olv_awvalid),
        .s_axi_awready (olv_awready),
        .s_axi_wdata   (olv_wdata),  .s_axi_wstrb  (olv_wstrb),
        .s_axi_wvalid  (olv_wvalid), .s_axi_wready (olv_wready),
        .s_axi_bresp   (olv_bresp),  .s_axi_bvalid (olv_bvalid),
        .s_axi_bready  (olv_bready),
        .s_axi_araddr  (olv_araddr[11:0]), .s_axi_arvalid (olv_arvalid),
        .s_axi_arready (olv_arready),
        .s_axi_rdata   (olv_rdata),  .s_axi_rresp  (olv_rresp),
        .s_axi_rvalid  (olv_rvalid), .s_axi_rready (olv_rready),
        .mclk (mclk), .frame_i (out_lvl_swap),
        .coef_addr (out_lvl_bk_addr), .coef_data (out_lvl_bk_data)
    );

    // Phase 13: a peak meter on each tap (zones inputChannel, busChannel,
    // outputChannel, post-level); TAP in CONFIG says which is which.
    peak_regs_axil #(.N (N), .TAP (0), .SW (SW), .ADDR_WIDTH (12)) u_inmtr_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (imt_awaddr[11:0]), .s_axi_awvalid (imt_awvalid),
        .s_axi_awready (imt_awready),
        .s_axi_wdata   (imt_wdata),  .s_axi_wstrb  (imt_wstrb),
        .s_axi_wvalid  (imt_wvalid), .s_axi_wready (imt_wready),
        .s_axi_bresp   (imt_bresp),  .s_axi_bvalid (imt_bvalid),
        .s_axi_bready  (imt_bready),
        .s_axi_araddr  (imt_araddr[11:0]), .s_axi_arvalid (imt_arvalid),
        .s_axi_arready (imt_arready),
        .s_axi_rdata   (imt_rdata),  .s_axi_rresp  (imt_rresp),
        .s_axi_rvalid  (imt_rvalid), .s_axi_rready (imt_rready),
        .mclk (mclk), .frame_i (tap_in_last),
        .s_valid (tap_in_valid), .s_ch (tap_in_ch), .s_data (tap_in_data)
    );

    peak_regs_axil #(.N (N_BUS), .TAP (1), .SW (SW), .ADDR_WIDTH (12)) u_busmtr_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (bmt_awaddr[11:0]), .s_axi_awvalid (bmt_awvalid),
        .s_axi_awready (bmt_awready),
        .s_axi_wdata   (bmt_wdata),  .s_axi_wstrb  (bmt_wstrb),
        .s_axi_wvalid  (bmt_wvalid), .s_axi_wready (bmt_wready),
        .s_axi_bresp   (bmt_bresp),  .s_axi_bvalid (bmt_bvalid),
        .s_axi_bready  (bmt_bready),
        .s_axi_araddr  (bmt_araddr[11:0]), .s_axi_arvalid (bmt_arvalid),
        .s_axi_arready (bmt_arready),
        .s_axi_rdata   (bmt_rdata),  .s_axi_rresp  (bmt_rresp),
        .s_axi_rvalid  (bmt_rvalid), .s_axi_rready (bmt_rready),
        .mclk (mclk), .frame_i (tap_bus_last),
        .s_valid (tap_bus_valid), .s_ch (tap_bus_ch), .s_data (tap_bus_data)
    );

    peak_regs_axil #(.N (N), .TAP (2), .SW (SW), .ADDR_WIDTH (12)) u_outmtr_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (omt_awaddr[11:0]), .s_axi_awvalid (omt_awvalid),
        .s_axi_awready (omt_awready),
        .s_axi_wdata   (omt_wdata),  .s_axi_wstrb  (omt_wstrb),
        .s_axi_wvalid  (omt_wvalid), .s_axi_wready (omt_wready),
        .s_axi_bresp   (omt_bresp),  .s_axi_bvalid (omt_bvalid),
        .s_axi_bready  (omt_bready),
        .s_axi_araddr  (omt_araddr[11:0]), .s_axi_arvalid (omt_arvalid),
        .s_axi_arready (omt_arready),
        .s_axi_rdata   (omt_rdata),  .s_axi_rresp  (omt_rresp),
        .s_axi_rvalid  (omt_rvalid), .s_axi_rready (omt_rready),
        .mclk (mclk), .frame_i (tap_out_last),
        .s_valid (tap_out_valid), .s_ch (tap_out_ch), .s_data (tap_out_data)
    );

    // Phase 15: the I/O patch, one window per side (zones inputChannel
    // "source", outputChannel "destination"); DIR in CONFIG says which. Both
    // start all None (CS5).
    patch_regs_axil #(.N (N), .P (P), .DIR (0), .ADDR_WIDTH (12), .RESET_TABLE (PATCH_NONE))
    u_inpatch_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (ipt_awaddr[11:0]), .s_axi_awvalid (ipt_awvalid),
        .s_axi_awready (ipt_awready),
        .s_axi_wdata   (ipt_wdata),  .s_axi_wstrb  (ipt_wstrb),
        .s_axi_wvalid  (ipt_wvalid), .s_axi_wready (ipt_wready),
        .s_axi_bresp   (ipt_bresp),  .s_axi_bvalid (ipt_bvalid),
        .s_axi_bready  (ipt_bready),
        .s_axi_araddr  (ipt_araddr[11:0]), .s_axi_arvalid (ipt_arvalid),
        .s_axi_arready (ipt_arready),
        .s_axi_rdata   (ipt_rdata),  .s_axi_rresp  (ipt_rresp),
        .s_axi_rvalid  (ipt_rvalid), .s_axi_rready (ipt_rready),
        .mclk (mclk), .frame_i (in_patch_swap),
        .coef_addr (in_patch_addr), .coef_data (in_patch_data)
    );

    patch_regs_axil #(.N (N), .P (P), .DIR (1), .ADDR_WIDTH (12), .RESET_TABLE (PATCH_NONE))
    u_outpatch_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (opt_awaddr[11:0]), .s_axi_awvalid (opt_awvalid),
        .s_axi_awready (opt_awready),
        .s_axi_wdata   (opt_wdata),  .s_axi_wstrb  (opt_wstrb),
        .s_axi_wvalid  (opt_wvalid), .s_axi_wready (opt_wready),
        .s_axi_bresp   (opt_bresp),  .s_axi_bvalid (opt_bvalid),
        .s_axi_bready  (opt_bready),
        .s_axi_araddr  (opt_araddr[11:0]), .s_axi_arvalid (opt_arvalid),
        .s_axi_arready (opt_arready),
        .s_axi_rdata   (opt_rdata),  .s_axi_rresp  (opt_rresp),
        .s_axi_rvalid  (opt_rvalid), .s_axi_rready (opt_rready),
        .mclk (mclk), .frame_i (out_patch_swap),
        .coef_addr (out_patch_addr), .coef_data (out_patch_data)
    );

    // LF8: the insert router's tables (one window, one COMMIT; reset: every
    // channel dry, every slot silent) ...
    insert_router_regs_axil #(.N_I (N), .N_B (N_BUS), .N_O (N), .K (INS_K), .S (SLOTS),
                              .NP (NPOOL), .KEYED (KEYED_POOLS), .ADDR_WIDTH (12))
    u_insert_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (irt_awaddr[11:0]), .s_axi_awvalid (irt_awvalid),
        .s_axi_awready (irt_awready),
        .s_axi_wdata   (irt_wdata),  .s_axi_wstrb  (irt_wstrb),
        .s_axi_wvalid  (irt_wvalid), .s_axi_wready (irt_wready),
        .s_axi_bresp   (irt_bresp),  .s_axi_bvalid (irt_bvalid),
        .s_axi_bready  (irt_bready),
        .s_axi_araddr  (irt_araddr[11:0]), .s_axi_arvalid (irt_arvalid),
        .s_axi_arready (irt_arready),
        .s_axi_rdata   (irt_rdata),  .s_axi_rresp  (irt_rresp),
        .s_axi_rvalid  (irt_rvalid), .s_axi_rready (irt_rready),
        .mclk (mclk), .frame_i (tab_swap),
        .tab_addr (tab_addr), .tab_data (tab_data)
    );

    // ... and the gain pool's 32 gains (reset: unity, the identity)
    lib_template_regs_axil #(.N (SLOTS), .GAIN_WIDTH (GW), .GAIN_FRAC (GF), .ADDR_WIDTH (12),
                             .RESET_GAINS (POOL_GAINS))
    u_gpool_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (gpl_awaddr[11:0]), .s_axi_awvalid (gpl_awvalid),
        .s_axi_awready (gpl_awready),
        .s_axi_wdata   (gpl_wdata),  .s_axi_wstrb  (gpl_wstrb),
        .s_axi_wvalid  (gpl_wvalid), .s_axi_wready (gpl_wready),
        .s_axi_bresp   (gpl_bresp),  .s_axi_bvalid (gpl_bvalid),
        .s_axi_bready  (gpl_bready),
        .s_axi_araddr  (gpl_araddr[11:0]), .s_axi_arvalid (gpl_arvalid),
        .s_axi_arready (gpl_arready),
        .s_axi_rdata   (gpl_rdata),  .s_axi_rresp  (gpl_rresp),
        .s_axi_rvalid  (gpl_rvalid), .s_axi_rready (gpl_rready),
        .mclk (mclk), .frame_i (gp_swap),
        .coef_addr (gp_bk_addr), .coef_data (gp_bk_data)
    );

    // ... and the EQ's 1,536 coefficients (reset: every section flat), two
    // read ports on one bank
    lib_svf_eq_regs_axil #(.S (SLOTS), .B (EQ_B), .ADDR_WIDTH (13))
    u_eqpool_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (eqp_awaddr[12:0]), .s_axi_awvalid (eqp_awvalid),
        .s_axi_awready (eqp_awready),
        .s_axi_wdata   (eqp_wdata),  .s_axi_wstrb  (eqp_wstrb),
        .s_axi_wvalid  (eqp_wvalid), .s_axi_wready (eqp_wready),
        .s_axi_bresp   (eqp_bresp),  .s_axi_bvalid (eqp_bvalid),
        .s_axi_bready  (eqp_bready),
        .s_axi_araddr  (eqp_araddr[12:0]), .s_axi_arvalid (eqp_arvalid),
        .s_axi_arready (eqp_arready),
        .s_axi_rdata   (eqp_rdata),  .s_axi_rresp  (eqp_rresp),
        .s_axi_rvalid  (eqp_rvalid), .s_axi_rready (eqp_rready),
        .mclk (mclk), .frame_i (eq_swap),
        .coef_addr (eq_addr), .coef_data (eq_bk_data)
    );

    // ... and the dynamics' 704 words (two entries a slot; reset: all zero,
    // every slot the identity), one read port ...
    lib_dynamics_regs_axil #(.S (SLOTS), .ADDR_WIDTH (12))
    u_dynpool_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (dyp_awaddr[11:0]), .s_axi_awvalid (dyp_awvalid),
        .s_axi_awready (dyp_awready),
        .s_axi_wdata   (dyp_wdata),  .s_axi_wstrb  (dyp_wstrb),
        .s_axi_wvalid  (dyp_wvalid), .s_axi_wready (dyp_wready),
        .s_axi_bresp   (dyp_bresp),  .s_axi_bvalid (dyp_bvalid),
        .s_axi_bready  (dyp_bready),
        .s_axi_araddr  (dyp_araddr[11:0]), .s_axi_arvalid (dyp_arvalid),
        .s_axi_arready (dyp_arready),
        .s_axi_rdata   (dyp_rdata),  .s_axi_rresp  (dyp_rresp),
        .s_axi_rvalid  (dyp_rvalid), .s_axi_rready (dyp_rready),
        .mclk (mclk), .frame_i (dy_swap),
        .coef_addr (dy_bk_addr), .coef_data (dy_bk_data)
    );

    // ... and its gain-reduction meters: the block's meter stream (each
    // slot's reduction, log2 units, 16 fraction bits, >= 0) into a peak
    // meter as it is, whose largest-since-SNAP is the deepest reduction of
    // the meter's period. TAP 3 in CONFIG: "dynamics reduction".
    peak_regs_axil #(.N (SLOTS), .TAP (3), .SW (SW), .ADDR_WIDTH (12)) u_dynmtr_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (dym_awaddr[11:0]), .s_axi_awvalid (dym_awvalid),
        .s_axi_awready (dym_awready),
        .s_axi_wdata   (dym_wdata),  .s_axi_wstrb  (dym_wstrb),
        .s_axi_wvalid  (dym_wvalid), .s_axi_wready (dym_wready),
        .s_axi_bresp   (dym_bresp),  .s_axi_bvalid (dym_bvalid),
        .s_axi_bready  (dym_bready),
        .s_axi_araddr  (dym_araddr[11:0]), .s_axi_arvalid (dym_arvalid),
        .s_axi_arready (dym_arready),
        .s_axi_rdata   (dym_rdata),  .s_axi_rresp  (dym_rresp),
        .s_axi_rvalid  (dym_rvalid), .s_axi_rready (dym_rready),
        .mclk (mclk), .frame_i (dy_mtr_v && dy_mtr_c == SLW'(SLOTS - 1)),
        .s_valid (dy_mtr_v), .s_ch (dy_mtr_c), .s_data (dy_mtr_d)
    );

    // ----- the timecode display (2026-11-18): reads io_in, drives no audio -----
    timecode_regs_axil #(.P (P), .SW (SW), .ADDR_WIDTH (12)) u_timecode_regs (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (tcd_awaddr[11:0]), .s_axi_awvalid (tcd_awvalid),
        .s_axi_awready (tcd_awready),
        .s_axi_wdata   (tcd_wdata),  .s_axi_wstrb  (tcd_wstrb),
        .s_axi_wvalid  (tcd_wvalid), .s_axi_wready (tcd_wready),
        .s_axi_bresp   (tcd_bresp),  .s_axi_bvalid (tcd_bvalid),
        .s_axi_bready  (tcd_bready),
        .s_axi_araddr  (tcd_araddr[11:0]), .s_axi_arvalid (tcd_arvalid),
        .s_axi_arready (tcd_arready),
        .s_axi_rdata   (tcd_rdata),  .s_axi_rresp  (tcd_rresp),
        .s_axi_rvalid  (tcd_rvalid), .s_axi_rready (tcd_rready),
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame), .in_flat (io_in)
    );

`ifdef INCLUDE_LINK
    // ----- Front door: PS<->PL link (PL half) -----
    // Same frame strobe as the matrix; the link's only clock crossing is
    // inside (async_fifo, scoped XDC). aresetn and rst_n are both asserted
    // from configuration until the PS releases pl_resetn0 and the MMCM locks.
    logic [31:0] lk_frames_rx, lk_frames_tx, lk_underruns, lk_starved;
    logic [31:0] lk_overruns, lk_tid_errors;
    logic [15:0] lk_rx_fill;
    logic        lk_rx_running;

    localparam int LINK_FIFO_FRAMES = 8;

    pcm_link #(.N_CH (N_LINK), .SW (SW), .FIFO_FRAMES (LINK_FIFO_FRAMES)) u_link (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axis_tdata (mm2s_tdata), .s_axis_tid (mm2s_tid),
        .s_axis_tvalid (mm2s_tvalid), .s_axis_tready (mm2s_tready),
        .m_axis_tdata (s2mm_tdata), .m_axis_tid (s2mm_tid),
        .m_axis_tvalid (s2mm_tvalid), .m_axis_tready (s2mm_tready),
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame),
        .rx_flat (link_rx), .rx_valid (), .tx_flat (link_tx),
        .frames_rx (lk_frames_rx), .frames_tx (lk_frames_tx),
        .underruns (lk_underruns), .starved (lk_starved),
        .overruns (lk_overruns), .tid_errors (lk_tid_errors),
        .rx_fill (lk_rx_fill), .rx_running (lk_rx_running)
    );

    // ----- Control plane: the link's status window (0x8000_1000) -----
    pcm_link_stat_regs #(
        .N_CH_RX (N_LINK), .N_CH_TX (N_LINK),
        .FIFO_WORDS (LINK_FIFO_FRAMES * 8), .ADDR_WIDTH (12)
    ) u_link_stat (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (stat_awaddr[11:0]), .s_axi_awvalid (stat_awvalid),
        .s_axi_awready (stat_awready),
        .s_axi_wdata   (stat_wdata),  .s_axi_wstrb  (stat_wstrb),
        .s_axi_wvalid  (stat_wvalid), .s_axi_wready (stat_wready),
        .s_axi_bresp   (stat_bresp),  .s_axi_bvalid (stat_bvalid),
        .s_axi_bready  (stat_bready),
        .s_axi_araddr  (stat_araddr[11:0]), .s_axi_arvalid (stat_arvalid),
        .s_axi_arready (stat_arready),
        .s_axi_rdata   (stat_rdata),  .s_axi_rresp  (stat_rresp),
        .s_axi_rvalid  (stat_rvalid), .s_axi_rready (stat_rready),
        .mclk (mclk), .mrst_n (rst_n), .frame_i (frame),
        .frames_rx (lk_frames_rx), .frames_tx (lk_frames_tx),
        .underruns (lk_underruns), .starved (lk_starved),
        .overruns (lk_overruns), .tid_errors (lk_tid_errors),
        .rx_fill (lk_rx_fill), .rx_running (lk_rx_running)
    );
`else
    assign link_rx = '0;
`endif

`ifdef INCLUDE_LINK2
    // ----- Front door: PS<->PL link #2 (Phase 9, P9.5, decision L1) -----
    // A second instance of link #1, nothing changed: its own formatter in the
    // BD (0x8011_0000, driver-owned; ALSA card FPGAmixerLink2), the same
    // frame strobe, and its own status window at 0x8000_4000. Nothing in it
    // is AVB-specific: the AVB half lives in Linux (P9.6/P9.7).
    logic [31:0] lk2_frames_rx, lk2_frames_tx, lk2_underruns, lk2_starved;
    logic [31:0] lk2_overruns, lk2_tid_errors;
    logic [15:0] lk2_rx_fill;
    logic        lk2_rx_running;

    pcm_link #(.N_CH (N_LINK2), .SW (SW), .FIFO_FRAMES (LINK_FIFO_FRAMES)) u_link2 (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axis_tdata (mm2s2_tdata), .s_axis_tid (mm2s2_tid),
        .s_axis_tvalid (mm2s2_tvalid), .s_axis_tready (mm2s2_tready),
        .m_axis_tdata (s2mm2_tdata), .m_axis_tid (s2mm2_tid),
        .m_axis_tvalid (s2mm2_tvalid), .m_axis_tready (s2mm2_tready),
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame),
        .rx_flat (link2_rx), .rx_valid (), .tx_flat (link2_tx),
        .frames_rx (lk2_frames_rx), .frames_tx (lk2_frames_tx),
        .underruns (lk2_underruns), .starved (lk2_starved),
        .overruns (lk2_overruns), .tid_errors (lk2_tid_errors),
        .rx_fill (lk2_rx_fill), .rx_running (lk2_rx_running)
    );

    // ----- Control plane: link #2's status window (0x8000_4000) -----
    pcm_link_stat_regs #(
        .N_CH_RX (N_LINK2), .N_CH_TX (N_LINK2),
        .FIFO_WORDS (LINK_FIFO_FRAMES * 8), .ADDR_WIDTH (12)
    ) u_link2_stat (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (stat2_awaddr[11:0]), .s_axi_awvalid (stat2_awvalid),
        .s_axi_awready (stat2_awready),
        .s_axi_wdata   (stat2_wdata),  .s_axi_wstrb  (stat2_wstrb),
        .s_axi_wvalid  (stat2_wvalid), .s_axi_wready (stat2_wready),
        .s_axi_bresp   (stat2_bresp),  .s_axi_bvalid (stat2_bvalid),
        .s_axi_bready  (stat2_bready),
        .s_axi_araddr  (stat2_araddr[11:0]), .s_axi_arvalid (stat2_arvalid),
        .s_axi_arready (stat2_arready),
        .s_axi_rdata   (stat2_rdata),  .s_axi_rresp  (stat2_rresp),
        .s_axi_rvalid  (stat2_rvalid), .s_axi_rready (stat2_rready),
        .mclk (mclk), .mrst_n (rst_n), .frame_i (frame),
        .frames_rx (lk2_frames_rx), .frames_tx (lk2_frames_tx),
        .underruns (lk2_underruns), .starved (lk2_starved),
        .overruns (lk2_overruns), .tid_errors (lk2_tid_errors),
        .rx_fill (lk2_rx_fill), .rx_running (lk2_rx_running)
    );
`else
    assign link2_rx = '0;
`endif

`ifdef INCLUDE_LINK3
    // ----- Front door: PS<->PL link #3 (Phase 11) -----
    // A third instance of link #1, nothing changed: its own formatter in the
    // BD (0x8012_0000, driver-owned; ALSA card FPGAmixerLink3), the same frame
    // strobe, its own status window at 0x8000_C000. Nothing in it is
    // USB-specific: the USB-host half lives in Linux (fpgamixer-usbhost).
    // Only its channels 0..N_HOST-1 are core channels (the channel map above).
    logic [31:0] lk3_frames_rx, lk3_frames_tx, lk3_underruns, lk3_starved;
    logic [31:0] lk3_overruns, lk3_tid_errors;
    logic [15:0] lk3_rx_fill;
    logic        lk3_rx_running;

    pcm_link #(.N_CH (N_LINK3), .SW (SW), .FIFO_FRAMES (LINK_FIFO_FRAMES)) u_link3 (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axis_tdata (mm2s3_tdata), .s_axis_tid (mm2s3_tid),
        .s_axis_tvalid (mm2s3_tvalid), .s_axis_tready (mm2s3_tready),
        .m_axis_tdata (s2mm3_tdata), .m_axis_tid (s2mm3_tid),
        .m_axis_tvalid (s2mm3_tvalid), .m_axis_tready (s2mm3_tready),
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame),
        .rx_flat (link3_rx), .rx_valid (), .tx_flat (link3_tx),
        .frames_rx (lk3_frames_rx), .frames_tx (lk3_frames_tx),
        .underruns (lk3_underruns), .starved (lk3_starved),
        .overruns (lk3_overruns), .tid_errors (lk3_tid_errors),
        .rx_fill (lk3_rx_fill), .rx_running (lk3_rx_running)
    );

    // ----- Control plane: link #3's status window (0x8000_C000) -----
    pcm_link_stat_regs #(
        .N_CH_RX (N_LINK3), .N_CH_TX (N_LINK3),
        .FIFO_WORDS (LINK_FIFO_FRAMES * 8), .ADDR_WIDTH (12)
    ) u_link3_stat (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (stat3_awaddr[11:0]), .s_axi_awvalid (stat3_awvalid),
        .s_axi_awready (stat3_awready),
        .s_axi_wdata   (stat3_wdata),  .s_axi_wstrb  (stat3_wstrb),
        .s_axi_wvalid  (stat3_wvalid), .s_axi_wready (stat3_wready),
        .s_axi_bresp   (stat3_bresp),  .s_axi_bvalid (stat3_bvalid),
        .s_axi_bready  (stat3_bready),
        .s_axi_araddr  (stat3_araddr[11:0]), .s_axi_arvalid (stat3_arvalid),
        .s_axi_arready (stat3_arready),
        .s_axi_rdata   (stat3_rdata),  .s_axi_rresp  (stat3_rresp),
        .s_axi_rvalid  (stat3_rvalid), .s_axi_rready (stat3_rready),
        .mclk (mclk), .mrst_n (rst_n), .frame_i (frame),
        .frames_rx (lk3_frames_rx), .frames_tx (lk3_frames_tx),
        .underruns (lk3_underruns), .starved (lk3_starved),
        .overruns (lk3_overruns), .tid_errors (lk3_tid_errors),
        .rx_fill (lk3_rx_fill), .rx_running (lk3_rx_running)
    );
`else
    assign link3_rx = '0;
`endif

`ifdef INCLUDE_MCLK
    // ----- Platform: media-clock meter (Phase 9, P9.3) -----
    // 1PPS on the gPTP second = the inverse of tsu_timer_cnt[45], the ns
    // field's MSB (UG1085 v2.5 p. 1061). It comes from the board's own PHC,
    // so it is the gPTP second whichever gPTP role the board has.
    logic [31:0] mc_pps_count, mc_cyc_last, mc_cyc_prev, mc_frames_last;
    logic [31:0] mc_implausible, mc_cyc_now;
    logic [15:0] mc_phase_last;

    media_clock_meter #(.NOMINAL (12_288_000)) u_mclk_meter (
        .mclk (mclk), .rst_n (rst_n),
        .pps_async (~tsu_timer_cnt[45]),
        .frame_i (frame),
        .pps_count (mc_pps_count), .cyc_last (mc_cyc_last), .cyc_prev (mc_cyc_prev),
        .frames_last (mc_frames_last), .phase_last (mc_phase_last),
        .implausible (mc_implausible), .cyc_now (mc_cyc_now)
    );

    media_clock_stat_regs #(.NOMINAL (12_288_000), .ADDR_WIDTH (12)) u_mclk_stat (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (mc_awaddr[11:0]), .s_axi_awvalid (mc_awvalid),
        .s_axi_awready (mc_awready),
        .s_axi_wdata   (mc_wdata),  .s_axi_wstrb  (mc_wstrb),
        .s_axi_wvalid  (mc_wvalid), .s_axi_wready (mc_wready),
        .s_axi_bresp   (mc_bresp),  .s_axi_bvalid (mc_bvalid),
        .s_axi_bready  (mc_bready),
        .s_axi_araddr  (mc_araddr[11:0]), .s_axi_arvalid (mc_arvalid),
        .s_axi_arready (mc_arready),
        .s_axi_rdata   (mc_rdata),  .s_axi_rresp  (mc_rresp),
        .s_axi_rvalid  (mc_rvalid), .s_axi_rready (mc_rready),
        .mclk (mclk), .mrst_n (rst_n), .frame_i (frame),
        .pps_count (mc_pps_count), .cyc_last (mc_cyc_last), .cyc_prev (mc_cyc_prev),
        .frames_last (mc_frames_last), .phase_last (mc_phase_last),
        .implausible (mc_implausible), .cyc_now (mc_cyc_now)
    );

    // ----- Platform: media-clock steering (Phase 9, P9.4b) -----
    // A rate from Linux (the loop, decision S3) -> MMCM fine phase steps on
    // pl_clk0 (PSCLK, decision S1). The window and the steerer share that
    // clock, so there is no crossing but LOCKED (synchronized inside).
    logic [31:0] ms_rate, ms_steps_inc, ms_steps_dec, ms_dropped;
    logic        ms_busy, ms_locked;

    assign ps_clk = ctrl_aclk;

    media_clock_steer u_mclk_steer (
        .psclk (ctrl_aclk), .rst_n (ctrl_aresetn),
        .rate (ms_rate), .mmcm_locked (mmcm_locked),
        .psen (ps_en), .psincdec (ps_incdec), .psdone (ps_done),
        .steps_inc (ms_steps_inc), .steps_dec (ms_steps_dec),
        .dropped (ms_dropped), .busy (ms_busy), .locked (ms_locked)
    );

    media_clock_ctrl_regs #(
        .PSCLK_HZ (100_000_000), .VCO_HZ (1_450_000_000), .PS_DIV (56),
        .ADDR_WIDTH (12)
    ) u_mclk_ctrl (
        .aclk (ctrl_aclk), .aresetn (ctrl_aresetn),
        .s_axi_awaddr  (ms_awaddr[11:0]), .s_axi_awvalid (ms_awvalid),
        .s_axi_awready (ms_awready),
        .s_axi_wdata   (ms_wdata),  .s_axi_wstrb  (ms_wstrb),
        .s_axi_wvalid  (ms_wvalid), .s_axi_wready (ms_wready),
        .s_axi_bresp   (ms_bresp),  .s_axi_bvalid (ms_bvalid),
        .s_axi_bready  (ms_bready),
        .s_axi_araddr  (ms_araddr[11:0]), .s_axi_arvalid (ms_arvalid),
        .s_axi_arready (ms_arready),
        .s_axi_rdata   (ms_rdata),  .s_axi_rresp  (ms_rresp),
        .s_axi_rvalid  (ms_rvalid), .s_axi_rready (ms_rready),
        .rate (ms_rate),
        .steps_inc (ms_steps_inc), .steps_dec (ms_steps_dec),
        .dropped (ms_dropped), .busy (ms_busy), .locked (ms_locked)
    );
`endif
`else
    coef_flat_reader #(.W (GW), .N_ROWS (N_BUS), .ROW_LEN (N), .LANES (L1)) u_in_mx_gains (
        .mclk (mclk), .frame_i (in_mx_swap), .coefs_flat (IN_MX_GAINS),
        .rd_addr (in_mx_bk_addr), .rd_data (in_mx_bk_data)
    );
    // Without the PS the bus matrix and the three level stages also read
    // their reset banks (identity, unity).
    coef_flat_reader #(.W (GW), .N_ROWS (N), .ROW_LEN (N_BUS), .LANES (L2)) u_bus_mx_gains (
        .mclk (mclk), .frame_i (bus_mx_swap), .coefs_flat (BUS_MX_GAINS),
        .rd_addr (bus_mx_bk_addr), .rd_data (bus_mx_bk_data)
    );
    coef_flat_reader #(.W (GW), .N_ROWS (N), .ROW_LEN (1), .LANES (1)) u_in_lvl_gains (
        .mclk (mclk), .frame_i (in_lvl_swap), .coefs_flat (LEVEL_GAINS),
        .rd_addr (in_lvl_bk_addr), .rd_data (in_lvl_bk_data)
    );
    coef_flat_reader #(.W (GW), .N_ROWS (N_BUS), .ROW_LEN (1), .LANES (1)) u_bus_lvl_gains (
        .mclk (mclk), .frame_i (bus_lvl_swap), .coefs_flat (LEVEL_GAINS),
        .rd_addr (bus_lvl_bk_addr), .rd_data (bus_lvl_bk_data)
    );
    coef_flat_reader #(.W (GW), .N_ROWS (N), .ROW_LEN (1), .LANES (1)) u_out_lvl_gains (
        .mclk (mclk), .frame_i (out_lvl_swap), .coefs_flat (LEVEL_GAINS),
        .rd_addr (out_lvl_bk_addr), .rd_data (out_lvl_bk_data)
    );
    // ... and the identity patch (nothing could ever patch these builds)
    coef_flat_reader #(.W (PW), .N_ROWS (N), .ROW_LEN (1), .LANES (1)) u_in_patch (
        .mclk (mclk), .frame_i (in_patch_swap), .coefs_flat (PATCH_IDENTITY),
        .rd_addr (in_patch_addr), .rd_data (in_patch_data)
    );
    coef_flat_reader #(.W (PW), .N_ROWS (N), .ROW_LEN (1), .LANES (1)) u_out_patch (
        .mclk (mclk), .frame_i (out_patch_swap), .coefs_flat (PATCH_IDENTITY),
        .rd_addr (out_patch_addr), .rd_data (out_patch_data)
    );
    // ... no inserts (every channel dry), and the gain pool at identity
    assign tab_data = '0;
    coef_flat_reader #(.W (GW), .N_ROWS (SLOTS), .ROW_LEN (1), .LANES (1)) u_gpool_gains (
        .mclk (mclk), .frame_i (gp_swap), .coefs_flat (POOL_GAINS),
        .rd_addr (gp_bk_addr), .rd_data (gp_bk_data)
    );
    // ... and the EQ flat, one reader per lane
    for (genvar l = 0; l < 2; l++) begin : g_eq_flat
        coef_flat_reader #(.W (EQ_CW), .N_ROWS (EQ_NCOEF), .ROW_LEN (1), .LANES (EQ_NC)) u_eq_flat (
            .mclk (mclk), .frame_i (eq_swap), .coefs_flat (eq_flat_bank()),
            .rd_addr (eq_addr[l*EQ_CAW +: EQ_CAW]), .rd_data (eq_bk_data[l*EQ_NC*EQ_CW +: EQ_NC*EQ_CW])
        );
    end
    // ... and the dynamics at identity (all-zero words)
    assign dy_bk_data = '0;
    assign link_rx  = '0;
    assign link2_rx = '0;
    assign link3_rx = '0;
`endif

    // ----- click-free coefficients (LF2/LF3): bank -> coef_smooth -> core -----
    coef_smooth #(.W (GW), .DEPTH (N), .LANES (1), .K (SMOOTH_K)) u_sm_in_lvl (
        .mclk (mclk), .rd_addr (in_lvl_addr), .rd_en (in_lvl_rd), .rd_data (in_lvl_data),
        .bk_addr (in_lvl_bk_addr), .bk_data (in_lvl_bk_data));
    coef_smooth #(.W (GW), .DEPTH (pcm_matrix_pkg::matrix_passes(N_BUS, L1) * N), .LANES (L1),
                  .K (SMOOTH_K)) u_sm_in_mx (
        .mclk (mclk), .rd_addr (in_mx_addr), .rd_en (in_mx_rd), .rd_data (in_mx_data),
        .bk_addr (in_mx_bk_addr), .bk_data (in_mx_bk_data));
    coef_smooth #(.W (GW), .DEPTH (N_BUS), .LANES (1), .K (SMOOTH_K)) u_sm_bus_lvl (
        .mclk (mclk), .rd_addr (bus_lvl_addr), .rd_en (bus_lvl_rd), .rd_data (bus_lvl_data),
        .bk_addr (bus_lvl_bk_addr), .bk_data (bus_lvl_bk_data));
    coef_smooth #(.W (GW), .DEPTH (pcm_matrix_pkg::matrix_passes(N, L2) * N_BUS), .LANES (L2),
                  .K (SMOOTH_K)) u_sm_bus_mx (
        .mclk (mclk), .rd_addr (bus_mx_addr), .rd_en (bus_mx_rd), .rd_data (bus_mx_data),
        .bk_addr (bus_mx_bk_addr), .bk_data (bus_mx_bk_data));
    coef_smooth #(.W (GW), .DEPTH (N), .LANES (1), .K (SMOOTH_K)) u_sm_out_lvl (
        .mclk (mclk), .rd_addr (out_lvl_addr), .rd_en (out_lvl_rd), .rd_data (out_lvl_data),
        .bk_addr (out_lvl_bk_addr), .bk_data (out_lvl_bk_data));

    // ----- inserts (LF8): the router, off the core's insert ports, and its pools -----
    insert_router #(
        .N_I (N), .N_B (N_BUS), .N_O (N), .SW (SW), .K (INS_K), .S (SLOTS), .NP (NPOOL),
        .KEYED (KEYED_POOLS), .POOL_LAT (POOL_LAT),
        .SEND_LAST_I (mixer_core_pkg::ins_in_send_last(N)),
        .SEND_LAST_B (mixer_core_pkg::ins_bus_send_last(N, N_BUS, L1)),
        .SEND_LAST_O (mixer_core_pkg::ins_out_send_last(N, N_BUS, N, L1, L2))
    ) u_router (
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame),
        .in_send_valid  (ins_in_sv),  .in_send_ch  (ins_in_sc),  .in_send_data  (ins_in_sd),
        .in_ret_valid   (ins_in_rv),  .in_ret_ch   (ins_in_rc),  .in_ret_data   (ins_in_rd),
        .bus_send_valid (ins_bus_sv), .bus_send_ch (ins_bus_sc), .bus_send_data (ins_bus_sd),
        .bus_ret_valid  (ins_bus_rv), .bus_ret_ch  (ins_bus_rc), .bus_ret_data  (ins_bus_rd),
        .out_send_valid (ins_out_sv), .out_send_ch (ins_out_sc), .out_send_data (ins_out_sd),
        .out_ret_valid  (ins_out_rv), .out_ret_ch  (ins_out_rc), .out_ret_data  (ins_out_rd),
        .pool_in_valid  (pool_in_v),  .pool_in_ch  (pool_in_c),  .pool_in_data  (pool_in_d),
        .pool_out_valid (pool_out_v), .pool_out_ch (pool_out_c), .pool_out_data (pool_out_d),
        .pool_key_data  (pool_key_d),
        .tab_swap (tab_swap), .tab_addr (tab_addr), .tab_data (tab_data),
        .err_o ()
    );

    // pool 0: gain, one per slot (the template block as it is)
    lib_template #(.N (SLOTS), .SW (SW), .GW (GW), .GF (GF)) u_pool_gain (
        .mclk (mclk), .rst_n (rst_n),
        .in_valid (pool_in_v[POOL_GAIN]), .in_ch (pool_in_c[POOL_GAIN*SLW +: SLW]),
        .in_data (pool_in_d[POOL_GAIN*SW +: SW]),
        .coef_addr (gp_addr), .coef_rd (gp_rd), .coef_swap (gp_swap), .coef_data (gp_data),
        .out_valid (pool_out_v[POOL_GAIN]), .out_ch (pool_out_c[POOL_GAIN*SLW +: SLW]),
        .out_data (pool_out_d[POOL_GAIN*SW +: SW])
    );
    coef_smooth #(.W (GW), .DEPTH (SLOTS), .LANES (1), .K (SMOOTH_K)) u_sm_gpool (
        .mclk (mclk), .rd_addr (gp_addr), .rd_en (gp_rd), .rd_data (gp_data),
        .bk_addr (gp_bk_addr), .bk_data (gp_bk_data));

    // pool 1: the parametric EQ (lib_svf_eq; docs/eq_proposal_2026-11-17.md),
    // its two lanes' coefficients smoothed (the a form glides safely, step A)
    logic [2*EQ_CAW-1:0] eq_blk_addr;
    lib_svf_eq #(.S (SLOTS), .B (EQ_B)) u_pool_eq (
        .mclk (mclk), .rst_n (rst_n),
        .in_valid (pool_in_v[POOL_EQ]), .in_ch (pool_in_c[POOL_EQ*SLW +: SLW]),
        .in_data (pool_in_d[POOL_EQ*SW +: SW]),
        .coef_addr (eq_blk_addr), .coef_rd (eq_rd), .coef_swap (eq_swap), .coef_data (eq_data),
        .out_valid (pool_out_v[POOL_EQ]), .out_ch (pool_out_c[POOL_EQ*SLW +: SLW]),
        .out_data (pool_out_d[POOL_EQ*SW +: SW]),
        .err_o (eq_err)
    );
    for (genvar l = 0; l < 2; l++) begin : g_sm_eq
        coef_smooth #(.W (EQ_CW), .DEPTH (SLOTS * EQ_B), .LANES (EQ_NC), .K (SMOOTH_K)) u_sm_eq (
            .mclk (mclk), .rd_addr (eq_blk_addr[l*EQ_CAW +: EQ_CAW]), .rd_en (eq_rd[l]),
            .rd_data (eq_data[l*EQ_NC*EQ_CW +: EQ_NC*EQ_CW]),
            .bk_addr (eq_addr[l*EQ_CAW +: EQ_CAW]), .bk_data (eq_bk_data[l*EQ_NC*EQ_CW +: EQ_NC*EQ_CW]));
    end

    // pool 2: dynamics (lib_dynamics; docs/dynamics_proposal_2026-11-22.md),
    // keyed: its key stream comes from the router's KEY table. Its words are
    // smoothed except the lanes that must jump (NOSMOOTH_LANES: the control
    // word, the alphas, the hold, the key filter's).
    lib_dynamics #(.S (SLOTS)) u_pool_dyn (
        .mclk (mclk), .rst_n (rst_n),
        .in_valid (pool_in_v[POOL_DYN]), .in_ch (pool_in_c[POOL_DYN*SLW +: SLW]),
        .in_data (pool_in_d[POOL_DYN*SW +: SW]), .key_data (pool_key_d[POOL_DYN*SW +: SW]),
        .coef_addr (dy_addr), .coef_rd (dy_rd), .coef_swap (dy_swap), .coef_data (dy_data),
        .out_valid (pool_out_v[POOL_DYN]), .out_ch (pool_out_c[POOL_DYN*SLW +: SLW]),
        .out_data (pool_out_d[POOL_DYN*SW +: SW]),
        .mtr_valid (dy_mtr_v), .mtr_ch (dy_mtr_c), .mtr_data (dy_mtr_d),
        .err_o (dy_err)
    );
    coef_smooth #(.W (DY_CW), .DEPTH (2 * SLOTS), .LANES (DY_NL), .K (SMOOTH_K),
                  .NOSMOOTH (lib_dynamics_pkg::NOSMOOTH_LANES)) u_sm_dyn (
        .mclk (mclk), .rd_addr (dy_addr), .rd_en (dy_rd), .rd_data (dy_data),
        .bk_addr (dy_bk_addr), .bk_data (dy_bk_data));

    // ----- PCM core -----
    // mixer_core (Phase 12): input levels -> input matrix -> bus levels ->
    // bus matrix -> output levels; since Phase 15 between the input and
    // output patch (I/O ports <-> channels). io_out updates D cycles after
    // the strobe (241 at 20 -> 20 -> 20 on 4 + 5 lanes since LF8, its three
    // insert stages; 251 on 4 + 4 before; 249 before the patch, the single
    // matrix 227), before the links take their frame (the next
    // strobe, edge 256: D_MAX = 255): the same latency in frames as the
    // parallel matrix had. Since LF1 the chain may span frames (only when
    // nothing fits one: the lane chooser is latency first); the links then
    // take io_out on the first strobe after it updates.
    mixer_core #(
        .N_IN (N), .N_BUS (N_BUS), .N_OUT (N), .P_IN (P), .P_OUT (P),
        .SW (SW), .GW (GW), .GF (GF), .L1 (L1), .L2 (L2)
    ) u_core (
        .mclk (mclk), .rst_n (rst_n),
        .frame_i (frame),
        .in_flat  (io_in),
        .out_flat (io_out),
        .valid_o  (),
        .err_o    (),
        .in_patch_swap (in_patch_swap), .in_lvl_swap  (in_lvl_swap),  .in_mx_swap   (in_mx_swap),
        .bus_lvl_swap  (bus_lvl_swap),  .bus_mx_swap  (bus_mx_swap),  .out_lvl_swap (out_lvl_swap),
        .out_patch_swap (out_patch_swap),
        .in_lvl_rd (in_lvl_rd), .in_mx_rd (in_mx_rd), .bus_lvl_rd (bus_lvl_rd),
        .bus_mx_rd (bus_mx_rd), .out_lvl_rd (out_lvl_rd),
        .in_patch_addr  (in_patch_addr),  .in_patch_data  (in_patch_data),
        .out_patch_addr (out_patch_addr), .out_patch_data (out_patch_data),
        .in_lvl_addr  (in_lvl_addr),  .in_lvl_data  (in_lvl_data),
        .in_mx_addr   (in_mx_addr),   .in_mx_data   (in_mx_data),
        .bus_lvl_addr (bus_lvl_addr), .bus_lvl_data (bus_lvl_data),
        .bus_mx_addr  (bus_mx_addr),  .bus_mx_data  (bus_mx_data),
        .out_lvl_addr (out_lvl_addr), .out_lvl_data (out_lvl_data),
        .tap_in_valid  (tap_in_valid),  .tap_in_ch  (tap_in_ch),  .tap_in_data  (tap_in_data),
        .tap_bus_valid (tap_bus_valid), .tap_bus_ch (tap_bus_ch), .tap_bus_data (tap_bus_data),
        .tap_out_valid (tap_out_valid), .tap_out_ch (tap_out_ch), .tap_out_data (tap_out_data),
        .ins_in_send_valid  (ins_in_sv),  .ins_in_send_ch  (ins_in_sc),  .ins_in_send_data  (ins_in_sd),
        .ins_in_ret_valid   (ins_in_rv),  .ins_in_ret_ch   (ins_in_rc),  .ins_in_ret_data   (ins_in_rd),
        .ins_bus_send_valid (ins_bus_sv), .ins_bus_send_ch (ins_bus_sc), .ins_bus_send_data (ins_bus_sd),
        .ins_bus_ret_valid  (ins_bus_rv), .ins_bus_ret_ch  (ins_bus_rc), .ins_bus_ret_data  (ins_bus_rd),
        .ins_out_send_valid (ins_out_sv), .ins_out_send_ch (ins_out_sc), .ins_out_send_data (ins_out_sd),
        .ins_out_ret_valid  (ins_out_rv), .ins_out_ret_ch  (ins_out_rc), .ins_out_ret_data  (ins_out_rd)
    );

endmodule
