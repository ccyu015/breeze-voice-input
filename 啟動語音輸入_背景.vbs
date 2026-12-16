Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = baseDir & "\.venv\Scripts\pythonw.exe"
appScript = baseDir & "\ptt_app.py"
WshShell.CurrentDirectory = baseDir
WshShell.Run """" & pythonw & """ """ & appScript & """", 0, False
