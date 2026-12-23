// -----------------------------------------------------------------------------
// pcm_portpatch_in.sv
//
// Core boundary with the INPUT PATCH on the PORT STREAM (D3, 2026-12-22;
// docs/discovery_proposal_2026-12-15.md 15.3): the front doors' input port
// stream (docs/architecture_modules.md 2.2: s_ch = the port, every port once
// a frame) -> the PCM stream of the core's input channels (2.1). Replaces
// pcm_patch2stream where the ports come as a stream; the channel side and its
// timing are exactly pcm_patch2stream's, so the core after it sees no change.
// Each channel k takes the port its source entry names:
//
//   source[k] = 0        None: channel k is silence
//   source[k] = p + 1    channel k = port p   (p < P)
//   source[k] > P        silence (never written by the server)
//
// Any number of channels may name the same port. Knows nothing about what the
// ports or channels are.
//
// ----- How -----
// The port beats of frame f are written into one bank of a two-bank memory
// (distributed RAM, 2 x 2^PCW words); the strobe that ends frame f swaps the
// banks, and frame f + 1's channel reads take their ports from frame f's
// bank while frame f + 1's port beats fill the other. So the ports reach the
// channels one frame later than the packed contract did (21 us at 48 kHz),
// and the channels' timing stays exactly as before. A port that got no beat
// in a frame reads as whatever its slot last held, so the front door sends
// every port every frame (the contract; pcm_pool_link does). The memory starts
// at zeros.
//
// A beat in the strobe's own cycle belongs to the frame that ends there.
//
// The source table arrives through a coefficient READ PORT (coef_addr ->
// coef_data one cycle later; ROW_LEN 1, N_ROWS = N, LANES 1, W =
// $clog2(P + 1)): word k is source[k].
//
// ----- Timing (the channel side, as pcm_patch2stream) -----
//   frame_i (cycle 0)  : the banks swap; the reads start
//   cycles 0 .. N-1    : coef_addr = k (read k is issued in cycle k)
//   cycles 2 .. N+1    : one beat per cycle, s_ch = 0, 1, .. N-1, ascending
// FIRST_BEAT = 2, LAST_BEAT = N + 1, contiguous. The memory's read is
// asynchronous (LUTRAM) so the entry and the sample come in one cycle.
// -----------------------------------------------------------------------------
module pcm_portpatch_in #(
    parameter int P            = 192,   // I/O ports (stream input)
    parameter int N            = 20,    // channels (stream output)
    parameter int SW           = 24,    // sample width
    parameter int FRAME_CYCLES = 256,   // mclk cycles per frame
    localparam int CW          = (N > 1) ? $clog2(N) : 1,
    localparam int PCW         = (P > 1) ? $clog2(P) : 1,
    localparam int PW          = $clog2(P + 1)          // a table entry: 0 .. P
) (
    input  logic            mclk,
    input  logic            rst_n,
    input  logic            frame_i,
    // ----- input port stream -----
    input  logic            p_valid,
    input  logic [PCW-1:0]  p_ch,       // the port
    input  logic [SW-1:0]   p_data,
    // ----- source table read port -----
    output logic [CW-1:0]   coef_addr,
    output logic            coef_swap,  // where the table's bank may swap
    input  logic [PW-1:0]   coef_data,
    // ----- output stream (channels) -----
    output logic            s_valid,
    output logic [CW-1:0]   s_ch,
    output logic [SW-1:0]   s_data
);

    localparam int LAST_BEAT = N + 1;
    localparam int DEPTH     = 2 << PCW;

    generate
        if (LAST_BEAT >= FRAME_CYCLES)
            $error("pcm_portpatch_in: %0d channels do not fit a %0d-cycle frame", N, FRAME_CYCLES);
        if (P < 1)
            $error("pcm_portpatch_in: no ports");
    endgenerate

    // ----- the two banks: {bank, port} -----
    (* ram_style = "distributed" *) logic [SW-1:0] mem [DEPTH];
    initial for (int i = 0; i < DEPTH; i++) mem[i] = '0;

    logic wb;                   // the bank this frame's port beats go to
    always_ff @(posedge mclk)
        if (p_valid && int'(p_ch) < P) mem[{wb, p_ch}] <= p_data;

    logic [CW:0]   rd_idx;      // next read to issue; N = all issued
    logic          v1;          // a read was issued last cycle ...
    logic [CW-1:0] c1;          // ... for this channel

    assign coef_addr = rd_idx[CW-1:0];
    assign coef_swap = frame_i;

    // the port the entry names, from the bank of the frame that ended (!wb)
    logic          named;
    logic [SW-1:0] picked;
    assign named  = (coef_data != '0) && (int'(coef_data) <= P);
    assign picked = mem[{~wb, PCW'(coef_data - 1'b1)}];

    always_ff @(posedge mclk or negedge rst_n) begin
        if (!rst_n) begin
            wb      <= 1'b0;
            rd_idx  <= (CW+1)'(N);
            v1      <= 1'b0;
            c1      <= '0;
            s_valid <= 1'b0;
            s_ch    <= '0;
            s_data  <= '0;
        end else begin
            // stage 2: the entry and its port are here; emit the beat
            s_valid <= v1;
            s_ch    <= c1;
            s_data  <= (v1 && named) ? picked : '0;
            // stage 1: issue the reads, one per cycle after the strobe
            v1 <= 1'b0;
            if (frame_i) begin
                wb     <= ~wb;
                rd_idx <= '0;
            end else if (rd_idx != (CW+1)'(N)) begin
                v1     <= 1'b1;
                c1     <= rd_idx[CW-1:0];
                rd_idx <= rd_idx + 1'b1;
            end
        end
    end

endmodule
