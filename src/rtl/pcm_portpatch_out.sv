// -----------------------------------------------------------------------------
// pcm_portpatch_out.sv
//
// Core boundary with the OUTPUT PATCH on the PORT STREAM (D3, 2026-12-22;
// docs/discovery_proposal_2026-12-15.md 15.3): the PCM stream of the core's
// output channels (docs/architecture_modules.md 2.1) -> the output port
// stream to the front doors (2.2: s_ch = the port, every port once a frame).
// Replaces pcm_stream2patch where the ports go out as a stream; the channel
// side is exactly pcm_stream2patch's. Each channel c feeds the port its
// destination entry names:
//
//   destination[c] = 0       None: channel c feeds nothing
//   destination[c] = p + 1   port p carries channel c   (p < P)
//   destination[c] > P       nothing (never written by the server)
//
// A port no channel names is silence. A port belongs to at most one channel
// (the server's rule); if two name the same port anyway, the later channel in
// the frame wins, deterministically.
//
// ----- How -----
// A frame's channel beats are written into one bank of a two-bank memory
// (distributed RAM, 2 x 2^PCW words) at the port their entry names, with a
// flag per port saying it was named this frame. The channel-0 beat opens a
// frame in the next bank with every flag clear; the channel N-1 beat
// completes it (valid_o). On the first strobe after a frame completes, its
// bank goes out as the port stream: port p in cycle p + 1 after the strobe,
// P beats, a port without its flag as zeros. A strobe with no completed
// frame sends P zero beats, so the front door sees every port every frame.
//
// A bank is written again two frames after it was opened, and its stream
// ends P + 1 cycles after the first strobe after it completed: so the banks
// never collide while N + 2 + FRAME_CYCLES + P + 1 <= 2 * FRAME_CYCLES
// (checked at elaboration: N <= 60 at P = 192), whatever the core's latency.
//
// The destination table arrives through a coefficient READ PORT (coef_addr ->
// coef_data one cycle later): word c is destination[c]. The address is the
// beat's channel, so with the bank swapping on the stream's last beat each
// frame uses one table.
//
// ----- Timing (cycle b = an input beat's cycle) -----
//   b+1  the beat is registered; its table entry arrives
//   b+2  the beat is in its port's slot; valid_o pulses for channel N-1
//        (as pcm_stream2patch's out_flat)
//   the next strobe + 1 .. + P: the frame's port beats
//
// err_o: as pcm_stream2patch, a beat with a channel other than the expected
// next one (which includes a frame that never completed). It never blocks
// audio.
// -----------------------------------------------------------------------------
module pcm_portpatch_out #(
    parameter int N            = 20,    // channels (stream input)
    parameter int P            = 192,   // I/O ports (stream output)
    parameter int SW           = 24,    // sample width
    parameter int FRAME_CYCLES = 256,
    localparam int CW          = (N > 1) ? $clog2(N) : 1,
    localparam int PCW         = (P > 1) ? $clog2(P) : 1,
    localparam int PW          = $clog2(P + 1)          // a table entry: 0 .. P
) (
    input  logic            mclk,
    input  logic            rst_n,
    input  logic            frame_i,
    // ----- input stream (channels) -----
    input  logic            s_valid,
    input  logic [CW-1:0]   s_ch,
    input  logic [SW-1:0]   s_data,
    // ----- destination table read port -----
    output logic [CW-1:0]   coef_addr,
    output logic            coef_swap,  // where the table's bank may swap
    input  logic [PW-1:0]   coef_data,
    // ----- output port stream -----
    output logic            p_valid,
    output logic [PCW-1:0]  p_ch,       // the port
    output logic [SW-1:0]   p_data,
    output logic            valid_o,    // one pulse per completed frame
    output logic            err_o
);

    localparam int DEPTH = 2 << PCW;

    generate
        if (P < 1)
            $error("pcm_portpatch_out: no ports");
        if (P + 1 >= FRAME_CYCLES)
            $error("pcm_portpatch_out: %0d ports do not fit a %0d-cycle frame", P, FRAME_CYCLES);
        if (N + 2 + FRAME_CYCLES + P + 1 > 2 * FRAME_CYCLES)
            $error("pcm_portpatch_out: %0d channels and %0d ports: a bank could be reopened while it is sent", N, P);
    endgenerate

    assign coef_addr = s_ch;
    assign coef_swap = s_valid && (s_ch == CW'(N - 1));

    (* ram_style = "distributed" *) logic [SW-1:0] mem [DEPTH];
    initial for (int i = 0; i < DEPTH; i++) mem[i] = '0;
    logic [P-1:0] named [2];    // per bank: the port was named this frame

    // stage 1: the beat, waiting for its table entry
    logic          v1;
    logic [CW-1:0] c1;
    logic [SW-1:0] d1;
    logic          wb;          // the bank of the frame being written
    logic          rdy;         // a completed frame waits for the strobe ...
    logic          rdy_b;       // ... in this bank
    logic          bact;        // its port stream is going out ...
    logic          ob;          // ... from this bank
    logic [PCW:0]  pcnt;
    logic          zero;        // ... or zeros: no frame completed

    logic dest_ok;
    logic [PCW-1:0] dest;
    assign dest_ok = (coef_data != '0) && (int'(coef_data) <= P);
    assign dest    = PCW'(coef_data - 1'b1);
    // the bank a beat goes to: channel 0 opens the next one
    logic bk, done_now;
    assign bk       = (c1 == '0) ? ~wb : wb;
    assign done_now = v1 && (c1 == CW'(N - 1));

    always_ff @(posedge mclk)
        if (v1 && dest_ok) mem[{bk, dest}] <= d1;

    always_ff @(posedge mclk or negedge rst_n) begin
        if (!rst_n) begin
            v1       <= 1'b0;
            c1       <= '0;
            d1       <= '0;
            wb       <= 1'b1;
            named[0] <= '0;
            named[1] <= '0;
            rdy      <= 1'b0;
            rdy_b    <= 1'b0;
            valid_o  <= 1'b0;
            bact     <= 1'b0;
            ob       <= 1'b0;
            pcnt     <= '0;
            zero     <= 1'b1;
            p_valid  <= 1'b0;
            p_ch     <= '0;
            p_data   <= '0;
        end else begin
            v1 <= s_valid;
            c1 <= s_ch;
            d1 <= s_data;
            valid_o <= 1'b0;
            if (v1) begin
                if (c1 == '0) begin
                    wb        <= ~wb;
                    named[~wb] <= dest_ok ? (P'(1) << dest) : '0;
                end else if (dest_ok) begin
                    named[wb][dest] <= 1'b1;
                end
                if (done_now) begin
                    valid_o <= 1'b1;
                    rdy     <= 1'b1;
                    rdy_b   <= bk;
                end
            end

            // ----- the port stream: port p in cycle p + 1 after the strobe -----
            p_valid <= bact;
            if (bact) begin
                p_ch   <= pcnt[PCW-1:0];
                p_data <= (!zero && named[ob][pcnt[PCW-1:0]]) ? mem[{ob, pcnt[PCW-1:0]}] : '0;
                if (int'(pcnt) == P - 1) bact <= 1'b0;
                pcnt <= pcnt + 1'b1;
            end else begin
                p_ch   <= '0;
                p_data <= '0;
            end
            if (frame_i) begin
                // the frame completed since the last strobe (or on this very
                // edge: its last write lands with it) goes out; else zeros
                bact <= 1'b1;
                pcnt <= '0;
                zero <= !(rdy || done_now);
                ob   <= done_now ? bk : rdy_b;
                rdy  <= 1'b0;
            end
        end
    end

    // ----- stream check: channel order only -----
    logic [CW:0] expect_ch;
    wire last_beat = s_valid && (s_ch == CW'(N - 1));

    always_ff @(posedge mclk or negedge rst_n) begin
        if (!rst_n) begin
            err_o     <= 1'b0;
            expect_ch <= '0;
        end else begin
            err_o <= 1'b0;
            if (s_valid) begin
                if ((CW+1)'(s_ch) != expect_ch)
                    err_o <= 1'b1;
                expect_ch <= (CW+1)'(s_ch) + 1'b1;
            end
            if (last_beat)
                expect_ch <= '0;
        end
    end

endmodule
