# =============================================================================
# xsim_regress.ps1 -- every testbench, with XSim (Vivado 2026.1), on Windows
#
# The XSim counterpart of scripts/sim.mk (Icarus): the same targets and file
# lists; keep the two in step. Each TB is compiled in a FRESH directory,
# build/xsim_regress/<tb>, because a reused xsim.dir once made xvlog hang
# (Phase 9, P9.A4), and each step has a time limit.
#
# Usage (PowerShell, from the repo root):
#   .\scripts\xsim_regress.ps1                 # all
#   .\scripts\xsim_regress.ps1 matrix regs     # some, by sim.mk target name
# Prints one PASS/FAIL line per TB (the TB's own verdict line) and a summary;
# exits 1 if any TB fails or times out.
# =============================================================================
# ValueFromRemainingArguments: "matrix regs" binds both names (a plain
# [string[]] took only the first and silently skipped the rest).
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Only)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..").Path
$rtl  = "$root\src\rtl"
$sim  = "$root\src\sim"
$lr   = "$root\src\lib\rtl"   # the library (submodule HDL-DSP-Library, library step 3)
$ls   = "$root\src\lib\sim"

$mixcore = @("pcm_matrix_pkg","mixer_core_pkg","pcm_pack2stream","pcm_stream2pack",
             "pcm_patch2stream","pcm_stream2patch","pcm_portpatch_in","pcm_portpatch_out","pcm_matrix",
             "pcm_gain","pcm_insert_loop","mixer_core") |
           ForEach-Object { "$rtl\$_.sv" }
$mxsim   = "$sim\matrix_packed_sim.sv"   # the single matrix between the converters (matrix TBs)
$lt      = "$root\src\lib\template"   # the template block: the gain pool since LF8
$leq     = "$root\src\lib\blocks\svf_eq"   # the EQ: pool 1 since 2026-11-17
$ldy     = "$root\src\lib\blocks\dynamics" # the dynamics: pool 2 since 2026-11-22
$coreRtl = $mixcore + @("$lr\coef_flat_reader.sv","$lr\coef_smooth.sv",
                        "$rtl\insert_router_pkg.sv","$rtl\insert_router.sv",
                        "$lt\lib_template_pkg.sv","$lt\lib_template.sv",
                        "$leq\lib_svf_eq_pkg.sv","$leq\lib_svf_eq.sv",
                        "$ldy\lib_dynamics_pkg.sv","$ldy\lib_dynamics.sv") + (@(
                         "reset_sync","audio_clocking","fpgamixer_top") |
                       ForEach-Object { "$rtl\$_.sv" })

