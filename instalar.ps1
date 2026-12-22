# Instala o menu de contexto "Mídia" do Mídia Hub (HKCU, sem UAC).
# Rodar de novo atualiza (relê presets.json). -Desinstalar remove tudo.
# Usar pwsh (não o PowerShell 5.1 antigo): pwsh -File instalar.ps1
param([switch]$Desinstalar)

$ErrorActionPreference = 'Stop'
$aqui = $PSScriptRoot
$python = (Get-Command python).Source
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
$midia = Join-Path $aqui 'midia.py'
$app = Join-Path $aqui 'app.py'
# cópia com hash no nome: o cache de ícones do Windows é por caminho, então
# ícone novo com o mesmo nome continuaria aparecendo velho na barra/menus
$hash = (Get-FileHash (Join-Path $aqui 'icone.ico') -Algorithm MD5).Hash.Substring(0, 8).ToLower()
$icone = "X:\midia-hub\icone-$hash.ico"
if (-not (Test-Path $icone)) {
    Get-ChildItem 'X:\midia-hub\icone-*.ico' -ErrorAction SilentlyContinue | Remove-Item -Force
    Copy-Item (Join-Path $aqui 'icone.ico') $icone
}
# reg.exe em vez do provider HKCU: por causa da chave literal "*" (PS trata * como wildcard)
$classes = 'HKCU\Software\Classes'

