Option Explicit
Dim shell, files, config, powershell, command, rc
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
config = files.GetParentFolderName(WScript.ScriptFullName)
powershell = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe")
command = """" & powershell & """ -NoProfile -NonInteractive -WindowStyle Hidden -File """ & files.BuildPath(config, "windows_desktop_watchdog.ps1") & """ -ManifestPath """ & files.GetAbsolutePathName(files.BuildPath(config, "..\install-manifest.json")) & """"
' Hide at process creation; PowerShell -WindowStyle alone can flash at startup.
rc = shell.Run(command, 0, True)
WScript.Quit rc
