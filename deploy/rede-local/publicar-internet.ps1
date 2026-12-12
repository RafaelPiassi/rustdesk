<#
.SYNOPSIS
  Publica na internet, com HTTPS, a página de pagamento e os webhooks do painel.

.DESCRIPTION
  Rode no PC servidor, como administrador, dentro desta pasta:
      powershell -ExecutionPolicy Bypass -File .\publicar-internet.ps1
  O script grava o domínio no .env, libera as portas 80 e 443 no firewall do
  Windows, reconstrói o painel e sobe o Caddy (certificado Let's Encrypt).
  Só /pagar, /webhooks/pagamento e /static ficam visíveis de fora; a
  administração continua só na rede local (http://IP:8000).

  Falta uma coisa que só pode ser feita no roteador: encaminhar as portas
  TCP 80 e 443 para este PC. O script mostra o endereço no final.

.PARAMETER Dominio
  Nome público. O DNS precisa apontar para o IP público desta rede.

.PARAMETER Remover
  Tira do ar: para o Caddy, fecha as portas no firewall e limpa o .env.
#>
param(
    [string]$Dominio = "licencas.rafaelpiassi.duckdns.org",
    [switch]$Remover
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Passo($texto) { Write-Host "`n==> $texto" -ForegroundColor Green }

function Gravar-Env([hashtable]$valores) {
    $arq = Join-Path $PSScriptRoot ".env"
    $bruto = if (Test-Path $arq) { [IO.File]::ReadAllText($arq) } else { "" }
    $eol = if ($bruto.Contains("`r`n")) { "`r`n" } else { "`n" }
    $linhas = [Collections.Generic.List[string]]::new()
    if ($bruto) { $linhas.AddRange([string[]]($bruto.TrimEnd("`r", "`n") -split "\r?\n")) }
    $faltam = @{} + $valores
    for ($i = 0; $i -lt $linhas.Count; $i++) {
        $k = ($linhas[$i] -split "=", 2)[0].Trim()
        if (-not $linhas[$i].TrimStart().StartsWith("#") -and $faltam.ContainsKey($k)) {
            $linhas[$i] = "$k=$($faltam[$k])"
            $faltam.Remove($k)
        }
    }
    if ($faltam.Count) {
        $linhas.Add("")
        $linhas.Add("# Publicação na internet (publicar-internet.ps1)")
        foreach ($k in $valores.Keys | Sort-Object) { if ($faltam.ContainsKey($k)) { $linhas.Add("$k=$($faltam[$k])") } }
    }
    [IO.File]::WriteAllText($arq, (($linhas -join $eol) + $eol), [Text.UTF8Encoding]::new($false))
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Abra o PowerShell como administrador e rode de novo." }
docker version --format "{{.Server.Version}}" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Docker parado. Abra o Docker Desktop e rode de novo." }

$regra = "Boa Safra - pagamentos HTTPS"

if ($Remover) {
    Passo "Parando o Caddy"
    docker compose -f docker-compose.yml -f docker-compose.internet.yml rm -sf caddy
    Gravar-Env @{ COMPOSE_FILE = "docker-compose.yml"; PAY_PUBLIC_URL = "" }
    docker compose up -d licencas
    Passo "Fechando as portas 80 e 443 no firewall"
    Get-NetFirewallRule -DisplayName "$regra*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    Write-Host "`nPronto. Tire também o encaminhamento das portas 80 e 443 no roteador." -ForegroundColor Yellow
    return
}

Passo "Conferindo o DNS de $Dominio"
$publico = (Invoke-RestMethod -Uri "https://api.ipify.org" -TimeoutSec 15).Trim()
$dns = try { [Net.Dns]::GetHostAddresses($Dominio) | Where-Object { $_.AddressFamily -eq "InterNetwork" } |
             Select-Object -First 1 -ExpandProperty IPAddressToString } catch { "" }
if ($dns -ne $publico) {
    Write-Warning "$Dominio aponta para '$dns', mas o IP público desta rede é $publico. Atualize o DNS (DuckDNS) antes; o certificado só sai quando os dois baterem."
} else { Write-Host "  $Dominio -> $publico (ok)" }

Passo "Gravando o domínio no .env"
Gravar-Env @{
    COMPOSE_FILE   = "docker-compose.yml;docker-compose.internet.yml"
    PAY_DOMAIN     = $Dominio
    PAY_PUBLIC_URL = "https://$Dominio"
}

Passo "Liberando as portas 80 e 443 no firewall do Windows"
Get-NetFirewallRule -DisplayName "$regra*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName "$regra (TCP)" -Direction Inbound -Protocol TCP -LocalPort 80, 443 -Action Allow -Profile Any | Out-Null
New-NetFirewallRule -DisplayName "$regra (UDP)" -Direction Inbound -Protocol UDP -LocalPort 443 -Action Allow -Profile Any | Out-Null

Passo "Reconstruindo o painel e subindo o Caddy"
docker compose up -d --build licencas caddy
if ($LASTEXITCODE -ne 0) { throw "docker compose falhou; veja as mensagens acima." }

Passo "Aguardando o certificado (até 90 s)"
$ok = $false
for ($i = 0; $i -lt 18 -and -not $ok; $i++) {
    Start-Sleep -Seconds 5
    $log = docker compose logs caddy 2>&1 | Out-String
    $ok = $log -match "certificate obtained successfully"
}
$ip = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and
                   $_.InterfaceAlias -notmatch "vEthernet|WSL|Docker|Loopback|VirtualBox|VMware" } |
    Select-Object -First 1 -ExpandProperty IPAddress
if ($ok) {
    Write-Host "`nNo ar: https://$Dominio/pagar/... (certificado emitido)." -ForegroundColor Green
} else {
    Write-Host "`nO certificado ainda não saiu. Quase sempre é o roteador:" -ForegroundColor Yellow
    Write-Host "  encaminhe as portas TCP 80 e 443 (e UDP 443) para $ip"
    Write-Host "  e confira se o provedor não bloqueia a porta 80. O Caddy tenta de novo sozinho;"
    Write-Host "  acompanhe com: docker compose logs -f caddy"
}
Write-Host "`nNo .env, PAY_PUBLIC_URL=https://$Dominio (links de pagamento e webhooks)."
Write-Host "Rode de novo C:\projetos\pagamentos\configurar_pagamentos.py para criar o webhook do PayPal."
