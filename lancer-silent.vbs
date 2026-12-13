' Lancement 100% silencieux : aucune fenetre MS-DOS (ni au boot ni pour docker/curl/wsl)
' Double-cliquez sur ce .vbs au lieu du .bat. pythonw + CREATE_NO_WINDOW font le reste.
' Equivalent a : pythonw opencode.py [--gui] + fresh_chain_supervisor.py, sans console CMD.
' Si pythonw est absent : log dans logs\boot-error.log et sortie, JAMAIS python.exe visible.

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir

' [fix 2026-10-28] `pythonw` du PATH resout vers C:\Python314 (install
' incomplete : pas de Lib\ a cote de l'exe) -> forcer Python 3.12, celui
' qui porte les dependances du projet.
py = "C:\Users\julie\AppData\Local\Programs\Python\Python312\pythonw.exe"
If Not fso.FileExists(py) Then
  ' Repli propre : pythonw.exe frere du python.exe du PATH, sinon abandon.
  Set envPy = sh.Environment("PROCESS")
  pathVal = envPy("PATH")
  py = ""
  parts = Split(pathVal, ";")
  For i = 0 To UBound(parts)
    candidate = Trim(parts(i))
    If candidate <> "" Then
      testPy = candidate & "\pythonw.exe"
      If fso.FileExists(testPy) Then
        py = testPy
        Exit For
      End If
    End If
  Next
End If

If py = "" Or Not fso.FileExists(py) Then
  logPath = dir & "\logs\boot-error.log"
  If Not fso.FolderExists(dir & "\logs") Then fso.CreateFolder(dir & "\logs")
  Set fh = fso.OpenTextFile(logPath, 8, True)
  fh.WriteLine Now & " lancer-silent.vbs: pythonw.exe introuvable, lancement abandonné (aucune console ouverte)."
  fh.Close
  WScript.Quit 1
End If

guiArg = ""
If WScript.Arguments.Count > 0 Then
  If LCase(WScript.Arguments(0)) = "--gui" Then guiArg = " --gui"
End If

' 0 = fenetre cachee, False = ne pas attendre. Les leviers d'identite
' free sont positionnes par les .bat delegants (env herite) ; a defaut,
' opencode.py applique ses valeurs par defaut.
sh.Run """" & py & """ opencode.py" & guiArg, 0, False
' Chaine d'IP fraiches (spares 5/6 uniquement). Jamais la station 1 ni
' les stations servies. Logs : logs\fresh_chain_*.log
sh.Run """" & py & """ scripts\fresh_chain_supervisor.py", 0, False
