' Starts the AgentLoom worker launcher with a hidden console window.
' Installed to %USERPROFILE%\.agentloom-worker\ by install-worker.ps1.
Option Explicit
Dim sh, fso, home, runCmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
home = sh.ExpandEnvironmentStrings("%USERPROFILE%") & "\.agentloom-worker"
runCmd = home & "\run-worker.cmd"
If Not fso.FileExists(runCmd) Then
    MsgBox "AgentLoom: " & runCmd & " not found. Run install-worker.ps1 first.", 48, "AgentLoom Worker"
    WScript.Quit 1
End If
' 0 = hidden window, False = do not wait
sh.Run "cmd.exe /c """ & runCmd & """", 0, False
