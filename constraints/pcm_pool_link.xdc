# =============================================================================
# pcm_pool_link.xdc -- CDC constraints for EVERY pcm_pool_link instance
#
# Scoped to the module (scripts/create_project.tcl sets SCOPED_TO_REF
# pcm_pool_link on this file), so cell names are relative to each instance.
# Keep the register names in step with src/rtl/pcm_pool_link.sv. The two
# async_fifos inside are covered by constraints/async_fifo.xdc.
#
# The two clocks are unrelated (aclk = pl_clk0, 100 MHz; mclk, 12.288 MHz
# steered). The ONLY other paths between them inside the module:
#   1. fm_gray (mclk) -> fm_s1 (aclk)      the frame count, Gray-coded: one bit
#      moves per strobe, so the bound only has to keep the bits' skew below
#      one source period; 10 ns (one aclk period) as for the FIFO pointers
#   2. enable (aclk, the driver's register, outside) -> en_m_s[0] (mclk)
#      a level into a 2FF synchronizer
#   3. ev_tog (mclk) -> ev_s1 (aclk)       four event toggles into 3FF edge
#      detectors, each moving at most once per mclk cycle
# =============================================================================

set_max_delay -datapath_only 10.000 \
    -from [get_cells {fm_gray_reg[*]}] \
    -to   [get_cells {fm_s1_reg[*]}]

set_max_delay -datapath_only 10.000 \
    -from [get_cells {ev_tog_reg[*]}] \
    -to   [get_cells {ev_s1_reg[*]}]

# The enable level comes from outside the module (the control window), so
# only its destination is named here.
set_max_delay -datapath_only 10.000 \
    -to   [get_cells {en_m_s_reg[0]}]
