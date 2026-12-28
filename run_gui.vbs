' Start AI Controller without a console window (double-click this file).
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = base & "\.venv-win\Scripts\pythonw.exe"
If Not fso.FileExists(pythonw) Then
    MsgBox "Python environment not found." & vbCrLf & "Run run.ps1 once in a terminal first, then try again.", 16, "AI Controller"
    WScript.Quit 1
End If
shell.CurrentDirectory = base
shell.Run """" & pythonw & """ -m computer_agent.gui", 1, False
