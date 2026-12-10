# Zoio no PC: instala (ou atualiza) o modo PC da busca de pessoas no Windows 10/11.
#
# No PowerShell (nao precisa ser administrador):
#   irm https://raw.githubusercontent.com/JonasSprocatti/Z-io/main/deploy/windows/instalar-pc.ps1 | iex
#
# Rodar de novo atualiza o programa e mantem a configuracao (C:\zoio-pc\pc.env).
# A senha do DVR e digitada aqui e fica so neste PC, no pc.env, que so o seu usuario le.
# (Sem acentos de proposito: o PowerShell antigo do Windows erra acentos em scripts.)

# Tudo dentro de um bloco: com "| iex", nada daqui fica valendo no PowerShell depois.
& {
$ErrorActionPreference = 'Stop'
$Dir = 'C:\zoio-pc'
$Pkg = 'https://github.com/JonasSprocatti/Z-io/archive/refs/heads/main.zip#subdirectory=server'
$EnvFile = Join-Path $Dir 'pc.env'
$Cmd = Join-Path $Dir 'Zoio no PC.cmd'

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "`n$text" -ForegroundColor Red; throw $text }

function Find-Python {
    # Python 3.12 ou mais novo (o PyAV e o numpy de hoje pedem isso)
    foreach ($v in '3.12', '3.13', '3.14') {
        try {
            & py "-$v" -c "import sys" 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return @{ Exe = 'py'; Args = @("-$v") } }
        } catch { }
    }
    foreach ($v in '312', '313', '314') {
        $exe = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$v\python.exe"
        if (Test-Path $exe) { return @{ Exe = $exe; Args = @() } }
    }
    return $null
}

Write-Host 'Zoio no PC: a busca de pessoas nas gravacoes roda neste computador e o resultado aparece no app.'

Step 'Python'
$python = Find-Python
if (-not $python) {
    Write-Host 'Python 3.12 nao encontrado. Instalando pelo winget (pode pedir confirmacao)...'
    try {
        winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
    } catch {
        Write-Host 'O winget nao esta disponivel neste Windows.' -ForegroundColor Yellow
    }
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    $python = Find-Python
    if (-not $python) { Fail 'Nao consegui instalar o Python. Instale o Python 3.12 pelo site python.org e rode este instalador de novo.' }
}
$pyExe = $python.Exe
$pyArgs = $python.Args
Write-Host ('Usando: ' + (@($pyExe) + $pyArgs -join ' '))

Step "Pasta $Dir"
if (-not (Test-Path $Dir)) { New-Item -ItemType Directory -Path $Dir | Out-Null }
try {
    # So o seu usuario (e o sistema) le a pasta: ela guarda a senha do DVR e a chave do PC no Zoio.
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    icacls $Dir /inheritance:r /grant:r "*${me}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /Q | Out-Null
} catch {
    Write-Host 'Aviso: nao consegui restringir a pasta ao seu usuario (segue assim mesmo).' -ForegroundColor Yellow
}

Step 'Programa (pode levar alguns minutos na primeira vez)'
$py = Join-Path $Dir 'Scripts\python.exe'
if (-not (Test-Path $py)) {
    & $pyExe @pyArgs -m venv $Dir
    if ($LASTEXITCODE -ne 0) { Fail 'Nao consegui criar o ambiente do Python.' }
}
& $py -m pip install --upgrade pip --quiet --disable-pip-version-check
& $py -m pip install --disable-pip-version-check "zoio[pessoas] @ $Pkg"
if ($LASTEXITCODE -ne 0) { Fail 'A instalacao das bibliotecas falhou (veja a mensagem acima).' }
# Mesmo endereco de antes: forca baixar a versao nova do Zoio (as bibliotecas ficam).
& $py -m pip install --disable-pip-version-check --upgrade --force-reinstall --no-deps --quiet "zoio @ $Pkg"
if ($LASTEXITCODE -ne 0) { Fail 'Nao consegui atualizar o Zoio (veja a mensagem acima).' }