# target = @(top module, defines, files)
$targets = [ordered]@{
  matrix      = @("tb_pcm_matrix",       "", ($mixcore + @($mxsim,"$lr\coef_flat_reader.sv","$sim\tb_pcm_matrix.sv")))
  matrix_rect = @("tb_pcm_matrix_rect",  "", ($mixcore + @($mxsim,"$lr\coef_flat_reader.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_matrix_rect.sv")))
  corepkg     = @("tb_mixer_core_pkg",   "", @("$rtl\pcm_matrix_pkg.sv","$rtl\mixer_core_pkg.sv","$sim\tb_mixer_core_pkg.sv"))
  core        = @("tb_mixer_core",       "", ($mixcore + @("$lr\coef_flat_reader.sv","$ls\pcm_stream_monitor.sv","$sim\tb_mixer_core.sv")))
  gain        = @("tb_pcm_gain",         "", @("$rtl\pcm_matrix_pkg.sv","$rtl\mixer_core_pkg.sv","$rtl\pcm_gain.sv","$lr\coef_flat_reader.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_gain.sv"))
  stream      = @("tb_pcm_stream",      "", @("$rtl\pcm_pack2stream.sv","$rtl\pcm_stream2pack.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_stream.sv"))
  patch       = @("tb_pcm_patch",        "", @("$rtl\pcm_patch2stream.sv","$rtl\pcm_stream2patch.sv","$lr\coef_flat_reader.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_patch.sv"))
  portpatch   = @("tb_pcm_portpatch",    "", @("$rtl\pcm_portpatch_in.sv","$rtl\pcm_portpatch_out.sv","$lr\coef_flat_reader.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_portpatch.sv"))
  smooth_blocks = @("tb_smooth_blocks", "", @("$rtl\pcm_matrix_pkg.sv","$rtl\mixer_core_pkg.sv","$rtl\pcm_gain.sv","$rtl\pcm_matrix.sv","$lr\coef_flat_reader.sv","$lr\coef_smooth.sv","$sim\tb_smooth_blocks.sv"))
  regs        = @("tb_matrix_regs",      "", ($mixcore + @($mxsim,"$lr\coef_bank_ram.sv","$lr\axil_coef_window.sv","$rtl\matrix_regs_axil.sv","$sim\tb_matrix_regs.sv")))
  gainregs    = @("tb_gain_regs",        "", ($mixcore + @("$lr\coef_bank_ram.sv","$lr\axil_coef_window.sv","$rtl\gain_regs_axil.sv","$sim\tb_gain_regs.sv")))
  patchregs   = @("tb_patch_regs",       "", @("$rtl\pcm_patch2stream.sv","$rtl\pcm_stream2patch.sv","$lr\coef_bank_ram.sv","$lr\axil_coef_window.sv","$rtl\patch_regs_axil.sv","$sim\tb_patch_regs.sv"))
  peak        = @("tb_pcm_peak",         "", @("$lr\axil_coef_window.sv","$rtl\pcm_peak.sv","$rtl\peak_regs_axil.sv","$sim\tb_pcm_peak.sv"))
  link        = @("tb_pcm_link",       "", @("$rtl\async_fifo.sv","$rtl\pcm_link.sv","$sim\tb_pcm_link.sv"))
  pool        = @("tb_pcm_pool_link",  "", @("$rtl\async_fifo.sv","$rtl\pcm_pool_link.sv","$ls\pcm_stream_monitor.sv","$sim\tb_pcm_pool_link.sv"))
  poolregs    = @("tb_pcm_pool_regs",    "", @("$rtl\axil_reg_window.sv","$rtl\pcm_pool_regs_axil.sv","$sim\tb_pcm_pool_regs.sv"))
  mclk        = @("tb_media_clock_meter", "", @("$rtl\media_clock_meter.sv","$rtl\coef_bank_handoff.sv","$rtl\axil_stat_window.sv","$rtl\media_clock_stat_regs.sv","$sim\tb_media_clock_meter.sv"))
  steer       = @("tb_media_clock_steer", "", @("$rtl\axil_reg_window.sv","$rtl\media_clock_ctrl_regs.sv","$rtl\media_clock_steer.sv","$rtl\media_clock_meter.sv","$sim\tb_media_clock_steer.sv"))
  linkstat    = @("tb_link_stat_regs",   "", @("$rtl\coef_bank_handoff.sv","$rtl\axil_stat_window.sv","$rtl\pcm_link_stat_regs.sv","$sim\tb_link_stat_regs.sv"))
  ltc         = @("tb_ltc_decoder",      "", @("$rtl\ltc_decoder.sv","$sim\tb_ltc_decoder.sv"))
  tcregs      = @("tb_timecode_regs",    "", @("$rtl\ltc_decoder.sv","$rtl\coef_bank_handoff.sv","$rtl\axil_reg_window.sv","$rtl\timecode_regs_axil.sv","$sim\tb_timecode_regs.sv"))
  router      = @("tb_insert_router",    "", @("$rtl\pcm_matrix_pkg.sv","$rtl\mixer_core_pkg.sv","$rtl\insert_router_pkg.sv","$rtl\insert_router.sv","$lr\coef_bank_ram.sv","$sim\tb_insert_router.sv"))
  topwin      = @("tb_top_windows",      "INCLUDE_PS", ($coreRtl + @("$lr\coef_bank_ram.sv","$lr\axil_coef_window.sv","$rtl\matrix_regs_axil.sv","$rtl\gain_regs_axil.sv","$rtl\pcm_peak.sv","$rtl\peak_regs_axil.sv","$rtl\patch_regs_axil.sv","$rtl\insert_router_regs_axil.sv","$lt\lib_template_regs_axil.sv","$leq\lib_svf_eq_regs_axil.sv","$ldy\lib_dynamics_regs_axil.sv","$rtl\ltc_decoder.sv","$rtl\coef_bank_handoff.sv","$rtl\axil_reg_window.sv","$rtl\timecode_regs_axil.sv","$sim\ps_sys_wrapper_stub.sv","$sim\clk_wiz_audio_stub.sv","$sim\tb_top_windows.sv")))
}

