param(
    [Parameter(Mandatory=$true)]
    [string]$Message
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".git")) {
    git init
    git branch -M main
    Write-Host "Initialised new Git repository on branch 'main'." -ForegroundColor Cyan
}

Write-Host "Checking Python syntax across all modules..." -ForegroundColor Cyan
$pyFiles = Get-ChildItem -Recurse -Filter "*.py" | Where-Object { $_.FullName -notmatch "\\__pycache__\\" } | Select-Object -ExpandProperty FullName
python -m py_compile $pyFiles
Write-Host "Syntax check passed for $($pyFiles.Count) file(s)." -ForegroundColor Green

git status --short
git add .

$staged = git diff --cached --name-only
if (-not $staged) {
    Write-Host "No changes staged for commit." -ForegroundColor Yellow
    exit 0
}

git commit -m $Message

$remotes = git remote
if ($remotes -contains "origin") {
    git push -u origin main
    Write-Host "Pushed cleanly to origin/main." -ForegroundColor Green
} else {
    Write-Host "Committed locally. Link your private GitHub repo once with:" -ForegroundColor Yellow
    Write-Host "  git remote add origin https://github.com/<your-username>/<repo-name>.git" -ForegroundColor White
    Write-Host "  git push -u origin main" -ForegroundColor White
}