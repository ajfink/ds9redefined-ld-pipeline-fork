<#
  Puts a "FromStunToKill" shortcut on your Desktop and in the Start menu, with the app's icon (safe to re-run).
    powershell -NoProfile -ExecutionPolicy Bypass -File W:\FromStunToKill\tools\windows\make-shortcut.ps1
  Run it from a normal (non-admin) PowerShell so the shortcuts are yours and see your mapped drives.

  The shortcuts start the app the way FromStunToKill.cmd does (tools\launch.ps1: it builds or updates this
  machine's Python environment first). They carry the app's Windows id (FromStunToKill.App, the one the app gives
  itself at start), so a pinned shortcut and the running window are one taskbar button with the app's icon,
  not Python's. After running this, unpin any old FromStunToKill or Python button and pin the new shortcut.
#>
param([string]$App = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path)
$ErrorActionPreference = "Stop"

$launcher = Join-Path $App "tools\launch.ps1"
$icon = Join-Path $App "src\fstk\data\icons\fstk.ico"
if (-not (Test-Path $launcher)) { throw "not an app folder (no tools\launch.ps1): $App" }
if (-not (Test-Path $icon)) { throw "the app icon is missing: $icon" }
$appId = "FromStunToKill.App"     # = fstk.ui.app.APP_USER_MODEL_ID

# Setting a shortcut's AppUserModelID needs its property store (IPropertyStore); WScript.Shell cannot do it.
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class FstkShortcutId {
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    public struct PropertyKey { public Guid fmtid; public uint pid; }

    [StructLayout(LayoutKind.Explicit)]
    public struct PropVariant {
        [FieldOffset(0)] public ushort vt;
        [FieldOffset(8)] public IntPtr p;
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {
        int GetCount(out uint count);
        int GetAt(uint index, out PropertyKey key);
        int GetValue(ref PropertyKey key, out PropVariant value);
        int SetValue(ref PropertyKey key, ref PropVariant value);
        int Commit();
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void SHGetPropertyStoreFromParsingName(string path, IntPtr bindCtx, int flags, ref Guid iid,
                                                         [MarshalAs(UnmanagedType.Interface)] out IPropertyStore store);

    public static void Set(string lnk, string appId) {
        Guid iid = typeof(IPropertyStore).GUID;
        IPropertyStore store;
        SHGetPropertyStoreFromParsingName(lnk, IntPtr.Zero, 2 /* GPS_READWRITE */, ref iid, out store);
        PropertyKey key = new PropertyKey();
        key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");    // System.AppUserModel.ID
        key.pid = 5;
        PropVariant value = new PropVariant();
        value.vt = 31;                                                   // VT_LPWSTR
        value.p = Marshal.StringToCoTaskMemUni(appId);
        try {
            Marshal.ThrowExceptionForHR(store.SetValue(ref key, ref value));
            Marshal.ThrowExceptionForHR(store.Commit());
        } finally {
            Marshal.FreeCoTaskMem(value.p);
            Marshal.ReleaseComObject(store);
        }
    }
}
"@

$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))) {
    $path = Join-Path $dir "FromStunToKill.lnk"
    $lnk = $sh.CreateShortcut($path)
    $lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
    $lnk.WorkingDirectory = $App
    $lnk.IconLocation = "$icon,0"
    $lnk.WindowStyle = 7        # minimized: the launcher's window only matters when it has something to say
    $lnk.Description = "FromStunToKill - LaserDisc to video"
    $lnk.Save()
    [FstkShortcutId]::Set($path, $appId)
    Write-Host "created $path"
}
Write-Host "Unpin any old FromStunToKill (or Python) taskbar button, then pin the new shortcut."
