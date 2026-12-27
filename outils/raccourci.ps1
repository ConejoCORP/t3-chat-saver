# Cree le raccourci "T3 Chat Saver" sur le bureau.
# Avec -Demarrage, le lance aussi avec Windows, reduit pres de l'horloge.
param([switch]$Demarrage)
$racine = Split-Path $PSScriptRoot
$python = (Get-Command pythonw.exe -ErrorAction Stop).Source
$shell = New-Object -ComObject WScript.Shell

function New-Raccourci($dossier, $options) {
    $r = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($dossier)) 'T3 Chat Saver.lnk'))
    $r.TargetPath = $python
    $r.Arguments = "`"$racine\t3save.py`"$options"
    $r.WorkingDirectory = $racine
    $r.IconLocation = "$racine\icone.ico"
    $r.Description = 'Suivre et sauvegarder les conversations de T3 Code'
    $r.Save()
    Write-Output $r.FullName
}

New-Raccourci 'Desktop' ''
if ($Demarrage) { New-Raccourci 'Startup' ' --reduite' }
