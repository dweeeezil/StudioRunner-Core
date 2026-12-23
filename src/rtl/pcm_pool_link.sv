// -----------------------------------------------------------------------------
// pcm_pool_link.sv
//
// Front door (docs/architecture_modules.md 2.2, 2.3), PL half of the port
// pool link (D3, docs/discovery_proposal_2026-12-15.md sec. 15). It moves P
// ports each way between two rings in DDR (one AXI4 master) and the core's
// port streams (on mclk). It knows the ring layout and its two clocks; it
// knows nothing about devices, the patch, the core or who writes the rings.
//
//   rx ring (DDR) -AXI read-> async_fifo -> port stream rx_* (INTO the core)
//   port stream tx_* (OUT of the core) -> async_fifo -AXI write-> tx ring (DDR)
//
// ----- The rings (2.3) -----
// R = 2^ring_log2 frames each. Frame f is at base + (f mod R) * 1024: 256
// slots of 4 bytes, slot p = port p, slots P..255 unused. A slot is a
// little-endian int32 holding the 24-bit sample sign-extended; the top byte
// is ignored when read and is the sign when written. A frame is P*4 bytes,
// one INCR burst of P/4 beats of 128 bits, inside one 1 KB-aligned frame, so
// no burst crosses a 4 KB page.
//
// ----- Frame numbers -----
// `frames` counts strobes (32 bits, wraps); strobe f is frame f. On each
// strobe f (as soon as aclk sees it) the fetcher brings ring frame f + LEAD
// into the rx FIFO, then writes zeros over that ring frame: a frame nobody
// wrote in time is silence the next time round, never old audio. A frame it
// can't fetch (no room, or its strobe has passed) is zeroed all the same, and
// rx_next passes a frame only once its slot is zero, so a bridge (which
// writes below rx_next + R) never has its frame overwritten. The core
// gets ring frame f in the cycles after strobe f. Output frames are numbered
// by the strobe count at their port-0 beat and written to that ring frame.
// Software's rules (2.3): write frame g only while rx_next < g - 1; read
// frame g once tx_last >= g (signed differences, the counters wrap).
//
// ----- Into the core (rx_*, mclk) -----
// After every strobe, P beats: port p in cycle p + 1 (FIRST_BEAT = 1,
// LAST_BEAT = P), every frame, enabled or not. While enabled, a frame whose
// ring data is in the FIFO, whole, by the strobe is delivered; otherwise the
// frame is zeros (counted as `late`). While disabled every frame is zeros,
// and what was fetched before is dropped as stale. A frame that arrives after its strobe is
// `stale`: dropped. Each FIFO frame's first word carries the low 8 bits of
// its frame number, so a frame can never play on the wrong strobe.
//
// ----- Out of the core (tx_*, mclk) -----
// The output patch's port stream (2.2: each port once per frame, ascending;
// a frame may cross strobes). A frame is taken whole or dropped whole
// (`overruns`) at its port-0 beat, by the room in the tx FIFO; nothing is
// taken while disabled.
//
// ----- Interrupt (aclk) -----
// A pulse of IRQ_W cycles every irq_period strobes (0: none) while enabled,
// for an edge-triggered PL-PS interrupt.
//
// ----- Clocks -----
// aclk (the AXI side, pl_clk0) and mclk are unrelated. The only crossings:
// the two async_fifos; the frame count, Gray-coded into a 2FF synchronizer
// (it moves by one per strobe, so one bit is in flight); `enable` (as
// registered on aclk, en_q), a level
// into a 2FF synchronizer; four event toggles into 3FF edge detectors (at
// most one event of each kind per mclk cycle, aclk being > 2x faster).
// Constrained by constraints/pcm_pool_link.xdc (scoped to this module).
//
// ----- Status (aclk, free-running counters, wrap) -----
//   frames      strobes since reset              rx_next   next frame to fetch
//   tx_last     last output frame written        irqs      interrupts raised
//   rx_fetched  ring frames brought in           rx_skipped  frames not fetched
//               (no room, or already too late;   tx_written  output frames written
//               their slots are zeroed all the same)
//   tx_dropped  output frames thrown away while disabled
//   rd_errors / wr_errors   AXI RRESP (beats) / BRESP (bursts) not OKAY
//   rx_late     strobes delivered as zeros while enabled (mclk)
//   rx_stale    fetched frames dropped for arriving after their strobe (mclk)
//   rx_errors   FIFO words out of frame (never expected) (mclk)
//   tx_overruns output frames dropped for no FIFO room while enabled (mclk)
//   tx_errors   output frames that weren't whole in the FIFO (never expected)
//   busy        an AXI transaction is in flight (the driver waits for 0
//               after clearing enable before freeing the rings)
//
// Resets: aresetn (aclk) and rst_n (mclk) are asserted together at power-up
// (see async_fifo).
// -----------------------------------------------------------------------------
module pcm_pool_link #(
    parameter int P      = 192,   // ports each way: a multiple of 4, <= 256
    parameter int SW     = 24,
    parameter int AW     = 49,    // AXI address width
    parameter int RX_FIFO = 1024, // words (power of 2): >= 3 frames + 1
    parameter int TX_FIFO = 512,  // words (power of 2): >= 2 frames
    parameter int LEAD   = 2,     // frames fetched ahead of the strobe
    parameter int IRQ_W  = 16,    // interrupt pulse, aclk cycles
    localparam int PCW   = (P > 1) ? $clog2(P) : 1
) (
    // ----- AXI side, aclk domain -----
    input  logic              aclk,
    input  logic              aresetn,

    output logic [AW-1:0]     m_axi_araddr,
    output logic [7:0]        m_axi_arlen,
    output logic [2:0]        m_axi_arsize,
    output logic [1:0]        m_axi_arburst,
    output logic [3:0]        m_axi_arcache,
    output logic [2:0]        m_axi_arprot,
    output logic              m_axi_arvalid,
    input  logic              m_axi_arready,
    input  logic [127:0]      m_axi_rdata,
    input  logic [1:0]        m_axi_rresp,
    input  logic              m_axi_rlast,
    input  logic              m_axi_rvalid,
    output logic              m_axi_rready,

    output logic [AW-1:0]     m_axi_awaddr,
    output logic [7:0]        m_axi_awlen,
    output logic [2:0]        m_axi_awsize,
    output logic [1:0]        m_axi_awburst,
    output logic [3:0]        m_axi_awcache,
    output logic [2:0]        m_axi_awprot,
    output logic              m_axi_awvalid,
    input  logic              m_axi_awready,
    output logic [127:0]      m_axi_wdata,
    output logic [15:0]       m_axi_wstrb,
    output logic              m_axi_wlast,
    output logic              m_axi_wvalid,
    input  logic              m_axi_wready,
    input  logic [1:0]        m_axi_bresp,
    input  logic              m_axi_bvalid,
    output logic              m_axi_bready,

    // ----- control (aclk; the driver's, change only while disabled and idle) -----
    input  logic              enable,
    input  logic [AW-1:0]     rx_base,      // 1 KB aligned
    input  logic [AW-1:0]     tx_base,
    input  logic [4:0]        ring_log2,    // R = 2^ring_log2 frames, 2..16
    input  logic [15:0]       irq_period,   // strobes per interrupt, 0 = none
    output logic              irq,

    // ----- status (aclk) -----
    output logic [31:0]       frames,
    output logic [31:0]       rx_next,
    output logic [31:0]       tx_last,
    output logic [31:0]       irqs,
    output logic [31:0]       rx_fetched,
    output logic [31:0]       rx_skipped,
    output logic [31:0]       tx_written,
    output logic [31:0]       tx_dropped,
    output logic [31:0]       rd_errors,
    output logic [31:0]       wr_errors,
    output logic [31:0]       rx_late,
    output logic [31:0]       rx_stale,
    output logic [31:0]       rx_errors,
    output logic [31:0]       tx_overruns,
    output logic [31:0]       tx_errors,
    output logic              busy,

    // ----- port streams, mclk domain -----
    input  logic              mclk,
    input  logic              rst_n,
    input  logic              frame_i,
    output logic              rx_valid,     // into the core
    output logic [PCW-1:0]    rx_ch,
    output logic [SW-1:0]     rx_data,
    input  logic              tx_valid,     // out of the core
    input  logic [PCW-1:0]    tx_ch,
    input  logic [SW-1:0]     tx_data
);

    localparam int NB  = P / 4;           // beats per frame
    localparam int FW  = 1 + 8 + SW;      // FIFO word: {first, tag, sample}
    localparam int RLW = $clog2(RX_FIFO) + 1;
    localparam int TLW = $clog2(TX_FIFO) + 1;

    // synthesis translate_off
    initial begin
        if (P < 4 || P > 256 || (P % 4) != 0)
            $fatal(1, "pcm_pool_link: P (%0d) must be a multiple of 4, 4..256", P);
        if (RX_FIFO < (LEAD + 1) * P + 1 || (1 << $clog2(RX_FIFO)) != RX_FIFO)
            $fatal(1, "pcm_pool_link: RX_FIFO (%0d) too small or not a power of 2", RX_FIFO);
        if (TX_FIFO < 2 * P || (1 << $clog2(TX_FIFO)) != TX_FIFO)
            $fatal(1, "pcm_pool_link: TX_FIFO (%0d) too small or not a power of 2", TX_FIFO);
        if (SW > 24)
            $fatal(1, "pcm_pool_link: SW (%0d) > 24", SW);
    end
    // synthesis translate_on

    function automatic logic [31:0] bin2gray(input logic [31:0] b);
        return b ^ (b >> 1);
    endfunction

    function automatic logic [31:0] gray2bin(input logic [31:0] g);
        logic [31:0] b;
        b[31] = g[31];
        for (int i = 30; i >= 0; i--) b[i] = b[i+1] ^ g[i];
        return b;
    endfunction

    // =========================================================================
    // mclk: the frame count, enable, the FIFOs' mclk sides
    // =========================================================================
    logic [31:0] fm;                                  // the last strobe's number
    (* DONT_TOUCH = "TRUE" *) logic [31:0] fm_gray;   // CDC launch (pcm_pool_link.xdc)
    (* DONT_TOUCH = "TRUE" *) logic en_q;           // enable on aclk (set below): the CDC launch
    (* ASYNC_REG = "TRUE" *) logic [1:0] en_m_s;
    logic        en_m;

    always_ff @(posedge mclk) begin
        if (!rst_n) begin
            fm      <= '0;
            fm_gray <= '0;
            en_m_s  <= '0;
        end else begin
            en_m_s <= {en_m_s[0], en_q};        // from aclk's register (pcm_pool_link.xdc)
            if (frame_i) begin
                fm      <= fm + 1'b1;
                fm_gray <= bin2gray(fm + 1'b1);
            end
        end
    end
    assign en_m = en_m_s[1];

    // ----- rx FIFO (aclk -> mclk) -----
    logic            rxq_wr, rxq_full, rxq_rd, rxq_empty;
    logic [FW-1:0]   rxq_wdata, rxq_rdata;
    logic [RLW-1:0]  rxq_wr_level, rxq_rd_level;

    async_fifo #(.WIDTH (FW), .DEPTH (RX_FIFO)) u_rxq (
        .wclk (aclk), .wrst_n (aresetn),
        .wr_en (rxq_wr), .wdata (rxq_wdata),
        .full (rxq_full), .wr_level (rxq_wr_level),
        .rclk (mclk), .rrst_n (rst_n),
        .rd_en (rxq_rd), .rdata (rxq_rdata),
        .empty (rxq_empty), .rd_level (rxq_rd_level)
    );

    // ----- tx FIFO (mclk -> aclk) -----
    logic            txq_wr, txq_full, txq_rd, txq_empty;
    logic [FW-1:0]   txq_wdata, txq_rdata;
    logic [TLW-1:0]  txq_wr_level, txq_rd_level;

    async_fifo #(.WIDTH (FW), .DEPTH (TX_FIFO)) u_txq (
        .wclk (mclk), .wrst_n (rst_n),
        .wr_en (txq_wr), .wdata (txq_wdata),
        .full (txq_full), .wr_level (txq_wr_level),
        .rclk (aclk), .rrst_n (aresetn),
        .rd_en (txq_rd), .rdata (txq_rdata),
        .empty (txq_empty), .rd_level (txq_rd_level)
    );

    // =========================================================================
    // mclk: into the core
    // =========================================================================
    logic            h_first;
    logic [7:0]      h_tag;
    logic [SW-1:0]   h_sample;
    assign {h_first, h_tag, h_sample} = rxq_rdata;

    // Signed distance from the head frame to the next strobe's frame: 0 = it
    // plays on the next strobe, < 0 = its strobe has passed (stale).
    logic [7:0]        next_tag;
    logic signed [7:0] h_dist;
    assign next_tag = 8'(fm + 1'b1);
    assign h_dist   = $signed(h_tag - next_tag);

    logic           bact;       // beats of a frame being sent
    logic [PCW:0]   bcnt;       // the next beat's port
    logic           playing;    // ... from the FIFO (else zeros)
    logic           dropping;   // a stale frame is being popped
    logic [PCW:0]   dcnt;
    logic           junk_q;

    logic play_ok, drop_ok, start_play, start_drop, junk_pop;
    // the word the next beat / drop step expects at the head
    assign play_ok = !rxq_empty && ((bcnt == '0) ? h_first : !h_first);
    assign drop_ok = !rxq_empty && ((dcnt == '0) ? h_first : !h_first);
    assign start_play = frame_i && en_m && !dropping && !rxq_empty && h_first &&
                        h_dist == 8'sd0 && rxq_rd_level >= RLW'(P);
    assign start_drop = !playing && !start_play && !dropping && !rxq_empty &&
                        h_first && h_dist < 8'sd0;
    assign junk_pop   = !playing && !dropping && !frame_i && !rxq_empty && !h_first;

    assign rxq_rd = (bact && playing && play_ok) || (dropping && drop_ok) || junk_pop;

    logic ev_late, ev_stale, ev_rxerr, ev_ovr;   // one-cycle event pulses (mclk)

    always_ff @(posedge mclk) begin
        if (!rst_n) begin
            bact     <= 1'b0;
            bcnt     <= '0;
            playing  <= 1'b0;
            dropping <= 1'b0;
            dcnt     <= '0;
            junk_q   <= 1'b0;
            rx_valid <= 1'b0;
            rx_ch    <= '0;
            rx_data  <= '0;
            ev_late  <= 1'b0;
            ev_stale <= 1'b0;
            ev_rxerr <= 1'b0;
        end else begin
            ev_late  <= 1'b0;
            ev_stale <= 1'b0;
            ev_rxerr <= 1'b0;
            junk_q   <= junk_pop;
            if (junk_pop && !junk_q) ev_rxerr <= 1'b1;

            // ----- beats: port bcnt in the cycle after this edge -----
            rx_valid <= bact;
            if (bact) begin
                rx_ch   <= bcnt[PCW-1:0];
                rx_data <= (playing && play_ok) ? h_sample : '0;
                if (playing && !play_ok) begin
                    playing  <= 1'b0;          // the rest of the frame is zeros
                    ev_rxerr <= 1'b1;
                end
                if (int'(bcnt) == P - 1) begin
                    bact    <= 1'b0;
                    playing <= 1'b0;
                end
                bcnt <= bcnt + 1'b1;
            end else begin
                rx_ch   <= '0;
                rx_data <= '0;
            end

            // ----- the strobe: start a frame (P = 4..256 < 256 cycles) -----
            if (frame_i) begin
                bact    <= 1'b1;
                bcnt    <= '0;
                playing <= start_play;
                if (!start_play && en_m) ev_late <= 1'b1;
            end

            // ----- dropping a stale frame -----
            if (start_drop) begin
                dropping <= 1'b1;
                dcnt     <= '0;
                ev_stale <= 1'b1;
            end else if (dropping) begin
                // the link pushes whole frames, so the rest of one comes: wait
                // for it while the FIFO is empty; stop at its last word, or at
                // another frame's first (never expected)
                if (drop_ok) begin
                    dcnt <= dcnt + 1'b1;
                    if (int'(dcnt) == P - 1) dropping <= 1'b0;
                end else if (!rxq_empty) begin
                    dropping <= 1'b0;
                end
            end
        end
    end

    // =========================================================================
    // mclk: out of the core
    // =========================================================================
    logic take;                     // this output frame goes into the FIFO
    logic take0;
    assign take0  = en_m && (int'(txq_wr_level) <= TX_FIFO - P);
    assign txq_wr = tx_valid && ((tx_ch == '0) ? take0 : take);
    assign txq_wdata = (tx_ch == '0) ? {1'b1, 8'(fm), tx_data} : {1'b0, 8'b0, tx_data};

    always_ff @(posedge mclk) begin
        if (!rst_n) begin
            take   <= 1'b0;
            ev_ovr <= 1'b0;
        end else begin
            ev_ovr <= 1'b0;
            if (tx_valid && tx_ch == '0) begin
                take <= take0;
                if (en_m && !take0) ev_ovr <= 1'b1;
            end
        end
    end

    // ----- events -> aclk: toggles -----
    (* DONT_TOUCH = "TRUE" *) logic [3:0] ev_tog;    // CDC launch (pcm_pool_link.xdc)
    always_ff @(posedge mclk) begin
        if (!rst_n) ev_tog <= '0;
        else        ev_tog <= ev_tog ^ {ev_ovr, ev_rxerr, ev_stale, ev_late};
    end

    // =========================================================================
    // aclk: the frame count, events, the interrupt
    // =========================================================================
    (* ASYNC_REG = "TRUE" *) logic [31:0] fm_s1, fm_s2;
    (* ASYNC_REG = "TRUE" *) logic [3:0]  ev_s1, ev_s2;
    logic [3:0]  ev_s3;
    logic [31:0] frames_prev;
    logic        tick;
    logic [15:0] irq_cnt;
    logic [$clog2(IRQ_W+1)-1:0] irq_w;

    always_ff @(posedge aclk) begin
        if (!aresetn) begin
            fm_s1 <= '0; fm_s2 <= '0; frames <= '0; frames_prev <= '0;
            ev_s1 <= '0; ev_s2 <= '0; ev_s3 <= '0;
            rx_late <= '0; rx_stale <= '0; rx_errors <= '0; tx_overruns <= '0;
            en_q <= 1'b0; irq_cnt <= '0; irq_w <= '0; irq <= 1'b0; irqs <= '0;
        end else begin
            fm_s1 <= fm_gray;
            fm_s2 <= fm_s1;
            frames      <= gray2bin(fm_s2);
            frames_prev <= frames;

            ev_s1 <= ev_tog;
            ev_s2 <= ev_s1;
            ev_s3 <= ev_s2;
            if (ev_s3[0] != ev_s2[0]) rx_late     <= rx_late + 1'b1;
            if (ev_s3[1] != ev_s2[1]) rx_stale    <= rx_stale + 1'b1;
            if (ev_s3[2] != ev_s2[2]) rx_errors   <= rx_errors + 1'b1;
            if (ev_s3[3] != ev_s2[3]) tx_overruns <= tx_overruns + 1'b1;

            en_q <= enable;
            if (irq_w != '0) irq_w <= irq_w - 1'b1;
            irq <= (irq_w != '0);
            if (enable && !en_q) begin
                irq_cnt <= irq_period;
            end else if (enable && tick && irq_period != '0) begin
                if (irq_cnt <= 16'd1) begin
                    irq_cnt <= irq_period;
                    irq_w   <= ($clog2(IRQ_W+1))'(IRQ_W);
                    irqs    <= irqs + 1'b1;
                end else begin
                    irq_cnt <= irq_cnt - 1'b1;
                end
            end
        end
    end
    assign tick = (frames != frames_prev);

    // The ring frame's byte address
    function automatic logic [AW-1:0] slot_addr(input logic [AW-1:0] base,
                                                 input logic [31:0]   f,
                                                 input logic [4:0]    lg);
        logic [31:0] mask;
        mask = (32'd1 << lg) - 1'b1;
        return base + (AW'(f & mask) << 10);
    endfunction

    // =========================================================================
    // aclk: the write channel, shared by the zeroing (rx) and the output (tx)
    // =========================================================================
    typedef enum logic [1:0] {W_IDLE, W_AW, W_DATA, W_RESP} wst_t;
    wst_t           wst;
    logic           w_tx;           // owner: 1 = tx, 0 = rx zeroing
    logic [7:0]     wbeat;
    logic           rx_wreq, tx_wreq, rx_wdone, tx_wdone;
    logic [AW-1:0]  rx_waddr, tx_waddr;
    logic [127:0]   tx_wbuf;
    logic           tx_whave;

    assign m_axi_awlen   = 8'(NB - 1);
    assign m_axi_awsize  = 3'd4;            // 16 bytes
    assign m_axi_awburst = 2'b01;           // INCR
    assign m_axi_awcache = 4'b0011;         // normal, non-cacheable, bufferable
    assign m_axi_awprot  = 3'b000;
    assign m_axi_awvalid = (wst == W_AW);
    assign m_axi_wstrb   = '1;
    assign m_axi_wlast   = (int'(wbeat) == NB - 1);
    assign m_axi_wvalid  = (wst == W_DATA) && (w_tx ? tx_whave : 1'b1);
    assign m_axi_wdata   = w_tx ? tx_wbuf : '0;
    assign m_axi_bready  = (wst == W_RESP);

    always_ff @(posedge aclk) begin
        if (!aresetn) begin
            wst <= W_IDLE; w_tx <= 1'b0; wbeat <= '0; m_axi_awaddr <= '0;
            rx_wdone <= 1'b0; tx_wdone <= 1'b0; wr_errors <= '0;
        end else begin
            rx_wdone <= 1'b0;
            tx_wdone <= 1'b0;
            case (wst)
                W_IDLE: begin
                    if (rx_wreq) begin
                        w_tx <= 1'b0; m_axi_awaddr <= rx_waddr; wst <= W_AW;
                    end else if (tx_wreq) begin
                        w_tx <= 1'b1; m_axi_awaddr <= tx_waddr; wst <= W_AW;
                    end
                end
                W_AW: if (m_axi_awready) begin wbeat <= '0; wst <= W_DATA; end
                W_DATA: if (m_axi_wvalid && m_axi_wready) begin
                    wbeat <= wbeat + 1'b1;
                    if (m_axi_wlast) wst <= W_RESP;
                end
                W_RESP: if (m_axi_bvalid) begin
                    if (m_axi_bresp != 2'b00) wr_errors <= wr_errors + 1'b1;
                    if (w_tx) tx_wdone <= 1'b1; else rx_wdone <= 1'b1;
                    wst <= W_IDLE;
                end
            endcase
        end
    end

    // =========================================================================
    // aclk: the fetcher (rx ring -> rx FIFO, then zeros over the ring frame)
    // =========================================================================
    typedef enum logic [2:0] {R_IDLE, R_AR, R_DATA, R_ZERO, R_ZWAIT} rst_t;
    rst_t          rst;
    logic [31:0]   rx_frame;        // the frame being fetched
    logic [127:0]  rbuf;
    logic          rhave;
    logic [1:0]    rlane;
    logic          rlast_q;
    logic [PCW:0]  rword;

    logic signed [31:0] ahead;      // rx_next - frames
    logic [31:0]        ring_frames;
    logic               zonly;      // this job only zeroes the slot (a skipped frame)
    assign ahead       = $signed(rx_next - frames);
    assign ring_frames = 32'd1 << ring_log2;

    assign m_axi_arlen   = 8'(NB - 1);
    assign m_axi_arsize  = 3'd4;
    assign m_axi_arburst = 2'b01;
    assign m_axi_arcache = 4'b0011;
    assign m_axi_arprot  = 3'b000;
    assign m_axi_arvalid = (rst == R_AR);
    assign m_axi_rready  = (rst == R_DATA) && !rhave;

    assign rxq_wr    = rhave;
    assign rxq_wdata = {(rword == '0), 8'(rx_frame), rbuf[rlane*32 +: SW]};
    assign rx_wreq   = (rst == R_ZERO);
    assign rx_waddr  = m_axi_araddr;

    always_ff @(posedge aclk) begin
        if (!aresetn) begin
            rst <= R_IDLE; rx_next <= '0; rx_frame <= '0; m_axi_araddr <= '0;
            rbuf <= '0; rhave <= 1'b0; rlane <= '0; rlast_q <= 1'b0; rword <= '0;
            rx_fetched <= '0; rx_skipped <= '0; rd_errors <= '0; zonly <= 1'b0;
        end else begin
            // serialise the held beat into the FIFO, one word per cycle
            if (rhave) begin
                rlane <= rlane + 1'b1;
                rword <= rword + 1'b1;
                if (rlane == 2'd3) rhave <= 1'b0;
            end

            case (rst)
                R_IDLE: begin
                    if (enable && !en_q) begin
                        rx_next <= frames + 1'b1;
                    end else if (enable) begin
                        if (ahead <= 0 && $signed(32'(1) - ahead) > $signed(ring_frames)) begin
                            // more than a ring behind: the last R frames cover
                            // every slot, so the ones before them need nothing
                            rx_skipped <= rx_skipped + (frames + 1'b1 - ring_frames - rx_next);
                            rx_next    <= frames + 1'b1 - ring_frames;
                        end else if (ahead <= 0) begin
                            // behind: frame rx_next's strobe has passed. It is
                            // not fetched, but its slot is still zeroed (a write
                            // only), so nothing a bridge wrote there can play a
                            // lap later; rx_next passes it only then.
                            rx_frame     <= rx_next;
                            m_axi_araddr <= slot_addr(rx_base, rx_next, ring_log2);
                            zonly        <= 1'b1;
                            rst          <= R_ZERO;
                        end else if (ahead <= LEAD) begin
                            rx_frame     <= rx_next;
                            m_axi_araddr <= slot_addr(rx_base, rx_next, ring_log2);
                            if (int'(rxq_wr_level) <= RX_FIFO - P) begin
                                zonly <= 1'b0;
                                rword <= '0;
                                rst   <= R_AR;
                            end else begin
                                zonly <= 1'b1;             // no room: zeroed, not fetched
                                rst   <= R_ZERO;
                            end
                        end
                    end
                end
                R_AR: if (m_axi_arready) begin rlast_q <= 1'b0; rst <= R_DATA; end
                R_DATA: begin
                    if (m_axi_rvalid && m_axi_rready) begin
                        rbuf    <= m_axi_rdata;
                        rhave   <= 1'b1;
                        rlane   <= '0;
                        rlast_q <= m_axi_rlast;
                        if (m_axi_rresp != 2'b00) rd_errors <= rd_errors + 1'b1;
                    end else if (rlast_q && !rhave) begin
                        rst <= R_ZERO;
                    end
                end
                // hold the request until the write channel takes it
                R_ZERO: if (wst == W_AW && !w_tx) rst <= R_ZWAIT;
                R_ZWAIT: if (rx_wdone) begin
                    if (zonly) rx_skipped <= rx_skipped + 1'b1;
                    else       rx_fetched <= rx_fetched + 1'b1;
                    rx_next    <= rx_frame + 1'b1;
                    rst        <= R_IDLE;
                end
                default: rst <= R_IDLE;
            endcase
        end
    end

    // =========================================================================
    // aclk: the writer (tx FIFO -> tx ring)
    // =========================================================================
    typedef enum logic [1:0] {T_IDLE, T_REQ, T_DATA, T_FLUSH} tst_t;
    tst_t          tst;
    logic [31:0]   tx_frame;
    logic [PCW:0]  tword;           // words of this frame taken (or zero-filled)
    logic [1:0]    tlane;
    logic          tbad;            // the frame wasn't whole: the rest is zeros

    logic          t_first;
    logic [7:0]    t_tag;
    logic [SW-1:0] t_sample;
    assign {t_first, t_tag, t_sample} = txq_rdata;

    logic t_ok;                     // the head is the word this frame expects
    assign t_ok = !txq_empty && ((tword == '0) ? t_first : !t_first);

    logic t_fill;                   // a lane is filled this cycle
    assign t_fill = (tst == T_DATA) && w_tx && (wst == W_DATA) && !tx_whave &&
                    int'(tword) < P;
    assign txq_rd = (t_fill && !tbad && t_ok) ||
                    (tst == T_FLUSH && t_ok) ||
                    (tst == T_IDLE && !txq_empty && !t_first);
    assign tx_wreq  = (tst == T_REQ);
    assign tx_waddr = slot_addr(tx_base, tx_frame, ring_log2);

    logic [31:0] t_full;            // the head frame's full number
    assign t_full = frames - 32'(8'(frames[7:0] - t_tag));

    always_ff @(posedge aclk) begin
        if (!aresetn) begin
            tst <= T_IDLE; tx_frame <= '0; tword <= '0; tlane <= '0; tbad <= 1'b0;
            tx_wbuf <= '0; tx_whave <= 1'b0;
            tx_last <= '0; tx_written <= '0; tx_dropped <= '0; tx_errors <= '0;
        end else begin
            if (m_axi_wvalid && m_axi_wready && w_tx) tx_whave <= 1'b0;
            case (tst)
                T_IDLE: begin
                    if (!txq_empty && t_first && int'(txq_rd_level) >= P) begin
                        tword <= '0;
                        tlane <= '0;
                        tbad  <= 1'b0;
                        if (enable) begin
                            tx_frame <= t_full;
                            tst      <= T_REQ;
                        end else begin
                            tx_dropped <= tx_dropped + 1'b1;
                            tst        <= T_FLUSH;
                        end
                    end else if (!txq_empty && !t_first) begin
                        tx_errors <= tx_errors + 1'b1;      // a word out of frame: popped
                    end
                end
                T_REQ: if (wst == W_AW && w_tx) tst <= T_DATA;
                T_DATA: begin
                    if (t_fill) begin
                        tx_wbuf[tlane*32 +: 32] <= (tbad || !t_ok) ? 32'd0 :
                                                   32'($signed(t_sample));
                        if (!tbad && !t_ok) begin
                            tbad      <= 1'b1;
                            tx_errors <= tx_errors + 1'b1;
                        end
                        tlane <= tlane + 1'b1;
                        tword <= tword + 1'b1;
                        if (tlane == 2'd3) tx_whave <= 1'b1;
                    end
                    if (tx_wdone) begin
                        tx_last    <= tx_frame;
                        tx_written <= tx_written + 1'b1;
                        tst        <= T_IDLE;
                    end
                end
                T_FLUSH: begin
                    if (t_ok) tword <= tword + 1'b1;
                    if (!t_ok || int'(tword) == P - 1) tst <= T_IDLE;
                end
            endcase
        end
    end

    assign busy = (rst != R_IDLE) || (tst == T_REQ) || (tst == T_DATA) || (wst != W_IDLE);

endmodule
