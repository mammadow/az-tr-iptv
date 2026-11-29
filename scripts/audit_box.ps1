param(
    [Parameter(Mandatory = $true)]
    [string]$DeviceIp,
    [int]$Port = 5555,
    [string]$OutputFile = ""
)

$adb = (Get-Command adb -ErrorAction SilentlyContinue).Source
if (-not $adb) {
    $adb = "$env:LOCALAPPDATA\Microsoft\WinGet\Links\adb.exe"
}
if (-not (Test-Path $adb)) {
    $adb = (Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Google.PlatformTools*\platform-tools\adb.exe" -ErrorAction SilentlyContinue | Select-Object -First 1).FullName
}
if (-not $adb -or -not (Test-Path $adb)) {
    throw "adb.exe not found. Install Google.PlatformTools first."
}

$target = "${DeviceIp}:${Port}"
& $adb connect $target
& $adb devices -l

$script = @'
echo "=== DEVICE PROPS ==="
for p in ro.product.model ro.product.brand ro.product.device ro.board.platform ro.hardware ro.product.cpu.abi ro.build.version.release ro.build.version.sdk ro.build.version.security_patch ro.adb.secure; do
  echo "$p=$(getprop $p)"
done
echo "=== MEMORY & STORAGE ==="
head -n 5 /proc/meminfo
df -h /data /system 2>/dev/null || df /data /system
echo "=== NETWORK & DNS ==="
ip addr show wlan0 eth0 2>/dev/null
echo "private_dns_mode=$(settings get global private_dns_mode)"
echo "private_dns_specifier=$(settings get global private_dns_specifier)"
echo "=== ACCESSIBILITY & BATTERY WHITELIST ==="
echo "accessibility_enabled=$(settings get secure accessibility_enabled)"
echo "enabled_accessibility_services=$(settings get secure enabled_accessibility_services)"
dumpsys deviceidle whitelist | grep -E "flutter_hbb|projengmenu|ottplay|smarttube" || true
echo "=== RUSTDESK PERMISSIONS ==="
appops get com.carriez.flutter_hbb PROJECT_MEDIA 2>/dev/null || true
appops get com.carriez.flutter_hbb SYSTEM_ALERT_WINDOW 2>/dev/null || true
echo "=== INSTALLED TARGET PACKAGES ==="
pm list packages | grep -E "flutter_hbb|projengmenu|ottplay|smarttube|tailscale|vending" || true
echo "=== 3RD PARTY PACKAGES ==="
pm list packages -3 -f
'@

$res = ($script -replace "`r`n", "`n") | & $adb -s $target shell sh
if ($OutputFile) {
    $parent = Split-Path -Parent $OutputFile
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $res | Out-File -FilePath $OutputFile -Encoding utf8
    Write-Output "Audit saved to $OutputFile"
} else {
    $res
}
