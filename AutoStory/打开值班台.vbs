Option Explicit
Dim fso, shell, root, python
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
python = root & "\.venv-gpu\Scripts\python.exe"
If Not fso.FileExists(python) Then python = "python"
shell.Run """" & python & """ -X utf8 -m autostory.ops_view --open", 0, False
