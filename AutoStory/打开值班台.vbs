Option Explicit
Dim fso, shell, root, python, page
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
python = root & "\.venv-gpu\Scripts\python.exe"
If fso.FileExists(python) Then
  shell.Run """" & python & """ -X utf8 -m autostory.ops page", 0, True
End If
page = root & "\runtime\ops\index.html"
If fso.FileExists(page) Then
  shell.Run """" & page & """", 1, False
End If
