# Executa o monitor no seu PC (IP brasileiro) e publica o painel no GitHub Pages.
# Chamado pelo Agendador de Tarefas do Windows (seg/qua/sex 09:00).
#   Uso normal:        .\rodar_local.ps1
#   Teste completo:    .\rodar_local.ps1 -Forcar   (reanalisa os últimos registros com o Gemini;
#                                                   e-mail só para você, advogado NÃO é acionado)
param([switch]$Forcar)
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
New-Item -ItemType Directory -Force -Path logs | Out-Null
$log = Join-Path $PSScriptRoot "logs\ultima_execucao.log"

& {
    Write-Host "=== $(Get-Date -Format 'dd/MM/yyyy HH:mm:ss') ==="
    . "$PSScriptRoot\segredos.local.ps1"      # define PROCESSOS_LISTA, RESEND_API_KEY, GEMINI_API_KEY
    $env:PYTHONIOENCODING = "utf-8"
    if ($Forcar) { $env:FORCAR_REPROCESSAMENTO = "1" } else { Remove-Item Env:FORCAR_REPROCESSAMENTO -ErrorAction SilentlyContinue }
    git pull --rebase --autostash
    python -W ignore src/monitor.py
    Write-Host "monitor.py terminou com código $LASTEXITCODE"
    git add data/estado.json docs/index.html
    git diff --cached --quiet
    if ($LASTEXITCODE -ne 0) {
        git commit -m "chore: atualização automática do monitor"
        git push
    } else {
        Write-Host "Nada a publicar."
    }
} *>&1 | Tee-Object -FilePath $log
