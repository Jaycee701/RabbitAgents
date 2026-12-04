' ===========================================================================
'  start_platform.vbs -- run start_platform.bat with NO console window.
'
'  Two jobs:
'    1. Hide the console. WScript.Shell.Run with window style 0 is the only
'       reliable way; a .bat cannot hide itself.
'    2. Be started by the already-running explorer, so the platform process
'       does not inherit the launcher's write restrictions. The launcher
'       invokes "explorer.exe <this file>", which hands the request to the
'       live explorer instance -- exactly like a human double-click.
'
'  All real work (WAL checkpoint, log redirection) lives in the .bat so both
'  the GUI path and the manual path share one implementation.
'
'  Keep this file pure ASCII.
' ===========================================================================
Option Explicit

Dim fso, sh, root, cmdline

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

' ...\<project>\tools\start_platform.vbs -> ...\<project>
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
sh.CurrentDirectory = root

' --no-pause keeps the hidden console from waiting for a keypress.
cmdline = "cmd /c """ & root & "\tools\start_platform.bat"" --no-pause"
sh.Run cmdline, 0, False
