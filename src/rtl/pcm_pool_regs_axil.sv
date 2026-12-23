// -----------------------------------------------------------------------------
// pcm_pool_regs_axil.sv
//
// Control-plane binding for the port pool's PL half, pcm_pool_link (D3,
// 2026-12-22; docs/discovery_proposal_2026-12-15.md 15.2): two AXI4-Lite
// windows, both the generic axil_reg_window (the link's controls and status
// all live on aclk, so nothing crosses a clock here):
//
//   poolctl  (0x8001_6000, 4 KB): the controls, for the driver only
//   poolstat (0x8001_7000, 4 KB): the status, read-only; the bridges and the
//            tools may map it (writes to it change nothing that matters)
//
// poolctl (window-relative byte offsets, 32-bit accesses):
//   0x000  ID          0x5043_5001  ("PC", rev 1)
//   0x004  CONFIG      [15:0] ports each way (P), [23:16] log2 of the frame
//                      stride in bytes (10: 1 KB), [31:24] frames fetched
//                      ahead (LEAD)
//   0x008  CTRL        0
//   0x00C  WRITES      writes accepted since aresetn (wraps)
//   0x100  ENABLE      RW  bit 0: the link runs. Reset 0
//   0x104  RX_BASE_LO  RW  the to-core ring's bus address, bits 31:0 (1 KB aligned)
//   0x108  RX_BASE_HI  RW  ... bits 48:32
//   0x10C  TX_BASE_LO  RW  the from-core ring's, bits 31:0
//   0x110  TX_BASE_HI  RW  ... bits 48:32
//   0x114  RING_LOG2   RW  [4:0] log2 of the frames per ring (R). Reset 10
//   0x118  IRQ_PERIOD  RW  [15:0] frames between interrupts (K). Reset 48;
//                          0 = no interrupts
//   0x11C  STATE       RO  bit 0 ENABLE as the link sees it, bit 1 busy (an
//                          AXI transaction in flight)
// Change the bases and R only while ENABLE is 0 and busy has cleared; zero
// both rings before setting ENABLE (architecture_modules.md 2.3).
//
// poolstat:
//   0x000  ID          0x5053_5001  ("PS", rev 1)
//   0x004  CONFIG      as poolctl's
//   0x008  CTRL        0
//   0x00C  WRITES      writes accepted since aresetn (wraps)
//   0x100  (reserved)  RW, unused: the generic window has at least one
//   0x104  FRAMES      the frame counter (strobes since aresetn; the ring's clock)
//   0x108  RX_NEXT     the next to-core frame the link will take
//   0x10C  TX_LAST     the last from-core frame written whole
//   0x110  IRQS        interrupts raised
//   0x114  RX_FETCHED  to-core frames read from the ring
//   0x118  RX_SKIPPED  to-core frames not read (no room, or already late), zeroed
//   0x11C  RX_LATE     strobes with no whole frame in time: zeros went in
//   0x120  RX_STALE    frames that arrived after their strobe: dropped
//   0x124  RX_ERRORS   to-core frames broken in the FIFO (never expected)
//   0x128  TX_WRITTEN  from-core frames written to the ring
//   0x12C  TX_DROPPED  from-core frames dropped (the write side was behind)
//   0x130  TX_OVERRUNS from-core frames with no room in the FIFO
//   0x134  TX_ERRORS   from-core frames not whole (never expected)
//   0x138  RD_ERRORS   read beats with an error response
//   0x13C  WR_ERRORS   write bursts with an error response
//   0x140  STATE       as poolctl's
//   0x144  RING_LOG2   as poolctl's, for readers of this window alone
// Every counter is free-running and wraps.
// -----------------------------------------------------------------------------
module pcm_pool_regs_axil #(
    parameter int P          = 192,
    parameter int LEAD       = 2,
    parameter int AW         = 49,
    parameter int ADDR_WIDTH = 12
) (
    input  logic                  aclk,
    input  logic                  aresetn,
    // ----- poolctl -----
    input  logic [ADDR_WIDTH-1:0] c_axi_awaddr,
    input  logic                  c_axi_awvalid,
    output logic                  c_axi_awready,
    input  logic [31:0]           c_axi_wdata,
    input  logic [3:0]            c_axi_wstrb,
    input  logic                  c_axi_wvalid,
    output logic                  c_axi_wready,
    output logic [1:0]            c_axi_bresp,
    output logic                  c_axi_bvalid,
    input  logic                  c_axi_bready,
    input  logic [ADDR_WIDTH-1:0] c_axi_araddr,
    input  logic                  c_axi_arvalid,
    output logic                  c_axi_arready,
    output logic [31:0]           c_axi_rdata,
    output logic [1:0]            c_axi_rresp,
    output logic                  c_axi_rvalid,
    input  logic                  c_axi_rready,
    // ----- poolstat -----
    input  logic [ADDR_WIDTH-1:0] s_axi_awaddr,
    input  logic                  s_axi_awvalid,
    output logic                  s_axi_awready,
    input  logic [31:0]           s_axi_wdata,
    input  logic [3:0]            s_axi_wstrb,
    input  logic                  s_axi_wvalid,
    output logic                  s_axi_wready,
    output logic [1:0]            s_axi_bresp,
    output logic                  s_axi_bvalid,
    input  logic                  s_axi_bready,
    input  logic [ADDR_WIDTH-1:0] s_axi_araddr,
    input  logic                  s_axi_arvalid,
    output logic                  s_axi_arready,
    output logic [31:0]           s_axi_rdata,
    output logic [1:0]            s_axi_rresp,
    output logic                  s_axi_rvalid,
    input  logic                  s_axi_rready,
    // ----- to pcm_pool_link (aclk) -----
    output logic                  enable,
    output logic [AW-1:0]         rx_base,
    output logic [AW-1:0]         tx_base,
    output logic [4:0]            ring_log2,
    output logic [15:0]           irq_period,
    input  logic [31:0]           frames,
    input  logic [31:0]           rx_next,
    input  logic [31:0]           tx_last,
    input  logic [31:0]           irqs,
    input  logic [31:0]           rx_fetched,
    input  logic [31:0]           rx_skipped,
    input  logic [31:0]           rx_late,
    input  logic [31:0]           rx_stale,
    input  logic [31:0]           rx_errors,
    input  logic [31:0]           tx_written,
    input  logic [31:0]           tx_dropped,
    input  logic [31:0]           tx_overruns,
    input  logic [31:0]           tx_errors,
    input  logic [31:0]           rd_errors,
    input  logic [31:0]           wr_errors,
    input  logic                  busy
);

    // (The IDs are written at the windows below as literals: scripts/facts.py
    // reads them there.)
    localparam logic [31:0] CONFIG_VALUE = {8'(LEAD), 8'd10, 16'(P)};
    localparam int          N_CTL        = 7;
    localparam logic [N_CTL*32-1:0] CTL_RESET = {
        32'd48,     // IRQ_PERIOD
        32'd10,     // RING_LOG2
        32'd0, 32'd0, 32'd0, 32'd0,
        32'd0       // ENABLE
    };

    logic [N_CTL*32-1:0] ctl;
    logic [31:0]         state;

    assign enable     = ctl[0];
    assign rx_base    = AW'({ctl[2*32 +: 32], ctl[1*32 +: 32]});
    assign tx_base    = AW'({ctl[4*32 +: 32], ctl[3*32 +: 32]});
    assign ring_log2  = ctl[5*32 +: 5];
    assign irq_period = ctl[6*32 +: 16];
    assign state      = {30'd0, busy, enable};

    axil_reg_window #(
        .N_RW (N_CTL), .N_RO (1), .ADDR_WIDTH (ADDR_WIDTH),
        .ID_VALUE (32'h5043_5001), .CONFIG_VALUE (CONFIG_VALUE), .RESET_RW (CTL_RESET)
    ) u_ctl (
        .aclk, .aresetn,
        .s_axi_awaddr (c_axi_awaddr), .s_axi_awvalid (c_axi_awvalid), .s_axi_awready (c_axi_awready),
        .s_axi_wdata (c_axi_wdata), .s_axi_wstrb (c_axi_wstrb), .s_axi_wvalid (c_axi_wvalid),
        .s_axi_wready (c_axi_wready), .s_axi_bresp (c_axi_bresp), .s_axi_bvalid (c_axi_bvalid),
        .s_axi_bready (c_axi_bready), .s_axi_araddr (c_axi_araddr), .s_axi_arvalid (c_axi_arvalid),
        .s_axi_arready (c_axi_arready), .s_axi_rdata (c_axi_rdata), .s_axi_rresp (c_axi_rresp),
        .s_axi_rvalid (c_axi_rvalid), .s_axi_rready (c_axi_rready),
        .rw_flat (ctl), .ro_flat (state)
    );

    logic [31:0] unused_rw;
    axil_reg_window #(
        .N_RW (1), .N_RO (17), .ADDR_WIDTH (ADDR_WIDTH),
        .ID_VALUE (32'h5053_5001), .CONFIG_VALUE (CONFIG_VALUE)
    ) u_stat (
        .aclk, .aresetn,
        .s_axi_awaddr, .s_axi_awvalid, .s_axi_awready, .s_axi_wdata, .s_axi_wstrb,
        .s_axi_wvalid, .s_axi_wready, .s_axi_bresp, .s_axi_bvalid, .s_axi_bready,
        .s_axi_araddr, .s_axi_arvalid, .s_axi_arready, .s_axi_rdata, .s_axi_rresp,
        .s_axi_rvalid, .s_axi_rready,
        .rw_flat (unused_rw),
        .ro_flat ({32'(ring_log2), state, wr_errors, rd_errors, tx_errors, tx_overruns,
                   tx_dropped, tx_written, rx_errors, rx_stale, rx_late, rx_skipped,
                   rx_fetched, irqs, tx_last, rx_next, frames})
    );

endmodule