function Invoke-Limited([string]$dir, [scriptblock]$block, [object[]]$argsList, [int]$seconds) {
  $j = Start-Job -ScriptBlock $block -ArgumentList (@($dir) + $argsList)
  if (Wait-Job $j -Timeout $seconds) { $o = Receive-Job $j; Remove-Job $j; return ,$o }
  Stop-Job $j; Remove-Job $j -Force
  Get-Process xvlog, xelab, xsimk -ErrorAction SilentlyContinue | Stop-Process -Force
  return $null
}

$fails = 0
foreach ($name in $targets.Keys) {
  if ($Only -and ($Only -notcontains $name)) { continue }
  $top, $def, $files = $targets[$name]
  $dir = "$root\build\xsim_regress\$name"
  # A snapshot's xsimk.exe may still be held (Defender scanning it): wait a little.
  for ($t = 0; (Test-Path $dir) -and $t -lt 6; $t++) {
      try { Remove-Item -Recurse -Force $dir -ErrorAction Stop } catch { Start-Sleep -Seconds 10 }
  }
  if (Test-Path $dir) { "{0,-12} FAIL (could not clear {1})" -f $name, $dir; $fails++; continue }
  New-Item -ItemType Directory -Force $dir | Out-Null

  # The LTC testbench's vectors come from its independent encoder, every run.
  if ($name -in @("ltc", "tcregs")) {
      $g = & python "$sim\ltc_gen.py" --vectors $dir 2>&1 | Out-String
      if ($LASTEXITCODE -ne 0) { "{0,-12} FAIL (vectors: {1})" -f $name, $g.Trim(); $fails++; continue }
  }

  $comp = Invoke-Limited $dir {
      param($d, $def, $files)
      Set-Location $d
      $dargs = @("-i", $d); if ($def) { foreach ($x in $def.Split(" ")) { $dargs += @("-d", $x) } }
      xvlog -sv @dargs @files 2>&1 | Out-String
  } @($def, $files) 180
  if ($null -eq $comp -or $comp -match "ERROR:") {
      "{0,-12} FAIL (compile{1})" -f $name, $(if ($null -eq $comp) {" timed out"} else {""}); $fails++; continue
  }
  $run = Invoke-Limited $dir {
      param($d, $top)
      Set-Location $d
      $e = xelab $top -s snap -timescale 1ns/1ps 2>&1 | Out-String
      if ($e -match "ERROR:") { return "ELAB ERROR`n$e" }
      xsim snap -R 2>&1 | Out-String
  } @($top) 600
  if ($null -eq $run) { "{0,-12} FAIL (timed out)" -f $name; $fails++; continue }
  $verdict = ($run -split "`n" | Where-Object { $_ -match "PASS|FAIL" } | Select-Object -Last 1)
  if ($run -match "ELAB ERROR") { $verdict = "FAIL (elaboration)" }
  if (-not $verdict) { $verdict = "FAIL (no verdict line)" }
  if ($verdict -notmatch "PASS" -or $verdict -match "FAIL") { $fails++ }
  "{0,-12} {1}" -f $name, $verdict.Trim()
}
""
if ($fails -eq 0) { "ALL PASS" } else { "$fails FAILED"; exit 1 }
