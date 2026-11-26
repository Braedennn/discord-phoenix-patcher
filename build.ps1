$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

python -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw 'Unit tests failed.' }

python -m compileall -q phoenix_patcher PhoenixPatcher.py
if ($LASTEXITCODE -ne 0) { throw 'Python compilation failed.' }

python -m PyInstaller --noconfirm --clean PhoenixPatcher.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }

Write-Host "Built $PSScriptRoot\dist\PhoenixPatcher.exe"