# ---------- bootstrap: dependências e binários (idempotente, só baixa o que falta) ----------
$binRaiz = 'X:\midia-hub\bin'
$7zExe = 'C:\Program Files\7-Zip\7z.exe'
New-Item -ItemType Directory -Force 'X:\midia-hub\tmp' | Out-Null   # temp do upscale de vídeo
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Warning 'ffmpeg fora do PATH — instalar com: winget install ffmpeg (e reabrir o terminal)'
}
if (-not (Test-Path $7zExe)) {
    Write-Warning '7-Zip não achado — instalar com: winget install 7zip.7zip'
}
python -c 'import webview' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'instalando pywebview...'
    pip install --user pywebview | Out-Null
}
if (-not (Test-Path (Join-Path $binRaiz 'gs\bin\gswin64c.exe'))) {
    Write-Host 'baixando Ghostscript portátil...'
    $tmp = Join-Path $env:TEMP 'gs-setup.exe'
    curl.exe -sL -o $tmp 'https://github.com/ArtifexSoftware/ghostpdl-downloads/releases/download/gs10071/gs10071w64.exe'
    & $7zExe x $tmp "-o$(Join-Path $binRaiz 'gs')" -y | Out-Null
    Remove-Item $tmp, (Join-Path $binRaiz 'gs\$PLUGINSDIR'), (Join-Path $binRaiz 'gs\vcredist_x64.exe'), (Join-Path $binRaiz 'gs\uninstgs.exe.nsis') -Recurse -Force -ErrorAction SilentlyContinue
}
if (-not (Test-Path (Join-Path $binRaiz 'magick\magick.exe'))) {
    Write-Host 'baixando ImageMagick (200+ formatos de imagem)...'
    $tmp = Join-Path $env:TEMP 'magick.7z'
    curl.exe -sL -o $tmp 'https://github.com/ImageMagick/ImageMagick/releases/download/7.1.2-31/ImageMagick-7.1.2-31-portable-Q16-x64.7z'
    & $7zExe x $tmp "-o$(Join-Path $binRaiz 'magick')" -y | Out-Null
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
if (-not (Test-Path (Join-Path $binRaiz 'pandoc\pandoc.exe'))) {
    Write-Host 'baixando Pandoc (markdown, html, docx...)...'
    $tmp = Join-Path $env:TEMP 'pandoc.zip'
    curl.exe -sL -o $tmp 'https://github.com/jgm/pandoc/releases/download/3.11/pandoc-3.11-windows-x86_64.zip'
    & $7zExe x $tmp "-o$(Join-Path $binRaiz 'pandoc-tmp')" -y | Out-Null
    New-Item -ItemType Directory -Force (Join-Path $binRaiz 'pandoc') | Out-Null
    Get-ChildItem (Join-Path $binRaiz 'pandoc-tmp\*\*') | Move-Item -Destination (Join-Path $binRaiz 'pandoc') -Force
    Remove-Item $tmp, (Join-Path $binRaiz 'pandoc-tmp') -Recurse -Force -ErrorAction SilentlyContinue
}
# LibreOffice e Calibre entram por "administrative install" (msiexec /a): extrai os
# arquivos sem instalar nada no sistema nem sujar o registro
if (-not (Test-Path (Join-Path $binRaiz 'libreoffice\program\soffice.exe'))) {
    Write-Host 'baixando LibreOffice (Word, Excel, PowerPoint, PDF) — 356 MB, demora...'
    $tmp = Join-Path $env:TEMP 'libre.msi'
    curl.exe -sL -o $tmp 'https://download.documentfoundation.org/libreoffice/stable/26.2.6/win/x86_64/LibreOffice_26.2.6_Win_x86-64.msi'
    msiexec /a $tmp TARGETDIR=(Join-Path $binRaiz 'libreoffice') /qn | Out-Null
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
if (-not (Test-Path (Join-Path $binRaiz 'calibre\PFiles64\Calibre2\ebook-convert.exe'))) {
    Write-Host 'baixando Calibre (e-books: epub, mobi, azw3) — 214 MB...'
    $tmp = Join-Path $env:TEMP 'calibre.msi'
    curl.exe -sL -o $tmp 'https://github.com/kovidgoyal/calibre/releases/download/v9.14.0/calibre-64bit-9.14.0.msi'
    msiexec /a $tmp TARGETDIR=(Join-Path $binRaiz 'calibre') /qn | Out-Null
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
if (-not (Test-Path (Join-Path $binRaiz 'realesrgan\realesrgan-ncnn-vulkan.exe'))) {
    Write-Host 'baixando Real-ESRGAN...'
    $tmp = Join-Path $env:TEMP 'realesrgan.zip'
    curl.exe -sL -o $tmp 'https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip'
    Expand-Archive $tmp (Join-Path $binRaiz 'realesrgan') -Force
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
if (-not (Test-Path (Join-Path $binRaiz 'birefnet\BiRefNet-general-epoch_244.onnx'))) {
    Write-Host 'baixando BiRefNet (remover fundo) — 928 MB...'
    New-Item -ItemType Directory -Force (Join-Path $binRaiz 'birefnet') | Out-Null
    curl.exe -L -o (Join-Path $binRaiz 'birefnet\BiRefNet-general-epoch_244.onnx') 'https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx'
}
python -c 'import onnxruntime, numpy, PIL' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'instalando onnxruntime/numpy/pillow (remover fundo)...'
    pip install --user onnxruntime numpy pillow | Out-Null
}
if (-not (Test-Path (Join-Path $binRaiz 'ort-dml\onnxruntime'))) {
    # GPU via DirectML, em pasta própria: onnxruntime-directml ocupa o MESMO namespace do
    # onnxruntime e o último instalado vence em silêncio (faster-whisper/magika usam o normal)
    Write-Host 'instalando onnxruntime-directml (GPU p/ remover fundo)...'
    pip install --no-deps --target (Join-Path $binRaiz 'ort-dml') onnxruntime-directml | Out-Null
}

# ---------- menu de contexto ----------
$presets = Get-Content (Join-Path $aqui 'presets.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$todasExts = $presets.PSObject.Properties.Value.exts | Where-Object { $_ -ne '*' -and $_ -notlike '~*' } | Sort-Object -Unique

# limpa instalação anterior (também é o caminho do -Desinstalar)
foreach ($ext in $todasExts) {
    reg delete "$classes\SystemFileAssociations\$ext\shell\MidiaHub" /f 2>$null | Out-Null
}
reg delete "$classes\*\shell\MidiaHubCompactar" /f 2>$null | Out-Null
reg delete "$classes\Directory\shell\MidiaHubCompactar" /f 2>$null | Out-Null
if ($Desinstalar) {
    Remove-Item (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Mídia Hub.lnk') -ErrorAction SilentlyContinue
    Write-Host 'Menu e atalho removidos.'; exit 0
}

function New-Verbo($chavePai, $nome, $rotulo, $preset) {
    # pythonw + --preset: sem janela de terminal — o arquivo entra na fila do app
    $k = "$chavePai\shell\$nome"
    reg add $k /v MUIVerb /t REG_SZ /d $rotulo /f | Out-Null
    reg add "$k\command" /ve /t REG_SZ /f /d `
        "`"$pythonw`" `"$app`" --preset $preset `"%1`"" | Out-Null
}

function New-Submenu($raiz, $rotulo, $propriedades, [switch]$ComAbrir) {
    reg add $raiz /v MUIVerb /t REG_SZ /d $rotulo /f | Out-Null
    reg add $raiz /v SubCommands /t REG_SZ /d '' /f | Out-Null
    reg add $raiz /v Icon /t REG_SZ /d $icone /f | Out-Null
    $i = 1
    if ($ComAbrir) {
        $k = "$raiz\shell\00-abrir"
        reg add $k /v MUIVerb /t REG_SZ /d 'Abrir no Mídia Hub…' /f | Out-Null
        reg add $k /v CommandFlags /t REG_DWORD /d 0x20 /f | Out-Null  # separador depois
        reg add "$k\command" /ve /t REG_SZ /f /d "`"$pythonw`" `"$app`" `"%1`"" | Out-Null
    }
    foreach ($p in $propriedades) {
        # prefixo numérico: o submenu ordena alfabeticamente pelo nome da chave
        New-Verbo $raiz ('{0:d2}-{1}' -f $i, $p.Name) $p.Value.rotulo $p.Name
        $i++
    }
}

# "Mídia ▸ Comprimir/Converter/Aprimorar ▸ preset" — um submenu por modo, senão
# viram 27 itens soltos numa lista só
$MODOS = [ordered]@{ comprimir = 'Comprimir'; converter = 'Converter'; aprimorar = 'Aprimorar' }

function New-MenuMidia($raiz, $propriedades) {
    reg add $raiz /v MUIVerb /t REG_SZ /d 'Mídia' /f | Out-Null
    reg add $raiz /v SubCommands /t REG_SZ /d '' /f | Out-Null
    reg add $raiz /v Icon /t REG_SZ /d $icone /f | Out-Null
    $k = "$raiz\shell\00-abrir"
    reg add $k /v MUIVerb /t REG_SZ /d 'Abrir no Mídia Hub…' /f | Out-Null
    reg add $k /v CommandFlags /t REG_DWORD /d 0x20 /f | Out-Null  # separador depois
    reg add "$k\command" /ve /t REG_SZ /f /d "`"$pythonw`" `"$app`" `"%1`"" | Out-Null
    $i = 1
    foreach ($modo in $MODOS.Keys) {
        $doModo = $propriedades | Where-Object { $_.Value.modo -eq $modo }
        if (-not $doModo) { continue }
        $sub = "$raiz\shell\$('{0:d2}' -f $i)-$modo"
        reg add $sub /v MUIVerb /t REG_SZ /d $MODOS[$modo] /f | Out-Null
        reg add $sub /v SubCommands /t REG_SZ /d '' /f | Out-Null
        $j = 1
        foreach ($p in $doModo) {
            New-Verbo $sub ('{0:d2}-{1}' -f $j, $p.Name) $p.Value.rotulo $p.Name
            $j++
        }
        $i++
    }
}

# menu "Mídia" por extensão, só com os presets que aceitam aquela extensão
foreach ($ext in $todasExts) {
    # imagem que pode ser animada também ganha "→ MP4" (o motor recusa se for parada)
    $doExt = $presets.PSObject.Properties | Where-Object { $_.Value.exts -contains $ext -or
        ($_.Name -eq 'video-para-mp4' -and $ext -in '.webp', '.png', '.avif') }
    if ($doExt) {
        New-MenuMidia "$classes\SystemFileAssociations\$ext\shell\MidiaHub" $doExt
    }
}

# menu "Compactar" em qualquer arquivo e em pastas (separado pra não duplicar "Mídia")
$compactar = $presets.PSObject.Properties | Where-Object { $_.Value.categoria -eq 'compactar' }
New-Submenu "$classes\*\shell\MidiaHubCompactar" 'Compactar' $compactar
New-Submenu "$classes\Directory\shell\MidiaHubCompactar" 'Compactar' $compactar

# atalho no Menu Iniciar
$lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Mídia Hub.lnk'
$ws = New-Object -ComObject WScript.Shell
$atalho = $ws.CreateShortcut($lnk)
$atalho.TargetPath = $pythonw
$atalho.Arguments = "`"$app`""
$atalho.WorkingDirectory = $aqui
$atalho.IconLocation = $icone
$atalho.Save()

# AppUserModelID no atalho: é o que faz a barra de tarefas tratar como app de
# verdade (nome/ícone próprios, fixar funciona) em vez de "Python"
if (-not ([System.Management.Automation.PSTypeName]'LnkAumid').Type) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

public static class LnkAumid {
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    class ShellLinkCo {}

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {
        int GetCount(out uint c);
        int GetAt(uint i, out PropKey k);
        int GetValue(ref PropKey k, out PropVar v);
        int SetValue(ref PropKey k, ref PropVar v);
        int Commit();
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PropKey { public Guid fmtid; public uint pid; }

    [StructLayout(LayoutKind.Explicit)]
    struct PropVar { [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr p; }

    public static void Set(string lnk, string aumid) {
        object link = new ShellLinkCo();
        ((IPersistFile)link).Load(lnk, 2); // STGM_READWRITE
        var chave = new PropKey {
            fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), pid = 5 };
        var valor = new PropVar { vt = 31, p = Marshal.StringToCoTaskMemUni(aumid) };
        var loja = (IPropertyStore)link;
        loja.SetValue(ref chave, ref valor);
        loja.Commit();
        ((IPersistFile)link).Save(lnk, true);
        Marshal.FreeCoTaskMem(valor.p);
    }
}
'@
}
[LnkAumid]::Set($lnk, 'RaymundoJMSN.MidiaHub')

$n = ($todasExts | Measure-Object).Count
Write-Host "Menu 'Mídia' instalado para $n extensões + 'Compactar' em arquivos e pastas."
Write-Host "Atalho 'Mídia Hub' criado no Menu Iniciar."
Write-Host "No Win11 fica em 'Mostrar mais opções'. Rodar de novo atualiza; -Desinstalar remove."
