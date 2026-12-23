// -----------------------------------------------------------------------------
// tb_pcm_pool_link.sv
//
// pcm_pool_link (D3, the port pool's PL half) between a model of DDR behind
// an AXI4 slave and the core's port streams, on UNRELATED clocks: aclk
// 100 MHz, mclk 12.2919 MHz (the board's +324 ppm audio clock).
//
// The DDR model answers late and at random (address, data and response
// handshakes, read latency, gaps between beats) and checks the AXI rules the
// link must keep: VALID held until READY with its payload stable, bursts of
// P/4 beats of 16 bytes, INCR, 1 KB-aligned inside a ring (so never across a
// 4 KB page), WLAST on the last beat, all strobes, the zeroing writes all
// zero, nothing outside the rings, nothing at all while disabled.
//
// Every sample carries its identity: port p of ring frame f is
// {p + 1, f[15:0]}, so the checkers tell a wrong port, a frame from another
// lap of the ring, a stale frame and silence apart without a reference model.
// The top byte of every ring word is random: the link must ignore it.
//
//   bridge (aclk)  writes ring frame g while 2 <= g - rx_next <= 6 (2.3's
//                  rule, with a bridge's lead), and records what it wrote
//   rx checker     (mclk) frame f into the core is pattern(f) for every port
//                  if the bridge wrote f, else all zeros; where the DDR is
//                  slow it may also be zeros (late), never anything else
//   tx driver      (mclk) the output patch's stream, port 0 at cycle 100 after
//                  each strobe, so every frame crosses the next strobe (LF1)
//   tx checker     every tx burst is one whole frame, pattern'(p, g) sign-
//                  extended, at ring frame g mod R
//
// Phases: A disabled; B normal; C the bridge skips every 7th frame (zeros,
// not the frame from the last lap: the zero write-back); D the DDR answers
// reads after 2.4 frames (late and stale frames; then two quiet laps, so a
// skipped slot left unzeroed would show), then reads that pause half-way
// past their strobe (half a frame in the FIFO), then recovery; E the write
// channel stalls (output frames dropped whole, then recovery); F AXI error
// responses; G disable (busy clears, no traffic, zeros); H enable again with
// other bases and a 32-frame ring. The run is long enough to wrap the 8-bit
// frame tags.
// -----------------------------------------------------------------------------
`timescale 1ns / 1ps

module tb_pcm_pool_link;

    localparam int P    = 192;
    localparam int SW   = 24;
    localparam int AW   = 49;
    localparam int NB   = P / 4;
    localparam int LEAD = 2;
    localparam int IRQ_W = 16;
    localparam int PCW  = $clog2(P);
    localparam logic [31:0] CANARY = 32'hC0DE_CAFE;

    // ----- clocks: unrelated on purpose -----
    logic aclk = 0, mclk = 0;
    always #5.000  aclk = ~aclk;          // 100 MHz
    always #40.677 mclk = ~mclk;          // 12.2919 MHz

    logic aresetn = 0, rst_n = 0;

    // ----- frame strobe: one mclk pulse every 256 cycles -----
    logic [7:0] fcnt = 0;
    logic       frame_i;
    always_ff @(posedge mclk) fcnt <= rst_n ? fcnt + 1'b1 : '0;
    assign frame_i = rst_n && (fcnt == 8'd0);

    // ----- DUT -----
    logic [AW-1:0] araddr, awaddr;
    logic [7:0]    arlen, awlen;
    logic [2:0]    arsize, awsize, arprot, awprot;
    logic [1:0]    arburst, awburst, rresp, bresp;
    logic [3:0]    arcache, awcache;
    logic          arvalid, arready, rlast, rvalid, rready;
    logic          awvalid, awready, wlast, wvalid, wready, bvalid, bready;
    logic [127:0]  rdata, wdata;
    logic [15:0]   wstrb;

    logic          enable = 0;
    logic [AW-1:0] rx_base, tx_base;
    logic [4:0]    ring_log2;
    logic [15:0]   irq_period;
    logic          irq, busy;
    logic [31:0]   frames, rx_next, tx_last, irqs, rx_fetched, rx_skipped,
                   tx_written, tx_dropped, rd_errors, wr_errors, rx_late,
                   rx_stale, rx_errors, tx_overruns, tx_errors;

    logic           rxs_valid, txs_valid = 0;
    logic [PCW-1:0] rxs_ch, txs_ch = '0;
    logic [SW-1:0]  rxs_data, txs_data = '0;

    pcm_pool_link #(.P (P), .SW (SW), .AW (AW), .LEAD (LEAD), .IRQ_W (IRQ_W)) dut (
        .aclk (aclk), .aresetn (aresetn),
        .m_axi_araddr (araddr), .m_axi_arlen (arlen), .m_axi_arsize (arsize),
        .m_axi_arburst (arburst), .m_axi_arcache (arcache), .m_axi_arprot (arprot),
        .m_axi_arvalid (arvalid), .m_axi_arready (arready),
        .m_axi_rdata (rdata), .m_axi_rresp (rresp), .m_axi_rlast (rlast),
        .m_axi_rvalid (rvalid), .m_axi_rready (rready),
        .m_axi_awaddr (awaddr), .m_axi_awlen (awlen), .m_axi_awsize (awsize),
        .m_axi_awburst (awburst), .m_axi_awcache (awcache), .m_axi_awprot (awprot),
        .m_axi_awvalid (awvalid), .m_axi_awready (awready),
        .m_axi_wdata (wdata), .m_axi_wstrb (wstrb), .m_axi_wlast (wlast),
        .m_axi_wvalid (wvalid), .m_axi_wready (wready),
        .m_axi_bresp (bresp), .m_axi_bvalid (bvalid), .m_axi_bready (bready),
        .enable (enable), .rx_base (rx_base), .tx_base (tx_base),
        .ring_log2 (ring_log2), .irq_period (irq_period), .irq (irq),
        .frames (frames), .rx_next (rx_next), .tx_last (tx_last), .irqs (irqs),
        .rx_fetched (rx_fetched), .rx_skipped (rx_skipped),
        .tx_written (tx_written), .tx_dropped (tx_dropped),
        .rd_errors (rd_errors), .wr_errors (wr_errors),
        .rx_late (rx_late), .rx_stale (rx_stale), .rx_errors (rx_errors),
        .tx_overruns (tx_overruns), .tx_errors (tx_errors), .busy (busy),
        .mclk (mclk), .rst_n (rst_n), .frame_i (frame_i),
        .rx_valid (rxs_valid), .rx_ch (rxs_ch), .rx_data (rxs_data),
        .tx_valid (txs_valid), .tx_ch (txs_ch), .tx_data (txs_data)
    );

    // The stream into the core: every port once per frame, cycles 1 .. P.
    int mon_errors, mon_frames;
    pcm_stream_monitor #(.N (P), .FIRST_BEAT (1), .LAST_BEAT (P), .CONTIGUOUS (1),
                         .NAME ("rx ports")) u_mon (
        .clk (mclk), .rst_n (rst_n), .frame_i (frame_i),
        .s_valid (rxs_valid), .s_ch (rxs_ch), .errors (mon_errors), .frames (mon_frames)
    );

    int errors = 0;
    task automatic fail(input string msg);
        if (errors < 30) $display("ERROR %0t: %s", $time, msg);
        errors++;
    endtask

    function automatic logic [SW-1:0] pat(input int p, input int f);   // rx
        return {8'(p + 1), 16'(f)};
    endfunction
    function automatic logic [SW-1:0] tpat(input int p, input int f);  // tx
        return {8'(255 - p), 16'(f)};
    endfunction

    // =========================================================================
    // DDR: words by address, the two rings, the AXI slave
    // =========================================================================
    logic [31:0] mem [longint];         // byte address >> 2
    int R = 16;                         // ring frames, as set in ring_log2

    function automatic logic [31:0] mrd(input longint a);
        return mem.exists(a >> 2) ? mem[a >> 2] : 32'hBAD0_BAD0;
    endfunction

    function automatic bit in_ring(input longint a, input longint base, input int r);
        return a >= base && a < base + longint'(r) * 1024;
    endfunction

    // A ring as the driver hands it over: ports zeroed (dma_alloc_coherent
    // zeroes), the unused slots marked so that any write to them shows.
    task automatic fill_canaries(input longint base, input int r);
        for (int s = 0; s < r; s++)
            for (int k = 0; k < 256; k++)
                mem[(base + s * 1024 + k * 4) >> 2] = (k < P) ? 32'd0 : CANARY;
    endtask

    task automatic check_canaries(input longint base, input int r, input string name);
        int bad = 0;
        for (int s = 0; s < r; s++)
            for (int k = P; k < 256; k++)
                if (mrd(base + s * 1024 + k * 4) != CANARY) bad++;
        if (bad) fail($sformatf("%s ring: %0d unused slots overwritten", name, bad));
    endtask

    // knobs
    int  aready_pct = 60, wready_pct = 70, rgap_pct = 25;
    int  rd_lat_min = 2, rd_lat_max = 40, slow_lat = 0, slow_jit = 0;
    int  mid_stall_pct = 0, mid_stall_len = 4500;   // a pause after beat 24
    int  b_delay_max = 20;
    bit  wstall = 0;
    bit  err_rd_next = 0, err_wr_next = 0;
    bit  traffic_forbidden = 0;
    int  traffic_seen = 0;

    // ----- read slave -----
    int     r_st = 0, r_wait = 0, r_beat = 0;
    bit     r_paused = 0;
    longint r_addr;
    bit     r_err;
    always @(posedge aclk) begin
        if (!aresetn) begin
            arready <= 0; rvalid <= 0; rlast <= 0; rresp <= 0; rdata <= '0; r_st = 0;
        end else case (r_st)
            0: begin
                if (arvalid && arready) begin
                    r_addr = longint'(araddr);
                    r_err  = err_rd_next; err_rd_next = 0;
                    r_wait = slow_lat ? $urandom_range(slow_lat + slow_jit, slow_lat - slow_jit)
                                      : $urandom_range(rd_lat_max, rd_lat_min);
                    r_beat = 0; r_paused = 0;
                    arready <= 0;
                    r_st = 1;
                end else begin
                    arready <= ($urandom_range(99) < aready_pct);
                end
            end
            1: if (--r_wait <= 0) r_st = 2;
            4: if (--r_wait <= 0) r_st = 2;     // the mid-burst pause
            2: begin
                if (rvalid && rready) begin r_beat++; rvalid <= 0; end
                if (r_beat == NB) begin
                    rlast <= 0; r_st = 0;
                end else if (!(rvalid && !rready)) begin       // no beat waiting
                    if (r_beat == 24 && !r_paused && $urandom_range(99) < mid_stall_pct) begin
                        rvalid <= 0; r_paused = 1; r_wait = mid_stall_len; r_st = 4;
                    end else if ($urandom_range(99) < rgap_pct) begin
                        rvalid <= 0;                           // a gap
                    end else begin
                        for (int k = 0; k < 4; k++)
                            rdata[k*32 +: 32] <= mrd(r_addr + r_beat * 16 + k * 4);
                        rresp  <= r_err ? 2'b10 : 2'b00;
                        rlast  <= (r_beat == NB - 1);
                        rvalid <= 1;
                    end
                end
            end
        endcase
    end

    // ----- write slave -----
    int     aw_st = 0, w_beat = 0, b_wait = 0;
    longint w_addr;
    bit     w_err;
    logic [31:0] w_words [P];
    always @(posedge aclk) begin
        if (!aresetn) begin
            awready <= 0; wready <= 0; bvalid <= 0; bresp <= 0; aw_st = 0;
        end else case (aw_st)
            0: begin
                if (awvalid && awready) begin
                    w_addr = longint'(awaddr);
                    w_err  = err_wr_next; err_wr_next = 0;
                    w_beat = 0;
                    awready <= 0;
                    wready  <= !wstall && ($urandom_range(99) < wready_pct);
                    aw_st = 1;
                end else begin
                    awready <= !wstall && ($urandom_range(99) < aready_pct);
                end
            end
            1: begin
                if (wvalid && wready) begin
                    for (int k = 0; k < 4; k++) begin
                        mem[(w_addr + w_beat * 16 + k * 4) >> 2] = wdata[k*32 +: 32];
                        w_words[w_beat * 4 + k] = wdata[k*32 +: 32];
                    end
                    if (wstrb != '1) fail("WSTRB not all ones");
                    if (wlast != (w_beat == NB - 1)) fail($sformatf("WLAST %0d on beat %0d", wlast, w_beat));
                    w_beat++;
                    if (w_beat == NB) begin
                        wready <= 0;
                        b_wait = $urandom_range(b_delay_max, 1);
                        check_write_burst(w_addr);
                        aw_st = 2;
                    end else begin
                        wready <= !wstall && ($urandom_range(99) < wready_pct);
                    end
                end else begin
                    wready <= !wstall && ($urandom_range(99) < wready_pct);
                end
            end
            2: begin
                if (--b_wait <= 0) begin bvalid <= 1; bresp <= w_err ? 2'b10 : 2'b00; aw_st = 3; end
            end
            3: if (bvalid && bready) begin bvalid <= 0; aw_st = 0; end
        endcase
    end

    // ----- the AXI rules -----
    logic [AW-1:0] araddr_q, awaddr_q;
    logic [127:0]  wdata_q;
    logic          arv_q = 0, awv_q = 0, wv_q = 0, wlast_q;
    always @(posedge aclk) if (aresetn) begin
        if (arv_q && !(arvalid && araddr == araddr_q)) fail("ARVALID dropped or ARADDR changed before ARREADY");
        if (awv_q && !(awvalid && awaddr == awaddr_q)) fail("AWVALID dropped or AWADDR changed before AWREADY");
        if (wv_q && !(wvalid && wdata == wdata_q && wlast == wlast_q)) fail("WVALID dropped or W changed before WREADY");
        arv_q <= arvalid && !arready;  araddr_q <= araddr;
        awv_q <= awvalid && !awready;  awaddr_q <= awaddr;
        wv_q  <= wvalid && !wready;    wdata_q  <= wdata;  wlast_q <= wlast;

        // a response still coming counts too: busy must cover it
        if (arvalid || awvalid || wvalid || rvalid || bvalid) begin
            traffic_seen++;
            if (traffic_forbidden && traffic_seen < 5) fail("AXI traffic while disabled");
        end
        if (arvalid && arready) begin
            if (arlen != NB - 1 || arsize != 3'd4 || arburst != 2'b01)
                fail($sformatf("AR burst len %0d size %0d burst %0d", arlen, arsize, arburst));
            if (araddr[9:0] != 0 || !in_ring(araddr, rx_base, R))
                fail($sformatf("AR address %h not a frame of the rx ring", araddr));
        end
        if (awvalid && awready) begin
            if (awlen != NB - 1 || awsize != 3'd4 || awburst != 2'b01)
                fail($sformatf("AW burst len %0d size %0d burst %0d", awlen, awsize, awburst));
            if (awaddr[9:0] != 0 || !(in_ring(awaddr, rx_base, R) || in_ring(awaddr, tx_base, R)))
                fail($sformatf("AW address %h not a frame of either ring", awaddr));
        end
    end

    // ----- what the writes carried -----
    int zero_writes = 0, tx_bursts = 0, tx_gaps = 0;
    int tx_prev = -1;
    bit tx_strict = 0;
    task automatic check_write_burst(input longint a);
        if (in_ring(a, rx_base, R)) begin
            for (int k = 0; k < P; k++)
                if (w_words[k] != 0) begin fail($sformatf("zeroing write at %h word %0d = %h", a, k, w_words[k])); break; end
            zero_writes++;
        end else begin
            int g, slot;
            g    = int'(w_words[0][15:0]);
            slot = int'((a - tx_base) / 1024);
            if ((g % R) != slot) fail($sformatf("tx frame %0d written to slot %0d", g, slot));
            for (int p = 0; p < P; p++)
                if (w_words[p] != 32'($signed(tpat(p, g)))) begin
                    fail($sformatf("tx frame %0d port %0d = %h, want %h", g, p, w_words[p],
                                   32'($signed(tpat(p, g)))));
                    break;
                end
            if (tx_strict && tx_prev >= 0 && g != ((tx_prev + 1) & 16'hFFFF)) tx_gaps++;
            tx_prev = g;
            tx_bursts++;
        end
    endtask

    // =========================================================================
    // the bridge: writes the rx ring ahead of the link
    // =========================================================================
    bit  sw_on = 0;
    int  sw_g;
    int  skip_mod = 0;                  // phase C: frames g % skip_mod == 0 not written
    bit  written [int];
    int  sw_written = 0, sw_skipped = 0;
    always @(posedge aclk) if (aresetn && sw_on && enable && rx_next != 0) begin
        int d;
        d = int'($signed(32'(sw_g) - rx_next));
        if (d < 2) begin
            sw_g = int'(rx_next) + 2;               // fell behind: those frames are lost
        end else if (d <= 6) begin
            if (skip_mod && (sw_g % skip_mod) == 0) begin
                written[sw_g] = 0;
                sw_skipped++;
            end else begin
                for (int p = 0; p < P; p++)
                    mem[(longint'(rx_base) + (sw_g % R) * 1024 + p * 4) >> 2] =
                        {8'($urandom), pat(p, sw_g)};
                written[sw_g] = 1;
                sw_written++;
            end
            sw_g++;
        end
    end

    // =========================================================================
    // mclk: the frames into the core, and the output stream
    // =========================================================================
    int  tb_fm = 0;                     // the last strobe's number (= dut.fm)
    bit  strict = 0;                    // the DDR is quick: no late frames allowed
    int  played = 0, zeros = 0, wrong = 0;
    logic [SW-1:0] got [P];
    int  cur_f;
    always @(posedge mclk) if (rst_n) begin
        if (frame_i) tb_fm++;
        if (rxs_valid) begin
            got[rxs_ch] = rxs_data;
            if (rxs_ch == 0) cur_f = tb_fm;
            if (int'(rxs_ch) == P - 1) begin
                bit all_zero, all_pat, wr;
                all_zero = 1; all_pat = 1;
                wr = written.exists(cur_f) && written[cur_f];
                for (int p = 0; p < P; p++) begin
                    if (got[p] != 0) all_zero = 0;
                    if (got[p] != pat(p, cur_f)) all_pat = 0;
                end
                if (all_zero) begin
                    zeros++;
                    if (strict && wr) fail($sformatf("frame %0d: zeros, but the bridge wrote it in time", cur_f));
                end else if (all_pat && wr) begin
                    played++;
                end else begin
                    wrong++;
                    fail($sformatf("frame %0d: port 0 = %h, port %0d = %h (written %0d): not this frame and not silence",
                                   cur_f, got[0], P - 1, got[P-1], wr));
                end
            end
        end
    end

    // The output patch: port 0 at cycle 100 after each strobe, 192 beats.
    // The tag the link reads is the strobe count at the port-0 beat, before
    // the strobe at cycle 256 moves it: tb_fm at cycle 100. The frame goes on
    // across that strobe (beats 156 .. 191 are after it).
    int tx_cyc = -1, tx_beat = -1, tag_f = 0;
    always @(posedge mclk) begin
        if (!rst_n) begin
            txs_valid <= 0; tx_cyc = -1; tx_beat = -1;
        end else begin
            if (frame_i) tx_cyc = 0; else if (tx_cyc >= 0) tx_cyc++;
            if (tx_cyc == 100) begin tx_beat = 0; tag_f = tb_fm; end
            if (tx_beat >= 0 && tx_beat < P) begin
                txs_valid <= 1;
                txs_ch    <= PCW'(tx_beat);
                txs_data  <= tpat(tx_beat, tag_f);
                tx_beat++;
            end else begin
                txs_valid <= 0;
                tx_beat = -1;
            end
        end
    end

    // ----- the interrupt -----
    int irq_edges = 0, irq_hi = 0, irq_short = 0;
    logic irq_q = 0;
    always @(posedge aclk) begin
        irq_q <= irq;
        if (irq && !irq_q) irq_edges++;
        if (irq) irq_hi++;
        if (!irq && irq_q && irq_hi != IRQ_W) irq_short++;
        if (!irq) irq_hi = 0;
    end

    // =========================================================================
    // the phases
    // =========================================================================
    task automatic wait_frames(input int n);
        repeat (n) @(posedge frame_i);
        @(posedge mclk);
    endtask

    task automatic set_ring(input longint rb, input longint tb, input int lg);
        rx_base   = AW'(rb);
        tx_base   = AW'(tb);
        ring_log2 = 5'(lg);
        R         = 1 << lg;
        fill_canaries(rb, R);
        fill_canaries(tb, R);
    endtask

    int z0, p0, late0, stale0, skip0, ovr0, rde0, wre0, irq0, fr0, txw0;
    task automatic mark();
        z0 = zeros; p0 = played; late0 = rx_late; stale0 = rx_stale; skip0 = rx_skipped;
        ovr0 = tx_overruns; rde0 = rd_errors; wre0 = wr_errors; irq0 = irq_edges;
        fr0 = tb_fm; txw0 = tx_bursts;
    endtask

    initial begin
        set_ring(64'h0_1000_0000, 64'h0_2000_0000, 4);
        irq_period = 16'd4;

        repeat (20) @(posedge mclk);
        aresetn = 1; rst_n = 1;

        // ---- A: disabled ----
        traffic_forbidden = 1; traffic_seen = 0;
        wait_frames(20);
        if (traffic_seen) fail($sformatf("A: %0d cycles of AXI traffic while disabled", traffic_seen));
        if (played || wrong || zeros < 18) fail($sformatf("A: played %0d wrong %0d zeros %0d", played, wrong, zeros));
        if (rx_late || tx_overruns || irqs) fail("A: counters moved while disabled");
        if (int'(frames) < 19) fail($sformatf("A: frames %0d", frames));
        $display("A disabled   : %0d frames of zeros, no AXI traffic, frames = %0d", zeros, frames);
        traffic_forbidden = 0;

        // ---- B: normal ----
        @(posedge aclk); enable = 1; sw_on = 1;
        @(posedge aclk); sw_g = int'(rx_next) + 2;
        wait_frames(8);
        strict = 1; tx_strict = 1; mark();
        wait_frames(80);
        if (zeros != z0 || played - p0 != 80)
            fail($sformatf("B: %0d played, %0d zeros in 80 frames", played - p0, zeros - z0));
        if (rx_late != late0 || rx_stale != stale0 || rx_errors || tx_errors || tx_overruns != ovr0)
            fail($sformatf("B: late %0d stale %0d rxerr %0d txerr %0d ovr %0d",
                           rx_late - late0, rx_stale - stale0, rx_errors, tx_errors, tx_overruns - ovr0));
        if (tx_bursts - txw0 < 78 || tx_gaps) fail($sformatf("B: %0d tx frames, %0d gaps", tx_bursts - txw0, tx_gaps));
        if (irq_edges - irq0 < 19 || irq_edges - irq0 > 21 || irq_short || irq_edges != int'(irqs))
            fail($sformatf("B: %0d interrupts in 80 frames (want 20), %0d short, irqs %0d",
                           irq_edges - irq0, irq_short, irqs));
        $display("B normal     : %0d frames played, %0d tx frames, %0d interrupts, rx_next - frames = %0d",
                 played - p0, tx_bursts - txw0, irq_edges - irq0, int'(rx_next - frames));

        // ---- C: the bridge skips every 7th frame ----
        skip_mod = 7; mark();
        wait_frames(70);
        skip_mod = 0;
        wait_frames(8);
        if (zeros - z0 < 9 || zeros - z0 > 13)
            fail($sformatf("C: %0d frames of zeros (want the ~11 the bridge skipped)", zeros - z0));
        if (rx_late != late0) fail("C: late frames");
        $display("C skips      : %0d skipped frames came out as zeros, %0d played", zeros - z0, played - p0);

        // ---- D: the DDR answers reads after 2.4 frames ----
        // Then the bridge goes quiet for two ring laps: the frames the link
        // skipped while behind had been written by the bridge, so any of
        // their slots left unzeroed would play its old frame a lap later.
        strict = 0; mark();
        slow_lat = 5000;
        wait_frames(30);
        slow_lat = 0; sw_on = 0;
        wait_frames(2 * 16);
        sw_on = 1;
        wait_frames(10);
        if (rx_late - late0 < 10) fail($sformatf("D: only %0d late frames", rx_late - late0));
        if (rx_stale - stale0 + rx_skipped - skip0 == 0) fail("D: nothing stale or skipped");
        $display("D slow DDR   : late +%0d, stale +%0d, skipped +%0d; then two quiet laps of zeros",
                 rx_late - late0, rx_stale - stale0, rx_skipped - skip0);
        // ... then some reads pause half-way for 2.2 frames: such a frame's
        // first half is in the FIFO at its strobe, so it must be late (and
        // then dropped whole once the rest comes), never start playing.
        mark();
        mid_stall_pct = 15; mid_stall_len = 4500;
        wait_frames(60);
        mid_stall_pct = 0;
        wait_frames(10);
        if (played - p0 == 0 || rx_late - late0 == 0 || rx_stale - stale0 == 0)
            fail($sformatf("D2: played %0d, late %0d, stale %0d (want some of each)",
                           played - p0, rx_late - late0, rx_stale - stale0));
        $display("D2 half-in   : played %0d, late +%0d, stale +%0d, skipped +%0d",
                 played - p0, rx_late - late0, rx_stale - stale0, rx_skipped - skip0);
        strict = 1; mark();
        wait_frames(30);
        if (zeros != z0 || played - p0 != 30) fail($sformatf("D: no recovery: %0d played, %0d zeros", played - p0, zeros - z0));

        // ---- E: the write channel stalls ----
        strict = 0; tx_strict = 0; mark();
        wstall = 1;
        wait_frames(20);
        wstall = 0;
        wait_frames(10);
        if (tx_overruns - ovr0 < 10) fail($sformatf("E: only %0d output frames dropped", tx_overruns - ovr0));
        $display("E tx stall   : %0d output frames dropped whole", tx_overruns - ovr0);
        strict = 1; tx_strict = 1; tx_gaps = 0; tx_prev = -1; mark();
        wait_frames(30);
        if (zeros != z0 || tx_bursts - txw0 < 28 || tx_gaps || tx_overruns != ovr0)
            fail($sformatf("E: no recovery: %0d zeros, %0d tx frames, %0d gaps, ovr +%0d",
                           zeros - z0, tx_bursts - txw0, tx_gaps, tx_overruns - ovr0));
        $display("E recovery   : %0d output frames written in order, 30 frames played", tx_bursts - txw0);

        // ---- F: AXI error responses ----
        mark();
        @(posedge aclk); err_rd_next = 1; err_wr_next = 1;
        wait_frames(4);
        if (rd_errors - rde0 != NB || wr_errors - wre0 != 1)
            fail($sformatf("F: rd_errors +%0d (want %0d), wr_errors +%0d (want 1)",
                           rd_errors - rde0, NB, wr_errors - wre0));
        wait_frames(4);
        $display("F errors     : rd_errors +%0d, wr_errors +%0d, audio went on", rd_errors - rde0, wr_errors - wre0);

        // ---- G: disable ----
        // Disabled just as an output burst starts, with slow write responses:
        // busy must cover the burst and its response; once it clears, nothing
        // moves, not even a response.
        strict = 0; sw_on = 0; b_delay_max = 300;
        @(posedge aclk iff (awvalid && awready && in_ring(awaddr, tx_base, R)));
        enable = 0;
        fork
            begin wait (!busy); end
            begin repeat (20000) @(posedge aclk); fail("G: busy did not clear"); end
        join_any
        disable fork;
        traffic_forbidden = 1; traffic_seen = 0;
        wait_frames(1);
        mark();
        wait_frames(20);
        b_delay_max = 20;
        if (traffic_seen) fail($sformatf("G: %0d cycles of AXI traffic after disable", traffic_seen));
        if (played != p0 || zeros - z0 != 20 || rx_late != late0)
            fail($sformatf("G: played +%0d, zeros +%0d, late +%0d", played - p0, zeros - z0, rx_late - late0));
        traffic_forbidden = 0;
        $display("G disabled   : busy cleared, no traffic, %0d frames of zeros, tx_dropped %0d", zeros - z0, tx_dropped);

        // ---- H: enable again: other bases, a 32-frame ring ----
        check_canaries(64'h0_1000_0000, 16, "rx (16)");
        check_canaries(64'h0_2000_0000, 16, "tx (16)");
        set_ring(64'h0_3000_0400, 64'h0_4000_0000, 5);   // rx base 1 KB aligned, not 4 KB
        tx_prev = -1; tx_gaps = 0;
        @(posedge aclk); enable = 1; sw_on = 1;
        @(posedge aclk); sw_g = int'(rx_next) + 2;
        wait_frames(8);
        strict = 1; tx_strict = 1; mark();
        wait_frames(60);
        if (zeros != z0 || played - p0 != 60 || tx_gaps || tx_bursts - txw0 < 58)
            fail($sformatf("H: %0d played, %0d zeros, %0d tx frames, %0d gaps",
                           played - p0, zeros - z0, tx_bursts - txw0, tx_gaps));
        check_canaries(64'h0_3000_0400, 32, "rx (32)");
        check_canaries(64'h0_4000_0000, 32, "tx (32)");
        $display("H re-enable  : R = 32, %0d frames played, %0d tx frames, %0d zeroing writes in all",
                 played - p0, tx_bursts - txw0, zero_writes);

        if (tb_fm < 300) fail($sformatf("only %0d frames: the 8-bit tags never wrapped", tb_fm));
        if (wrong) fail($sformatf("%0d frames carried the wrong data", wrong));
        if (rx_errors || tx_errors) fail($sformatf("rx_errors %0d tx_errors %0d", rx_errors, tx_errors));
        if (mon_errors) fail($sformatf("the rx port stream broke its contract %0d times", mon_errors));
        $display("totals       : %0d strobes, %0d played, %0d zeros, %0d tx frames, bridge wrote %0d",
                 tb_fm, played, zeros, tx_bursts, sw_written);

        if (errors == 0) $display("PASS tb_pcm_pool_link");
        else             $display("FAIL tb_pcm_pool_link: %0d error(s)", errors);
        $finish;
    end

    initial begin
        #40ms;
        $display("FAIL tb_pcm_pool_link: timeout");
        $finish;
    end

endmodule
