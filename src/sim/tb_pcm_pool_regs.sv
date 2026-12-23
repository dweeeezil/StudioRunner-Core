// -----------------------------------------------------------------------------
// tb_pcm_pool_regs.sv
//
// D3 (2026-12-22): pcm_pool_regs_axil, the pool link's two windows, alone.
// Checks: both headers (ID, CONFIG); poolctl's reset values and that every
// control word lands on its output (ENABLE, both 49-bit bases split over
// two words, RING_LOG2, IRQ_PERIOD) and reads back; STATE follows enable and
// busy; every poolstat word shows its own counter (each driven with a
// different value, so a swapped pair shows); poolstat's writable word
// changes no control.
// -----------------------------------------------------------------------------
`timescale 1ns / 1ps

module tb_pcm_pool_regs;
    localparam int AW = 49;
    logic aclk = 0, aresetn = 0;
    always #5 aclk = ~aclk;

    // two AXI4-Lite masters: 0 = poolctl, 1 = poolstat
    logic [11:0] awaddr [2], araddr [2];
    logic [31:0] wdata [2], rdata [2];
    logic [1:0]  bresp [2], rresp [2];
    logic awvalid [2], awready [2], wvalid [2], wready [2], bvalid [2], bready [2];
    logic arvalid [2], arready [2], rvalid [2], rready [2];
    initial for (int i = 0; i < 2; i++) begin
        awaddr[i] = 0; araddr[i] = 0; wdata[i] = 0;
        awvalid[i] = 0; wvalid[i] = 0; bready[i] = 0; arvalid[i] = 0; rready[i] = 0;
    end

    logic           enable, busy = 0;
    logic [AW-1:0]  rx_base, tx_base;
    logic [4:0]     ring_log2;
    logic [15:0]    irq_period;
    logic [31:0]    cnt [15];
    initial for (int i = 0; i < 15; i++) cnt[i] = 32'h1000_0000 * (i + 1) + 32'h0101 * i;

    pcm_pool_regs_axil #(.P (192), .AW (AW)) dut (
        .aclk, .aresetn,
        .c_axi_awaddr (awaddr[0]), .c_axi_awvalid (awvalid[0]), .c_axi_awready (awready[0]),
        .c_axi_wdata (wdata[0]), .c_axi_wstrb (4'hF), .c_axi_wvalid (wvalid[0]), .c_axi_wready (wready[0]),
        .c_axi_bresp (bresp[0]), .c_axi_bvalid (bvalid[0]), .c_axi_bready (bready[0]),
        .c_axi_araddr (araddr[0]), .c_axi_arvalid (arvalid[0]), .c_axi_arready (arready[0]),
        .c_axi_rdata (rdata[0]), .c_axi_rresp (rresp[0]), .c_axi_rvalid (rvalid[0]), .c_axi_rready (rready[0]),
        .s_axi_awaddr (awaddr[1]), .s_axi_awvalid (awvalid[1]), .s_axi_awready (awready[1]),
        .s_axi_wdata (wdata[1]), .s_axi_wstrb (4'hF), .s_axi_wvalid (wvalid[1]), .s_axi_wready (wready[1]),
        .s_axi_bresp (bresp[1]), .s_axi_bvalid (bvalid[1]), .s_axi_bready (bready[1]),
        .s_axi_araddr (araddr[1]), .s_axi_arvalid (arvalid[1]), .s_axi_arready (arready[1]),
        .s_axi_rdata (rdata[1]), .s_axi_rresp (rresp[1]), .s_axi_rvalid (rvalid[1]), .s_axi_rready (rready[1]),
        .enable, .rx_base, .tx_base, .ring_log2, .irq_period,
        .frames (cnt[0]), .rx_next (cnt[1]), .tx_last (cnt[2]), .irqs (cnt[3]),
        .rx_fetched (cnt[4]), .rx_skipped (cnt[5]), .rx_late (cnt[6]), .rx_stale (cnt[7]),
        .rx_errors (cnt[8]), .tx_written (cnt[9]), .tx_dropped (cnt[10]), .tx_overruns (cnt[11]),
        .tx_errors (cnt[12]), .rd_errors (cnt[13]), .wr_errors (cnt[14]), .busy);

    int errors = 0;
    task automatic check(input string what, input logic [63:0] got, input logic [63:0] exp);
        if (got !== exp) begin
            errors++;
            $display("  FAIL %s: got 0x%0h, expected 0x%0h", what, got, exp);
        end
    endtask

    task automatic wr(input int w, input logic [11:0] a, input logic [31:0] v);
        @(posedge aclk);
        awaddr[w] <= a; awvalid[w] <= 1; wdata[w] <= v; wvalid[w] <= 1; bready[w] <= 1;
        do @(posedge aclk); while (!(awready[w] && wready[w]));
        awvalid[w] <= 0; wvalid[w] <= 0;
        while (!bvalid[w]) @(posedge aclk);
        @(posedge aclk);
        bready[w] <= 0;
    endtask

    task automatic rd(input int w, input logic [11:0] a, output logic [31:0] v);
        @(posedge aclk);
        araddr[w] <= a; arvalid[w] <= 1; rready[w] <= 1;
        do @(posedge aclk); while (!arready[w]);
        arvalid[w] <= 0;
        while (!rvalid[w]) @(posedge aclk);
        v = rdata[w];
        @(posedge aclk);
        rready[w] <= 0;
    endtask

    initial begin
        logic [31:0] r;
        logic [AW-1:0] rxb, txb;
        repeat (4) @(posedge aclk);
        aresetn = 1;
        repeat (2) @(posedge aclk);

        rd(0, 12'h000, r); check("poolctl ID", r, 32'h5043_5001);
        rd(0, 12'h004, r); check("poolctl CONFIG", r, 32'h020A_00C0);   // LEAD 2, 1 KB frames, 192 ports
        rd(1, 12'h000, r); check("poolstat ID", r, 32'h5053_5001);
        rd(1, 12'h004, r); check("poolstat CONFIG", r, 32'h020A_00C0);

        // reset
        check("ENABLE resets 0", enable, 0);
        check("RING_LOG2 resets 10", ring_log2, 10);
        check("IRQ_PERIOD resets 48", irq_period, 48);
        check("bases reset 0", {rx_base, tx_base}, 0);
        rd(0, 12'h114, r); check("RING_LOG2 reads 10", r, 10);
        rd(0, 12'h118, r); check("IRQ_PERIOD reads 48", r, 48);

        // every control word lands on its own output
        rxb = 49'h1_2345_6789_AC00;
        txb = 49'h0_FEDC_BA98_7400;
        wr(0, 12'h104, rxb[31:0]);  wr(0, 12'h108, 32'(rxb[48:32]));
        wr(0, 12'h10C, txb[31:0]);  wr(0, 12'h110, 32'(txb[48:32]));
        wr(0, 12'h114, 32'd5);      wr(0, 12'h118, 32'd96);
        check("rx_base", rx_base, rxb);
        check("tx_base", tx_base, txb);
        check("ring_log2", ring_log2, 5);
        check("irq_period", irq_period, 96);
        check("still disabled", enable, 0);
        rd(0, 12'h108, r); check("RX_BASE_HI reads back", r, 32'(rxb[48:32]));
        rd(0, 12'h10C, r); check("TX_BASE_LO reads back", r, txb[31:0]);
        rd(0, 12'h11C, r); check("STATE disabled, idle", r, 0);
        wr(0, 12'h100, 32'd1);
        check("enable", enable, 1);
        busy = 1;
        rd(0, 12'h11C, r); check("STATE enabled, busy", r, 3);
        rd(1, 12'h140, r); check("poolstat STATE enabled, busy", r, 3);
        busy = 0;
        rd(1, 12'h140, r); check("poolstat STATE enabled, idle", r, 1);
        rd(1, 12'h144, r); check("poolstat RING_LOG2", r, 5);

        // every status word shows its own counter
        for (int i = 0; i < 15; i++) begin
            rd(1, 12'(12'h104 + 4 * i), r);
            check($sformatf("poolstat word %0d (0x%03h)", i, 12'h104 + 4 * i), r, cnt[i]);
        end

        // poolstat's writable word touches no control
        wr(1, 12'h100, 32'hFFFF_FFFF);
        wr(1, 12'h104, 32'hFFFF_FFFF);       // a status word: ignored
        check("enable untouched", enable, 1);
        check("rx_base untouched", rx_base, rxb);
        rd(1, 12'h104, r); check("FRAMES unchanged by a write", r, cnt[0]);

        if (errors == 0) $display("PASS tb_pcm_pool_regs");
        else             $display("FAIL tb_pcm_pool_regs: %0d error(s)", errors);
        $finish;
    end
endmodule
