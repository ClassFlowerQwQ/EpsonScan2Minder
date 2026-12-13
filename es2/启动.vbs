Option Explicit
' Silent launcher for Epson Scan 2 paper-change reminder.
' Double-click this file to start the watchdog in the system tray.

Dim fso, sh, base, exePy, p, fld, subf, roots, i, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
exePy = ""

' 1) Prefer the standalone EXE next to this script (no Python needed).
If fso.FileExists(base & "\ScanWatchdog.exe") Then
    sh.CurrentDirectory = base
    sh.Run """" & base & "\ScanWatchdog.exe""", 0, False
    WScript.Quit 0
End If

' 2) Python bundled with WorkBuddy.
p = sh.ExpandEnvironmentStrings("%USERPROFILE%") & "\.workbuddy\binaries\python\versions"
If fso.FolderExists(p) Then
    For Each subf In fso.GetFolder(p).SubFolders
        If exePy = "" And fso.FileExists(subf.Path & "\pythonw.exe") Then exePy = subf.Path & "\pythonw.exe"
        If exePy = "" And fso.FileExists(subf.Path & "\python.exe")  Then exePy = subf.Path & "\python.exe"
    Next
End If

' 3) Common system Python installs.
If exePy = "" Then
    roots = Array( _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python313\pythonw.exe", _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python312\pythonw.exe", _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python311\pythonw.exe", _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python310\pythonw.exe", _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python39\pythonw.exe", _
        sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python38\pythonw.exe", _
        "C:\Python313\pythonw.exe", "C:\Python312\pythonw.exe", _
        "C:\Python311\pythonw.exe", "C:\Python310\pythonw.exe", _
        "C:\Python39\pythonw.exe", "C:\Python38\pythonw.exe")
    For i = 0 To UBound(roots)
        If fso.FileExists(roots(i)) Then
            exePy = roots(i)
            Exit For
        End If
    Next
End If

' 4) Fall back to whatever is on PATH.
If exePy = "" Then exePy = "pythonw.exe"

sh.CurrentDirectory = base
cmd = """" & exePy & """ """ & base & "\scan_watchdog.py"""
On Error Resume Next
sh.Run cmd, 0, False
If Err.Number <> 0 Then
    MsgBox "Cannot start: Python not found. Install Python 3.8+ or use ScanWatchdog.exe.", 16, "Epson Scan Reminder"
End If