Step 'Configuracao'
if (Test-Path $EnvFile) {
    Write-Host "Mantida: $EnvFile (para mudar, abra no Bloco de Notas)"
} else {
    Write-Host 'Fica so neste PC. A senha nao aparece enquanto voce digita.'
    $server = (Read-Host 'Endereco do app do Zoio (o mesmo do celular, comeca com https://)').Trim().TrimEnd('/')
    while (-not $server.StartsWith('https://')) {
        $server = (Read-Host 'Precisa comecar com https:// . Endereco do app').Trim().TrimEnd('/')
    }
    $dvr = (Read-Host 'IP do DVR na rede de casa (ex.: 192.168.1.10)').Trim()
    $user = (Read-Host 'Usuario do DVR (Enter para admin)').Trim()
    if (-not $user) { $user = 'admin' }
    $secure = Read-Host 'Senha do DVR' -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $pass = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    # Entre aspas simples: a senha pode ter espaco, # ou aspas
    $quote = { param($v) "'" + ($v -replace "'", "'`"'`"'") + "'" }
    $lines = @(
        '# Zoio no PC (modo PC da busca de pessoas). Tem a senha do DVR: nao mande para ninguem.',
        "ZOIO_SERVIDOR=$server",
        "DVR_HOST=$dvr",
        ('DVR_USER=' + (& $quote $user)),
        ('DVR_PASS=' + (& $quote $pass)),
        '# Nucleos para a analise (padrao: todos, ate 8)',
        '# ZOIO_PESSOAS_THREADS=8'
    )
    [IO.File]::WriteAllText($EnvFile, (($lines -join "`r`n") + "`r`n"), (New-Object Text.UTF8Encoding $false))
    $pass = $null
    Write-Host "Salva em $EnvFile"
}

Step 'Atalho na area de trabalho'
$zoio = Join-Path $Dir 'Scripts\zoio.exe'
# Saida 75: a analise travou e o programa fechou para se soltar. Abre de novo e continua dali.
$cmdLines = @(
    '@echo off',
    'title Zoio no PC',
    "cd /d `"$Dir`"",
    ':inicio',
    "`"$zoio`" --env `"$EnvFile`" pessoas pc",
    'if %errorlevel%==75 (',
    '  echo A analise travou e vai recomecar sozinha em 10 segundos, de onde parou.',
    '  timeout /t 10 /nobreak >nul',
    '  goto inicio',
    ')',
    'echo.',
    'pause'
)
[IO.File]::WriteAllText($Cmd, (($cmdLines -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
try {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut((Join-Path $desktop 'Zoio no PC.lnk'))
    $link.TargetPath = $Cmd
    $link.WorkingDirectory = $Dir
    $link.Description = 'Busca de pessoas do Zoio neste PC'
    $link.Save()
    Write-Host 'Atalho "Zoio no PC" criado na area de trabalho.'
} catch {
    Write-Host "Nao consegui criar o atalho. Para abrir, rode: `"$Cmd`"" -ForegroundColor Yellow
}

if (-not (Get-Command tailscale -ErrorAction SilentlyContinue) -and -not (Test-Path (Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'))) {
    Write-Host "`nAtencao: o Tailscale nao esta instalado neste PC. Sem ele o programa nao alcanca o Zoio." -ForegroundColor Yellow
    Write-Host 'Instale em https://tailscale.com/download/windows e entre com a mesma conta do celular.' -ForegroundColor Yellow
}

Write-Host "`nPronto. Abra o atalho `"Zoio no PC`". Na primeira vez ele mostra um codigo: aprove no app" -ForegroundColor Green
Write-Host '(Ajustes > Aparelhos, num aparelho administrador). Deixe a janela aberta enquanto a busca roda.' -ForegroundColor Green
$answer = Read-Host 'Abrir agora? (S/n)'
if ($answer -notmatch '^[nN]') { Start-Process -FilePath $Cmd }
}
