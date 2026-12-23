// -----------------------------------------------------------------------------
// tb_top_windows.sv
//
// Phase 12 step 3: the platform layer's register-window wiring, in the real
// fpgamixer_top compiled as a PS build (INCLUDE_PS; no links, no media clock,
// as phase5), with the block design replaced by ps_sys_wrapper_stub (an
// AXI4-Lite master BFM per window) and the MMCM by clk_wiz_audio_stub.
//
// Checks:
//   - each window answers on its own port with its own ID and CONFIG:
//     input matrix and bus matrix (0x4D58_5001, 20 x 20), input / bus /
//     output levels (0x474E_5001, N = 20, TAP 0 / 1 / 2);
//   - Phase 15: the patch windows (0x5054_5001; N 20, P 192 since D3, DIR
//     0 / 1, 8-bit entries); the reset state is a BLANK SLATE (decision CS5): every patch
//     entry None, every I/O output silent although the matrices and levels
//     start at identity and unity;
//   - after patching identity through the two windows: identity and unity,
//     except the USB-host channels 0..3 whose input matrix starts all off
//     (Phase 11, H5); the ports past the channels (20 .. 191) stay silent;
//   - each window drives ITS block: with the core's input forced to known
//     samples, one change per window (on channels B = 4 .. 6, which start at
//     identity), chosen so that a swapped or misrouted window gives a
//     different output:
//       input level  ch B = 0.5
//       input matrix bus B+2 <- in B+2 at 0.25 (instead of 1.0)
//       bus level    ch B = 0.5
//       bus matrix   out B+1 <- bus B at 1.0, out B <- bus B off
//       output level ch B+1 = 0.5
//     expected: out B = 0; out B+1 = (in B/4 + in B+1) / 2; out B+2 =
//     in B+2 / 4; outputs 0..3 silent; every other output = its input;
//   - Phase 13: each meter reads its own zone;
//   - Phase 15: a crossing repatch, input channel B+3 <- port 13 and output
//     channel B+3 -> port 2 (channel 2 -> None): port 2 carries port 13's
//     signal, port B+3 goes silent; swapped patch windows give otherwise;
//   - D3: the pool's far ports: input channel 17 <- port 191 (the last),
//     output channel 17 -> port 190.
// D3 (2026-12-22): the ports are 192 port streams; without the pool (this
// build) the top makes them from io_in and into io_out, packed, so the TB
// forces io_in and reads io_out as before. The port-stream edges add a frame
// each way, so the exact-timing waits below have 2 frames more.
// Phase 11: fpgamixer_top has no Pmod pins any more (decision P1).
// LF2/LF3 (2026-10-26): the gain/matrix ports are smoothed; the top runs
// with SMOOTH_K = 2, checks wait until a change has arrived exactly, and the
// per-window changes are first seen mid-fade (the smoothers are wired in).
// LF8 (2026-10-31): the insert router and the gain pool. Every channel is
// INS_FR = 3 x 9 frames later through the three insert points, so a change
// upstream of an insert point reaches the outputs that much later (the waits
// below add it). The router's and the pool's windows (ID, CONFIG), then real
// inserts through them: a slot on input channel 9 (0.5), on bus 10 (0.25),
// a chain of two slots on input channel 11 (0.5, 0.5), on output 12 (0.5).
// -----------------------------------------------------------------------------
`timescale 1ns / 1ps

module tb_top_windows;
    import insert_router_pkg::*;

    localparam int N  = 20;
    localparam int SW = 24;
    localparam int NH = 4;     // the USB-host channels 0..3: input matrix off at reset (H5)
    localparam int B  = 4;     // the first channel of the per-window test (an identity one)

    // LF2/LF3: the five gain/matrix ports are smoothed (coef_smooth). With
    // K = 2 here (8 in the builds) a change is exact after (18 + 1) * 4 = 76
    // frames; the checks after a coefficient change wait SETTLE frames.
    localparam int TB_K   = 2;
    localparam int SETTLE = ((18 + 1) << TB_K) + 3;
    // LF8: the top's K = 8; each insert point delays 9 frames
    localparam int INS_K  = 8;
    localparam int INS_PT = delay_frames(INS_K);       // per insert point
    localparam int INS_FR = 3 * INS_PT;                // input -> output
    localparam int EQ_NCOEF = 32 * 8 * 6;              // the EQ's coefficients (8 KB window)

    logic sysclk = 0;
    always #4 sysclk = ~sysclk;

    fpgamixer_top #(.SMOOTH_K (TB_K)) u_dut (.sysclk (sysclk));   // Phase 11: no Pmod pins any more

    task automatic settle();
        repeat (SETTLE + INS_FR) @(posedge u_dut.u_core.valid_o);
    endtask

    // ----- known port inputs: port k = (k + 1) * 0x010000 for the first 20 -----
    // The ports past them (20 .. 191) carry a marker with their number, which
    // reaches nothing unless a channel is patched to it (D3).
    localparam int P = 192;
    logic [N*SW-1:0] stim;
    logic [P*SW-1:0] ports;
    initial begin
        for (int k = 0; k < N; k++) stim[k*SW +: SW] = SW'((k + 1) * 32'h010000);
        stim[B*SW +: SW] = 24'h400000;       // in B: big enough that /8 is exact
        ports = '0;
        ports[N*SW-1:0] = stim;
        for (int k = N; k < P; k++) ports[k*SW +: SW] = {8'(k), 16'h5A5A};
        force u_dut.io_in = ports;
    end

    // ----- the frame strobe: exactly one per 256 mclk cycles (2.1) -----
    int since = -1, frame_errors = 0, strobes = 0;
    always @(posedge u_dut.mclk) begin
        if (u_dut.frame) begin
            if (since >= 0 && since != 256) frame_errors++;
            since = 1;
            strobes++;
        end else if (since >= 0)
            since++;
    end

    int errors = 0;
    task automatic check(input string what, input logic [31:0] got, input logic [31:0] exp);
        if (got !== exp) begin
            $display("  FAIL %s: got 0x%08h, expected 0x%08h", what, got, exp);
            errors++;
        end else
            $display("  ok   %s = 0x%08h", what, got);
    endtask

    localparam int CTRL = 0, BUSMX = 1, INLVL = 2, BUSLVL = 3, OUTLVL = 4;
    localparam int INMTR = 5, BUSMTR = 6, OUTMTR = 7;                    // Phase 13
    localparam int INPATCH = 8, OUTPATCH = 9;                             // Phase 15
    localparam int INSERT = 10, GPOOL = 11;                               // LF8
    localparam int EQPOOL = 12;                                           // the EQ (2026-11-17)
    localparam int TIMECODE = 13;                                         // 2026-11-18
    localparam int DYNPOOL = 14, DYNMTR = 15;                             // 2026-11-22
    string name [16] = '{"input matrix", "bus matrix", "input levels", "bus levels", "output levels",
                         "input meter", "bus meter", "output meter", "input patch", "output patch",
                         "insert router", "gain pool", "EQ", "timecode", "dynamics", "dynamics meter"};
    // the dynamics window: register k = (2 * slot + entry) * 11 + lane (lib_dynamics_pkg)
    function automatic logic [31:0] dyw(input int slot, input int entry, input int lane);
        return 32'h100 + 4 * ((2 * slot + entry) * 11 + lane);
    endfunction

    function automatic logic [31:0] mag(input logic [SW-1:0] x);       // as pcm_peak
        if (x == 24'h800000) return 32'h7F_FFFF;
        return x[SW-1] ? 32'(-x) & 32'hFF_FFFF : 32'(x);
    endfunction

    // SNAP a meter, wait, and check every channel against `want`
    task automatic check_meter(input int m, input logic [SW-1:0] want [N], input string tag);
        logic [31:0] r;
        commit(m);                                   // CTRL bit0 = SNAP
        for (int c = 0; c < N; c++) begin
            rd(m, lv(c), r);
            check($sformatf("%s %s ch%0d", name[m], tag, c), r, mag(want[c]));
        end
    endtask

    task automatic wr(input int m, input logic [31:0] a, input logic [31:0] d);
        u_dut.u_ps.axi_write(m, a, d);
    endtask
    task automatic rd(input int m, input logic [31:0] a, output logic [31:0] d);
        u_dut.u_ps.axi_read(m, a, d);
    endtask
    task automatic commit(input int m);
        logic [31:0] c;
        int guard = 0;
        wr(m, 32'h008, 32'h1);
        do begin rd(m, 32'h008, c); guard++; end while (c[1:0] != 2'b00 && guard < 2000);
        if (guard >= 2000) begin $display("  FAIL %s: commit never completed", name[m]); errors++; end
    endtask

    function automatic logic [31:0] mx(input int dst, input int src);   // matrix GAIN address
        return 32'h100 + 32'(4 * (dst*N + src));
    endfunction
    function automatic logic [31:0] lv(input int c);                     // level GAIN address
        return 32'h100 + 32'(4 * c);
    endfunction

    logic [31:0] r;
    logic [SW-1:0] exp_out [N];

    initial begin
        $display("=== tb_top_windows ===");
        wait (u_dut.mmcm_locked === 1'b1);
        wait (u_dut.u_ps.ctrl_aresetn === 1'b1);
        repeat (20) @(posedge u_dut.mclk);

        $display("-- each window: ID and CONFIG");
        rd(CTRL,   32'h000, r); check("input matrix ID",      r, 32'h4D58_5001);
        rd(CTRL,   32'h004, r); check("input matrix CONFIG",  r, 32'h1414_1210);
        rd(BUSMX,  32'h000, r); check("bus matrix ID",        r, 32'h4D58_5001);
        rd(BUSMX,  32'h004, r); check("bus matrix CONFIG",    r, 32'h1414_1210);
        rd(INLVL,  32'h000, r); check("input levels ID",      r, 32'h474E_5001);
        rd(INLVL,  32'h004, r); check("input levels CONFIG",  r, 32'h1400_1210);
        rd(BUSLVL, 32'h000, r); check("bus levels ID",        r, 32'h474E_5001);
        rd(BUSLVL, 32'h004, r); check("bus levels CONFIG",    r, 32'h1401_1210);
        rd(OUTLVL, 32'h000, r); check("output levels ID",     r, 32'h474E_5001);
        rd(OUTLVL, 32'h004, r); check("output levels CONFIG", r, 32'h1402_1210);
        rd(INMTR,  32'h000, r); check("input meter ID",       r, 32'h504B_5001);
        rd(INMTR,  32'h004, r); check("input meter CONFIG",   r, 32'h1400_1800);
        rd(BUSMTR, 32'h000, r); check("bus meter ID",         r, 32'h504B_5001);
        rd(BUSMTR, 32'h004, r); check("bus meter CONFIG",     r, 32'h1401_1800);
        rd(OUTMTR, 32'h000, r); check("output meter ID",      r, 32'h504B_5001);
        rd(OUTMTR, 32'h004, r); check("output meter CONFIG",  r, 32'h1402_1800);
        rd(INPATCH,  32'h000, r); check("input patch ID",      r, 32'h5054_5001);
        rd(INPATCH,  32'h004, r); check("input patch CONFIG",  r, 32'h14C0_0008);
        rd(OUTPATCH, 32'h000, r); check("output patch ID",     r, 32'h5054_5001);
        rd(OUTPATCH, 32'h004, r); check("output patch CONFIG", r, 32'h14C0_0108);
        rd(INSERT, 32'h000, r); check("insert router ID",     r, 32'h4952_5002);
        rd(INSERT, 32'h004, r); check("insert router CONFIG", r, 32'h0820_0304);  // K 8, S 32, NP 3, KEYED pool 2
        rd(DYNPOOL, 32'h000, r); check("dynamics ID",         r, 32'h4459_5001);
        rd(DYNPOOL, 32'h004, r); check("dynamics CONFIG",     r, 32'h200B_100C);  // 32 slots, 11 lanes, LF 16, SF 12
        rd(DYNPOOL, dyw(31, 1, 6), r); check("dynamics: the last makeup 0 at reset", r, 32'h0);
        rd(DYNMTR, 32'h000, r); check("dynamics meter ID",    r, 32'h504B_5001);
        rd(DYNMTR, 32'h004, r); check("dynamics meter CONFIG", r, 32'h2003_1800); // 32 slots, TAP 3, 24 bits
        rd(EQPOOL, 32'h000, r); check("EQ ID",                r, 32'h4551_5001);
        rd(EQPOOL, 32'h004, r); check("EQ CONFIG",            r, 32'h2008_1812);  // 32 slots, 8 bands, AF 24, MF 18
        rd(EQPOOL, 32'h100 + 4 * (EQ_NCOEF - 3), r);                              // the last section's m0:
        check("EQ last coefficient register (8 KB window) reads flat", r, 32'h0004_0000);
        rd(GPOOL,  32'h000, r); check("gain pool ID",         r, 32'h5450_5001);
        rd(GPOOL,  32'h004, r); check("gain pool CONFIG",     r, 32'h2000_1210);  // 32 slots, Q2.16
        rd(TIMECODE, 32'h000, r); check("timecode ID",        r, 32'h5443_5001);
        rd(TIMECODE, 32'h004, r); check("timecode CONFIG",    r, 32'd192);        // 192 I/O ports (D3)
        rd(TIMECODE, 32'h100, r); check("timecode SOURCE off at reset", r, 32'h0);

        $display("-- reset state: a blank slate (CS5): nothing patched, every port silent");
        repeat (3) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        for (int k = 0; k < N; k++)
            check($sformatf("reset port%0d", k), 32'(u_dut.io_out[k*SW +: SW]), 32'h0);
        for (int c = 0; c < N; c++) begin
            rd(INPATCH,  lv(c), r); check($sformatf("source[%0d] None", c), r, 32'h0);
            rd(OUTPATCH, lv(c), r); check($sformatf("destination[%0d] None", c), r, 32'h0);
        end

        $display("-- patched identity: output = input; channels 0..3 off (H5)");
        for (int c = 0; c < N; c++) begin
            wr(INPATCH,  lv(c), 32'(c + 1));
            wr(OUTPATCH, lv(c), 32'(c + 1));
        end
        commit(INPATCH); commit(OUTPATCH);
        settle();                                       // the levels fade in from 0 at power-on (LF2, Q2)
        @(negedge u_dut.mclk);
        for (int k = 0; k < N; k++)
            check($sformatf("identity port%0d", k), 32'(u_dut.io_out[k*SW +: SW]),
                  k < NH ? 32'h0 : 32'(stim[k*SW +: SW]));

        $display("-- the ports past the channels (D3): silent out");
        begin
            int loud = 0;
            for (int k = N; k < P; k++) if (u_dut.io_out[k*SW +: SW] != '0) loud++;
            check("ports 20..191 out silent", 32'(loud), 0);
        end

        $display("-- one change per window (channels B = 4 .. 6)");
        wr(INLVL,  lv(B), 32'h0000_8000);               // in B x 0.5
        wr(CTRL,   mx(B+2, B+2), 32'h0000_4000);        // bus B+2 <- in B+2 x 0.25
        wr(BUSLVL, lv(B), 32'h0000_8000);               // bus B x 0.5
        wr(BUSMX,  mx(B, B), 32'h0);                    // out B <- bus B off
        wr(BUSMX,  mx(B+1, B), 32'h0001_0000);          // out B+1 <- bus B x 1.0
        wr(OUTLVL, lv(B+1), 32'h0000_8000);             // out B+1 x 0.5
        commit(INLVL); commit(CTRL); commit(BUSLVL); commit(BUSMX); commit(OUTLVL);

        for (int k = 0; k < N; k++) exp_out[k] = k < NH ? '0 : stim[k*SW +: SW];
        exp_out[B]   = 0;
        exp_out[B+1] = SW'((32'h400000 / 4 + 32'h060000) / 2);  // (in B/2/2 + in B+1) / 2
        exp_out[B+2] = SW'(32'h070000 / 4);                     // in B+2 / 4

        // LF2/LF3: 3 frames on, the changed outputs are mid-fade: neither the
        // old value (= the input) nor the new one, so the smoothers are on
        // these paths (input levels, both matrices, bus and output levels).
        // LF8: the input levels' change passes two insert points on its way
        // out (the input matrix's too), so "3 frames on" is 3 + 2 x 9.
        repeat (3 + 2 * INS_PT) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        for (int k = B; k <= B + 2; k++)
            check($sformatf("out%0d mid-fade after 3 frames", k),
                  32'(u_dut.io_out[k*SW +: SW] != exp_out[k] && u_dut.io_out[k*SW +: SW] != stim[k*SW +: SW]), 1);
        settle();
        @(negedge u_dut.mclk);
        for (int k = 0; k < N; k++)
            check($sformatf("out%0d", k), 32'(u_dut.io_out[k*SW +: SW]), 32'(exp_out[k]));

        $display("-- each meter reads its own zone (Phase 13)");
        begin
            logic [SW-1:0] want_in [N], want_bus [N];
            for (int k = 0; k < N; k++) begin
                want_in[k]  = stim[k*SW +: SW];             // input levels: before the matrix
                want_bus[k] = k < NH ? '0 : stim[k*SW +: SW];
            end
            want_in[B]    = 24'h200000;                 // in B x 0.5
            want_bus[B]   = 24'h100000;                 // in B x 0.5, bus B x 0.5
            want_bus[B+2] = 24'h01C000;                 // in B+2 x 0.25
            commit(INMTR); commit(BUSMTR); commit(OUTMTR);   // close the windows from before the changes
            repeat (2) @(posedge u_dut.u_core.valid_o);
            check_meter(INMTR,  want_in,  "post-level");
            check_meter(BUSMTR, want_bus, "post-level");
            check_meter(OUTMTR, exp_out,  "post-level");
        end

        $display("-- a crossing repatch (Phase 15): in ch B+3 <- port 13, out ch B+3 -> port 2");
        wr(INPATCH,  lv(B+3), 32'd14);                  // port 13 + 1
        wr(OUTPATCH, lv(2), 32'd0);                     // channel 2 lets port 2 go
        wr(OUTPATCH, lv(B+3), 32'd3);                   // port 2 + 1
        commit(INPATCH); commit(OUTPATCH);
        exp_out[2]   = stim[13*SW +: SW];               // channel B+3, fed by port 13
        exp_out[B+3] = '0;                              // no channel names port B+3
        repeat (3 + 2 + INS_FR) @(posedge u_dut.u_core.valid_o);   // the input patch: before all three; D3: + 2
        @(negedge u_dut.mclk);
        for (int k = 0; k < N; k++)
            check($sformatf("repatched port%0d", k), 32'(u_dut.io_out[k*SW +: SW]), 32'(exp_out[k]));
        rd(INPATCH,  lv(B+3), r); check("source[B+3] reads back", r, 32'd14);
        rd(OUTPATCH, lv(B+3), r); check("destination[B+3] reads back", r, 32'd3);

        $display("-- the pool's far ports (D3): in ch 17 <- port 191, out ch 17 -> port 190");
        wr(INPATCH,  lv(17), 32'd192);                  // port 191 + 1
        wr(OUTPATCH, lv(17), 32'd191);                  // port 190 + 1
        commit(INPATCH); commit(OUTPATCH);
        repeat (3 + 2 + INS_FR) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("port 190 carries port 191", 32'(u_dut.io_out[190*SW +: SW]), 32'(ports[191*SW +: SW]));
        check("port 17 now silent", 32'(u_dut.io_out[17*SW +: SW]), 32'h0);
        check("port 191 out silent", 32'(u_dut.io_out[191*SW +: SW]), 32'h0);
        wr(INPATCH,  lv(17), 32'd18);                   // back to port 17
        wr(OUTPATCH, lv(17), 32'd18);
        commit(INPATCH); commit(OUTPATCH);
        repeat (3 + 2 + INS_FR) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("port 17 back", 32'(u_dut.io_out[17*SW +: SW]), 32'(exp_out[17]));
        check("port 190 silent again", 32'(u_dut.io_out[190*SW +: SW]), 32'h0);

        $display("-- the GAIN registers read back");
        rd(INLVL,  lv(B), r);       check("input level B",    r, 32'h0000_8000);
        rd(BUSMX,  mx(B+1, B), r);  check("bus matrix B+1<-B", r, 32'h0001_0000);
        rd(OUTLVL, lv(B+1), r);     check("output level B+1", r, 32'h0000_8000);
        rd(CTRL,   mx(0, 0), r);    check("input matrix 0<-0 off at reset (H5)", r, 32'h0);

        $display("-- inserts (LF8): the gain pool on all three zones, and a chain of two");
        // table entry k at 0x100 + 4k: RETURN inputs 0..19, buses 20..39,
        // outputs 40..59, then the gain pool's SOURCE slots 60..91
        wr(GPOOL, lv(0), 32'h0000_8000);                // slot 0: 0.5
        wr(GPOOL, lv(1), 32'h0000_4000);                // slot 1: 0.25
        wr(GPOOL, lv(2), 32'h0000_8000);                // slots 2, 3: 0.5 each
        wr(GPOOL, lv(3), 32'h0000_8000);
        wr(GPOOL, lv(4), 32'h0000_8000);                // slot 4: 0.5
        commit(GPOOL);
        wr(INSERT, lv(60 + 0), 32'(ent_zone(ZONE_IN,  9,  head_age(INS_K, 1))));  // in 9 -> slot 0
        wr(INSERT, lv(9),      32'(ent_slot(0, 0)));
        wr(INSERT, lv(60 + 1), 32'(ent_zone(ZONE_BUS, 10, head_age(INS_K, 1))));  // bus 10 -> slot 1
        wr(INSERT, lv(20 + 10), 32'(ent_slot(0, 1)));
        wr(INSERT, lv(60 + 2), 32'(ent_zone(ZONE_IN,  11, head_age(INS_K, 2))));  // in 11 -> 2 -> 3
        wr(INSERT, lv(60 + 3), 32'(ent_slot(0, 2)));
        wr(INSERT, lv(11),     32'(ent_slot(0, 3)));
        wr(INSERT, lv(60 + 4), 32'(ent_zone(ZONE_OUT, 12, head_age(INS_K, 1))));  // out 12 -> slot 4
        wr(INSERT, lv(40 + 12), 32'(ent_slot(0, 4)));
        commit(INSERT);
        exp_out[9]  = SW'(32'h0A0000 / 2);
        exp_out[10] = SW'(32'h0B0000 / 4);
        exp_out[11] = SW'(32'h0C0000 / 4);
        exp_out[12] = SW'(32'h0D0000 / 2);
        settle();
        @(negedge u_dut.mclk);
        for (int k = 0; k < N; k++)
            check($sformatf("inserted port%0d", k), 32'(u_dut.io_out[k*SW +: SW]), 32'(exp_out[k]));
        rd(INSERT, lv(11), r);     check("RETURN in 11 reads back", r, 32'(ent_slot(0, 3)));
        rd(INSERT, lv(60 + 2), r); check("SOURCE slot 2 reads back", r, 32'(ent_zone(ZONE_IN, 11, INS_K - 2)));

        $display("-- the EQ (2026-11-17): inserted flat it is bit-exact; a low shelf doubles a DC input");
        // EQ slot 0 on input channel 13: SOURCE pool 1 slot 0 is entry 60 + 32 + 0
        wr(INSERT, lv(92),  32'(ent_zone(ZONE_IN, 13, head_age(INS_K, 1))));
        wr(INSERT, lv(13),  32'(ent_slot(1, 0)));
        commit(INSERT);
        settle();
        @(negedge u_dut.mclk);
        check("EQ flat on in 13: port 13 unchanged", 32'(u_dut.io_out[13*SW +: SW]), 32'(exp_out[13]));
        // band 0 of slot 0 a low shelf, 1 kHz, +6.02 dB, Q 0.7071: the codes from
        // model/svf_eq.py quantize(design("lowshelf", 1000, 6.0206, 0.7071), EQ_FMT);
        // the model's output for in 13's DC (0x0E0000) settles at exactly 0x1C0000
        wr(EQPOOL, 32'h100 + 4 * 0, 32'd15520330);       // a1
        wr(EQPOOL, 32'h100 + 4 * 1, 32'd855407);         // a2
        wr(EQPOOL, 32'h100 + 4 * 2, 32'd47146);          // a3
        wr(EQPOOL, 32'h100 + 4 * 3, 32'd262144);         // m0
        wr(EQPOOL, 32'h100 + 4 * 4, 32'd153562);         // m1
        wr(EQPOOL, 32'h100 + 4 * 5, 32'd262144);         // m2
        commit(EQPOOL);
        settle();
        repeat (100) @(posedge u_dut.u_core.valid_o);    // the shelf's own settling at DC
        @(negedge u_dut.mclk);
        check("EQ low shelf +6 dB on in 13: port 13 doubled", 32'(u_dut.io_out[13*SW +: SW]), 32'h1C_0000);
        rd(EQPOOL, 32'h100 + 4 * 4, r); check("EQ m1 reads back", r, 32'd153562);

        $display("-- the timecode display (2026-11-18): SOURCE picks the I/O port, the audio doesn't notice");
        exp_out[13] = 24'h1C_0000;                       // the EQ's shelf, above
        wr(TIMECODE, 32'h100, 32'd8);                    // port 7
        repeat (4) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("timecode hears port 7", 32'(u_dut.u_timecode_regs.sample), 32'(stim[7*SW +: SW]));
        wr(TIMECODE, 32'h100, 32'd20);                   // port 19
        repeat (4) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("timecode hears port 19", 32'(u_dut.u_timecode_regs.sample), 32'(stim[19*SW +: SW]));
        wr(TIMECODE, 32'h100, 32'd1);                    // port 0, the first
        repeat (4) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("timecode hears port 0", 32'(u_dut.u_timecode_regs.sample), 32'(stim[0*SW +: SW]));
        wr(TIMECODE, 32'h100, 32'd0);                    // off
        repeat (4) @(posedge u_dut.u_core.valid_o);
        @(negedge u_dut.mclk);
        check("timecode off hears nothing", 32'(u_dut.u_timecode_regs.sample), 32'h0);
        for (int k = 0; k < N; k++)
            check($sformatf("after timecode port%0d", k), 32'(u_dut.io_out[k*SW +: SW]), 32'(exp_out[k]));

        $display("-- the dynamics (2026-11-22): identity, makeup, a compressor keyed by itself and by in 15, its meter");
        // dynamics slot 0 on input channel 14: SOURCE pool 2 slot 0 is entry
        // 60 + 64 = 124, its KEY entry 60 + 96 = 156 (0 = itself)
        wr(INSERT, lv(124), 32'(ent_zone(ZONE_IN, 14, head_age(INS_K, 1))));
        wr(INSERT, lv(14),  32'(ent_slot(2, 0)));
        commit(INSERT);
        settle();
        @(negedge u_dut.mclk);
        check("dynamics at identity on in 14: port 14 unchanged", 32'(u_dut.io_out[14*SW +: SW]), 32'(exp_out[14]));
        // makeup +6.02 dB (one log2 unit) at 1:1: exactly x 2
        wr(DYNPOOL, dyw(0, 1, 6), 32'd65536);
        commit(DYNPOOL);
        settle();
        @(negedge u_dut.mclk);
        check("dynamics makeup +6.02 dB: port 14 doubled", 32'(u_dut.io_out[14*SW +: SW]), 32'h1E_0000);
        // inf:1 at -30 dBFS, hard knee, instant attack and release (alpha words
        // 0), makeup 0: the words and the outputs from model/dynamics.py
        // (quantize(design(Params(threshold_db=-30, ratio=100, knee_db=0,
        // attack_ms=0, release_ms=0)))), steady state on in 14's DC 0x0F0000
        wr(DYNPOOL, dyw(0, 1, 0), 32'(-326559));         // t
        wr(DYNPOOL, dyw(0, 1, 1), 32'd4096);             // s = 1.0
        wr(DYNPOOL, dyw(0, 1, 4), 32'd2096497);          // rho: no range
        wr(DYNPOOL, dyw(0, 1, 5), 32'd32656);            // hyst
        wr(DYNPOOL, dyw(0, 1, 6), 32'd0);                // makeup 0
        commit(DYNPOOL);
        settle();
        @(negedge u_dut.mclk);
        check("dynamics inf:1 at -30 dBFS keyed by itself: port 14", 32'(u_dut.io_out[14*SW +: SW]), 32'h04_0C37);
        commit(DYNMTR); commit(DYNMTR);                  // the second window: steady frames only
        rd(DYNMTR, lv(0), r); check("dynamics meter slot 0: the reduction", r, 32'd123849);
        // the key: input channel 15 (DC 0x100000) at the head's age
        wr(INSERT, lv(156), 32'(ent_zone(ZONE_IN, 15, head_age(INS_K, 1))));
        commit(INSERT);
        settle();
        @(negedge u_dut.mclk);
        check("dynamics keyed by in 15: port 14", 32'(u_dut.io_out[14*SW +: SW]), 32'h03_CB75);
        check("dynamics keyed by in 15: port 15 itself unchanged", 32'(u_dut.io_out[15*SW +: SW]), 32'(exp_out[15]));
        commit(DYNMTR); commit(DYNMTR);
        rd(DYNMTR, lv(0), r); check("dynamics meter slot 0 keyed by in 15", r, 32'd129951);
        rd(DYNMTR, lv(1), r); check("dynamics meter slot 1 (no insert): 0", r, 32'd0);
        rd(INSERT, lv(156), r); check("KEY entry reads back", r, 32'(ent_zone(ZONE_IN, 15, INS_K - 1)));
        // out again: in 14 dry
        wr(INSERT, lv(14), 32'(ENT_DRY));
        commit(INSERT);
        settle();
        @(negedge u_dut.mclk);
        check("dynamics removed: port 14 back", 32'(u_dut.io_out[14*SW +: SW]), 32'(exp_out[14]));

        check("frame strobes at 256-cycle spacing", 32'(frame_errors), 0);
        if (strobes < 10) begin $display("  FAIL only %0d frame strobes", strobes); errors++; end
        if (u_dut.u_ps.bus_errors != 0) begin
            $display("  FAIL %0d non-OKAY AXI responses", u_dut.u_ps.bus_errors);
            errors++;
        end
        if (errors == 0) $display("PASS: tb_top_windows - all checks passed");
        else             $display("FAIL: tb_top_windows - %0d check(s) failed", errors);
        $finish;
    end

    initial begin
        #40ms;                         // LF8: every settle is 27 frames longer; the EQ adds two
        $display("FAIL: tb_top_windows TIMEOUT");
        $finish;
    end
endmodule
