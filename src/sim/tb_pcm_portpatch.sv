// -----------------------------------------------------------------------------
// tb_pcm_portpatch.sv
//
// D3 (2026-12-22): the core's port-stream edges, pcm_portpatch_in (input
// patch) and pcm_portpatch_out (output patch), against a model.
//
// Each chain: a port stream (every port once a frame, in order, with random
// gaps where there is room; random samples every frame) -> pcm_portpatch_in
// -> pcm_stream_monitor -> a delay of LAT cycles (the core's chain between
// its edges) -> pcm_portpatch_out -> pcm_stream_monitor on the port stream.
// The two tables come from coef_flat_readers with LATCH, swapped where the
// edges say (as coef_bank_ram is in the builds), and change at random times;
// one frame in four the destinations are a "pileup" (every channel to one
// port: the last wins). Checks:
//   - every channel beat = port (source - 1) of the previous frame's port
//     stream, or silence for None / past P, with the table latched at the
//     strobe; the channel stream's timing as pcm_patch2stream's (FIRST_BEAT
//     2, LAST_BEAT N + 1, contiguous);
//   - every output port stream = the last frame completed before its strobe
//     (a frame whose last beat lands in the strobe's own edge counts, one
//     whose last beat lands on it doesn't), ports nobody named as zeros, with
//     the destination table latched at the previous frame's last beat; a
//     strobe with no frame completed since the last one sends zeros; the
//     stream's timing (FIRST_BEAT 1, LAST_BEAT P, contiguous);
//   - valid_o once per completed frame; err_o never.
// Chains: P / N / LAT = 192 / 20 / 0, 192 / 20 / 233, 234, 235 (the last
// beat just before, on, just after the strobe), 192 / 48 / 300 (the chain
// spans a frame), 8 / 5 / 17 with gaps, 1 / 1 / 3, and 192 / 20 / 120 whose
// channel stream (the core) stops for 3 whole frames: zeros out, then back.
// -----------------------------------------------------------------------------
`timescale 1ns / 1ps

module portpatch_chain #(
    parameter int P      = 192,
    parameter int N      = 20,
    parameter int LAT    = 0,
    parameter bit GAPS   = 0,
    parameter int FRAMES = 40,
    parameter int QUIET  = -1      // >= 0: the core's channel stream stops for 3 frames from this strobe
) (
    input  logic mclk,
    input  logic rst_n,
    input  logic frame,
    output int   errors,
    output int   checked,
    output bit   done
);
    localparam int SW  = 24;
    localparam int CW  = (N > 1) ? $clog2(N) : 1;
    localparam int PCW = (P > 1) ? $clog2(P) : 1;
    localparam int PW  = $clog2(P + 1);

    // ----- the input port stream -----
    logic           pi_valid = 0;
    logic [PCW-1:0] pi_ch = '0;
    logic [SW-1:0]  pi_data = '0;
    logic [SW-1:0]  sent [int][P];      // frame -> its ports
    int             fsent = -1;         // the frame being sent (strobes seen - 1)

    initial begin
        int idle, k;
        forever begin
            @(posedge mclk iff frame);
            fsent++;
            for (int p = 0; p < P; p++) sent[fsent][p] = SW'($urandom);
            idle = 255 - P - 4;         // room for gaps before the next strobe
            for (int p = 0; p < P; p++) begin
                if (GAPS) begin
                    k = $urandom_range(idle < 3 ? idle : 3);
                    idle -= k;
                    repeat (k) @(posedge mclk);
                end
                pi_valid <= 1; pi_ch <= PCW'(p); pi_data <= sent[fsent][p];
                @(posedge mclk);
                pi_valid <= 0;
            end
        end
    end

    // ----- tables: changed at random times, never in a strobe's cycle -----
    logic [N*PW-1:0] src = '0, dst = '0;
    bit              pile;
    function automatic logic [PW-1:0] rand_entry();
        int r = $urandom_range(9);
        if (r == 0) return '0;                                // None
        if (r == 1) return PW'(P + 1 + $urandom_range(3));    // past P (may wrap the field)
        return PW'($urandom_range(P, 1));
    endfunction
    always @(posedge mclk) if ($urandom_range(199) == 0) begin
        for (int k = 0; k < N; k++) src[k*PW +: PW] <= rand_entry();
        pile = ($urandom_range(3) == 0);
        for (int c = 0; c < N; c++)
            dst[c*PW +: PW] <= pile ? PW'(1 + (fsent % P)) : rand_entry();
    end

    // ----- the DUT -----
    logic           a_valid, f_valid, po_valid, valid_o, err_o;
    logic [CW-1:0]  a_ch, f_ch, in_addr, out_addr;
    logic [SW-1:0]  a_data, f_data, po_data;
    logic [PCW-1:0] po_ch;
    logic [PW-1:0]  in_data, out_data;
    logic           in_swap, out_swap;
    int             mon_a_err, mon_a_fr, mon_p_err, mon_p_fr;

    pcm_portpatch_in #(.P (P), .N (N), .SW (SW)) u_in (
        .mclk, .rst_n, .frame_i (frame),
        .p_valid (pi_valid), .p_ch (pi_ch), .p_data (pi_data),
        .coef_addr (in_addr), .coef_swap (in_swap), .coef_data (in_data),
        .s_valid (a_valid), .s_ch (a_ch), .s_data (a_data));
    coef_flat_reader #(.W (PW), .N_ROWS (N), .ROW_LEN (1), .LANES (1), .LATCH (1)) u_src (
        .mclk, .frame_i (in_swap), .coefs_flat (src), .rd_addr (in_addr), .rd_data (in_data));
    pcm_stream_monitor #(.N (N), .FIRST_BEAT (2), .LAST_BEAT (N + 1), .CONTIGUOUS (1'b1),
                         .NAME ("channel stream")) u_mon_a (
        .clk (mclk), .rst_n, .frame_i (frame), .s_valid (a_valid), .s_ch (a_ch),
        .errors (mon_a_err), .frames (mon_a_fr));

    // the core between the edges: LAT cycles (QUIET: whole frames left out)
    logic quiet = 0;
    int   nstrobe = 0;
    always @(posedge mclk) if (frame) begin
        nstrobe <= nstrobe + 1;
        quiet   <= (QUIET >= 0) && (nstrobe + 1 >= QUIET) && (nstrobe + 1 < QUIET + 3);
    end
    generate
        if (LAT == 0) begin : g_d0
            assign f_valid = a_valid; assign f_ch = a_ch; assign f_data = a_data;
        end else begin : g_d
            logic          dv [LAT];
            logic [CW-1:0] dc [LAT];
            logic [SW-1:0] dd [LAT];
            always_ff @(posedge mclk) begin
                dv[0] <= rst_n && a_valid && !quiet; dc[0] <= a_ch; dd[0] <= a_data;
                for (int i = 1; i < LAT; i++) begin dv[i] <= dv[i-1]; dc[i] <= dc[i-1]; dd[i] <= dd[i-1]; end
            end
            assign f_valid = dv[LAT-1]; assign f_ch = dc[LAT-1]; assign f_data = dd[LAT-1];
        end
    endgenerate

    pcm_portpatch_out #(.N (N), .P (P), .SW (SW)) u_out (
        .mclk, .rst_n, .frame_i (frame),
        .s_valid (f_valid), .s_ch (f_ch), .s_data (f_data),
        .coef_addr (out_addr), .coef_swap (out_swap), .coef_data (out_data),
        .p_valid (po_valid), .p_ch (po_ch), .p_data (po_data),
        .valid_o, .err_o);
    coef_flat_reader #(.W (PW), .N_ROWS (N), .ROW_LEN (1), .LANES (1), .LATCH (1)) u_dst (
        .mclk, .frame_i (out_swap), .coefs_flat (dst), .rd_addr (out_addr), .rd_data (out_data));
    pcm_stream_monitor #(.N (P), .FIRST_BEAT (1), .LAST_BEAT (P), .CONTIGUOUS (1'b1),
                         .NAME ("port stream")) u_mon_p (
        .clk (mclk), .rst_n, .frame_i (frame), .s_valid (po_valid), .s_ch (po_ch),
        .errors (mon_p_err), .frames (mon_p_fr));

    // ----- the model -----
    function automatic bit ok(input logic [PW-1:0] e);
        return e != '0 && int'(e) <= P;
    endfunction

    typedef logic [SW-1:0] ports_t [P];
    logic [N*PW-1:0] src_bank, dst_bank;
    bit              loaded = 0;
    int              strobes = 0;       // strobes seen; channel frame s uses port frame s - 2
    ports_t          building, done_q [$];
    int              done_t [$];        // the edge of each completed frame's last beat
    ports_t          expect_p;
    bit              expect_zero;
    int              pbeat = -1;        // the next port beat expected; -1 = none
    int              edge_n = 0, completed = 0, valid_seen = 0;

    task automatic fail(input string m);
        errors++;
        if (errors <= 12) $display("ERROR %0t (P %0d N %0d LAT %0d): %s", $time, P, N, LAT, m);
    endtask

    initial begin errors = 0; checked = 0; done = 0; end

    always @(posedge mclk) if (rst_n) begin
        logic [PW-1:0] e;
        logic [SW-1:0] want;
        edge_n++;
        // the readers: the first edge loads, a swap latches after this edge's read
        if (!loaded) begin src_bank = src; dst_bank = dst; loaded = 1; end
        if (frame) begin
            src_bank = src;
            strobes++;
        end

        // the channel stream: frame (strobes - 1)'s port stream, through src
        if (a_valid && strobes >= 3) begin
            e = src_bank[a_ch*PW +: PW];
            want = ok(e) ? sent[strobes - 2][int'(e) - 1] : '0;
            if (a_data !== want)
                fail($sformatf("channel %0d after strobe %0d: %h, want %h (source %0d)",
                               a_ch, strobes, a_data, want, e));
            checked++;
        end

        // the output edge's input: build the frame through dst
        if (f_valid) begin
            e = dst_bank[f_ch*PW +: PW];
            if (f_ch == '0) for (int p = 0; p < P; p++) building[p] = '0;
            if (ok(e)) building[int'(e) - 1] = f_data;
            if (f_ch == CW'(N - 1)) begin
                done_q.push_back(building);
                done_t.push_back(edge_n);
                dst_bank = dst;
            end
        end

        // the output port stream
        if (po_valid) begin
            if (pbeat < 0 || int'(po_ch) != pbeat) fail($sformatf("port beat %0d, want %0d", po_ch, pbeat));
            else if (pbeat >= 0) begin
                want = expect_zero ? '0 : expect_p[pbeat];
                if (strobes >= 4 && po_data !== want)
                    fail($sformatf("port %0d after strobe %0d: %h, want %h%s", po_ch, strobes,
                                   po_data, want, expect_zero ? " (no frame: zeros)" : ""));
                checked++;
                pbeat = (pbeat == P - 1) ? -1 : pbeat + 1;
            end
        end
        if (frame) begin
            if (pbeat >= 0) fail($sformatf("strobe %0d before port %0d", strobes, pbeat));
            // the frames whose last beat came before this edge; the newest is sent
            expect_zero = 1;
            while (done_t.size() > 0 && done_t[0] < edge_n) begin
                expect_p = done_q.pop_front();
                void'(done_t.pop_front());
                if (!expect_zero) fail("two frames completed between strobes");
                expect_zero = 0;
            end
            pbeat = 0;
        end

        if (valid_o) valid_seen++;
        if (err_o) fail("err_o");
        if (strobes == FRAMES && !done) begin
            done = 1;
            if (mon_a_err || mon_p_err) fail($sformatf("monitors: channel %0d, port %0d", mon_a_err, mon_p_err));
            if (valid_seen < FRAMES - 4) fail($sformatf("only %0d frames completed", valid_seen));
        end
    end
endmodule


module tb_pcm_portpatch;
    logic mclk = 0, rst_n = 0, frame = 0;
    int   cyc = 0;
    always #40.69 mclk = ~mclk;
    always @(posedge mclk) begin
        cyc   <= (cyc == 255) ? 0 : cyc + 1;
        frame <= (cyc == 255);
    end

    localparam int NC = 8;
    int e [NC], c [NC];
    bit d [NC];

    portpatch_chain #(.P (192), .N (20), .LAT (0))   ch0 (.mclk, .rst_n, .frame, .errors (e[0]), .checked (c[0]), .done (d[0]));
    portpatch_chain #(.P (192), .N (20), .LAT (233)) ch1 (.mclk, .rst_n, .frame, .errors (e[1]), .checked (c[1]), .done (d[1]));
    portpatch_chain #(.P (192), .N (20), .LAT (234)) ch2 (.mclk, .rst_n, .frame, .errors (e[2]), .checked (c[2]), .done (d[2]));
    portpatch_chain #(.P (192), .N (20), .LAT (235)) ch3 (.mclk, .rst_n, .frame, .errors (e[3]), .checked (c[3]), .done (d[3]));
    portpatch_chain #(.P (192), .N (48), .LAT (300)) ch4 (.mclk, .rst_n, .frame, .errors (e[4]), .checked (c[4]), .done (d[4]));
    portpatch_chain #(.P (8),   .N (5),  .LAT (17), .GAPS (1)) ch5 (.mclk, .rst_n, .frame, .errors (e[5]), .checked (c[5]), .done (d[5]));
    portpatch_chain #(.P (1),   .N (1),  .LAT (3))   ch6 (.mclk, .rst_n, .frame, .errors (e[6]), .checked (c[6]), .done (d[6]));
    portpatch_chain #(.P (192), .N (20), .LAT (120), .QUIET (15)) ch7 (.mclk, .rst_n, .frame, .errors (e[7]), .checked (c[7]), .done (d[7]));

    initial begin
        int total = 0, chk = 0;
        repeat (5) @(posedge mclk);
        rst_n = 1;
        do @(posedge mclk); while (!d.and());
        repeat (10) @(posedge mclk);
        for (int i = 0; i < NC; i++) begin
            $display("chain %0d: %0d checks, %0d errors", i, c[i], e[i]);
            total += e[i];
            chk += c[i];
            if (c[i] == 0) total++;
        end
        if (total == 0) $display("PASS tb_pcm_portpatch (%0d checks)", chk);
        else            $display("FAIL tb_pcm_portpatch: %0d error(s)", total);
        $finish;
    end
    initial begin #50ms;
        for (int i = 0; i < NC; i++) $display("chain %0d: done %0d, %0d checks, %0d errors", i, d[i], c[i], e[i]);
        $display("FAIL tb_pcm_portpatch: timeout"); $finish; end
endmodule
