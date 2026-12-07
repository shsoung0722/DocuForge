Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
app = root & "\run_app.pyw"

portablePyw = root & "\python\pythonw.exe"
venvPyw = root & "\.venv\Scripts\pythonw.exe"

If fso.FileExists(portablePyw) Then
    sh.Run """" & portablePyw & """ -I -B """ & app & """", 0, False
ElseIf fso.FileExists(venvPyw) Then
    sh.Run """" & venvPyw & """ -B """ & app & """", 0, False
Else
    MsgBox "Python runtime not found." & vbCrLf & _
           "Expected either:" & vbCrLf & _
           "  - " & portablePyw & vbCrLf & _
           "  - " & venvPyw, vbCritical, "DocuForge"
End If
