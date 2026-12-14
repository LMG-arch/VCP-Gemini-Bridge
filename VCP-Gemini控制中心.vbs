Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
dirPath = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = dirPath & "\.venv\Scripts\pythonw.exe"
script = dirPath & "\desktop_app.py"
shell.CurrentDirectory = dirPath
shell.Run """" & pythonw & """ """ & script & """", 0, False
