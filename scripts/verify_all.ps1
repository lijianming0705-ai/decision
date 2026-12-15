$ErrorActionPreference = "Stop"

$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Push-Location $Root

try {
    $Python = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $Python)) {
        throw "Virtual environment Python not found at $Python"
    }

    Write-Host "[0/6] Ensuring playwright-core is available..." -ForegroundColor Cyan
    $pwPkg = Join-Path $Root "node_modules\playwright-core\package.json"
    if (-not (Test-Path $pwPkg)) {
        npm install --no-save playwright-core
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "[1/6] Python bytecode compilation check..." -ForegroundColor Cyan
    & $Python -m compileall -q app.py decision_agent.py antigravity_provider.py db.py auth.py billing.py scripts tests
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[2/6] JavaScript syntax check..." -ForegroundColor Cyan
    $jsFiles = Get-ChildItem -Path "static\js\*.js", "tests\*.mjs"
    foreach ($f in $jsFiles) {
        node --check $f.FullName
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "[3/6] 5-language i18n completeness & fallback check..." -ForegroundColor Cyan
    node tests\test_i18n.mjs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[4/6] Python unit & API integration tests..." -ForegroundColor Cyan
    & $Python -m unittest discover -s tests -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[5/6] Real Chrome headless E2E & DOM geometry suite..." -ForegroundColor Cyan
    node tests\e2e_browser.mjs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[6/6] Challenger UI regression suite..." -ForegroundColor Cyan
    node tests\test_ui_regression_challenger.mjs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "ALL VERIFICATION CHECKS PASSED." -ForegroundColor Green
}
finally {
    Pop-Location
}
