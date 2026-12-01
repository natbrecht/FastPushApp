' Starts the QuickPush daemon with no console window. Place a shortcut to this script in shell:startup.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
script = scriptDir & "\quickpush_daemon.pyw"

pyw = "pythonw.exe"
pyBase = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python"
If fso.FolderExists(pyBase) Then
    For Each subf In fso.GetFolder(pyBase).SubFolders
        candidate = subf.Path & "\pythonw.exe"
        If fso.FileExists(candidate) Then
            pyw = candidate
        End If
    Next
End If

sh.Run """" & pyw & """ """ & script & """", 0, False
