Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = root & "\.venv\Scripts\pythonw.exe"
app = root & "\run_app.pyw"
sh.Run """" & pyw & """ -B """ & app & """", 0, False
