$src = 'C:\Users\Admin\.gemini\antigravity\brain\19bc5c26-361b-434b-a630-4c9eac24ebd6\.user_uploaded\media_1795598512567_a9226f78.docx'
$dest = "$env:TEMP\docx_extract"
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Path $dest | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::ExtractToDirectory($src, $dest)
$xml = [xml](Get-Content -Path (Join-Path $dest 'word\document.xml') -Raw)
$texts = $xml.SelectNodes('//w:t')
$output = $texts | ForEach-Object { $_.'#text' } -join "`n"
Write-Output $output
