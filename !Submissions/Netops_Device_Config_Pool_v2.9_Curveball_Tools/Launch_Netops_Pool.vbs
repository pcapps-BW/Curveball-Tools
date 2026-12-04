' Launches the Netops Device and Config Pool GUI with no console window at all.
' Expects the Python files in an "app" subfolder next to this file.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = folder
sh.Run "pythonw """ & folder & "\app\launch_gui.py""", 0, False
