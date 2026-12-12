$ErrorActionPreference = 'Stop'

if (-not [System.IO.Path]::IsPathFullyQualified($env:NVERT_NATIVE_PREFIX)) {
    throw 'NVERT_NATIVE_PREFIX must be an absolute path'
}

$work = Join-Path $env:RUNNER_TEMP 'nvert-native-sources'
New-Item -ItemType Directory -Force $work, $env:NVERT_NATIVE_PREFIX | Out-Null

function Get-VerifiedArchive {
    param([string]$Url, [string]$Name, [string]$Sha256)
    $archive = Join-Path $work $Name
    & curl.exe --fail --location --retry 3 --retry-all-errors --connect-timeout 15 --max-time 120 --output $archive $Url
    if ($LASTEXITCODE -ne 0) { throw "Failed to download $Name" }
    if ((Get-FileHash $archive -Algorithm SHA256).Hash -ne $Sha256) {
        throw "SHA256 mismatch for $Name"
    }
    & tar.exe -xzf $archive -C $work
    if ($LASTEXITCODE -ne 0) { throw "Failed to extract $Name" }
}

$vcpkg = Join-Path $env:VCPKG_INSTALLATION_ROOT 'vcpkg.exe'
& $vcpkg install 'zlib:x64-windows-static' 'libjpeg-turbo:x64-windows-static' 'openssl:x64-windows-static'
if ($LASTEXITCODE -ne 0) { throw 'vcpkg dependency installation failed' }

Get-VerifiedArchive `
    'https://github.com/qpdf/qpdf/releases/download/v12.4.3/qpdf-12.4.3.tar.gz' `
    'qpdf-12.4.3.tar.gz' `
    'c65364f01a47bdbbe3347288fcb47974138192b780827ef815fc677429733563'
$qpdf = Join-Path $work 'qpdf-12.4.3'
$vcpkgInstalled = Join-Path $qpdf 'vcpkg/installed'
New-Item -ItemType Directory -Force $vcpkgInstalled | Out-Null
Copy-Item -Recurse (Join-Path $env:VCPKG_INSTALLATION_ROOT 'installed/x64-windows-static') $vcpkgInstalled
$qpdfBuild = Join-Path $work 'qpdf-build'
& cmake -S $qpdf -B $qpdfBuild -G 'Visual Studio 17 2022' -A x64 `
    "-DCMAKE_INSTALL_PREFIX=$env:NVERT_NATIVE_PREFIX" `
    '-DBUILD_STATIC_LIBS=OFF' '-DBUILD_DOC=OFF' '-DVCPKG_TRIPLE_PREFIX=x64'
if ($LASTEXITCODE -ne 0) { throw 'qpdf configuration failed' }
& cmake --build $qpdfBuild --config Release --parallel 2 --target libqpdf
if ($LASTEXITCODE -ne 0) { throw 'qpdf build failed' }
& cmake --install $qpdfBuild --config Release --component lib
if ($LASTEXITCODE -ne 0) { throw 'qpdf library installation failed' }
& cmake --install $qpdfBuild --config Release --component dev
if ($LASTEXITCODE -ne 0) { throw 'qpdf headers installation failed' }
# qpdf leaves its Windows DLL and import library in the default component.
& cmake --install $qpdfBuild --config Release --component Unspecified
if ($LASTEXITCODE -ne 0) { throw 'qpdf Windows runtime and import library installation failed' }
if (-not (Test-Path "$env:NVERT_NATIVE_PREFIX/lib/qpdf.lib") -or
    -not (Get-ChildItem "$env:NVERT_NATIVE_PREFIX/bin" -Filter 'qpdf*.dll')) {
    throw 'qpdf installation is missing its Windows DLL or import library'
}
Copy-Item (Join-Path $qpdf 'LICENSE.txt') $env:NVERT_NATIVE_PREFIX

Get-VerifiedArchive `
    'https://github.com/mm2/Little-CMS/releases/download/lcms2.20/lcms2-2.20.tar.gz' `
    'lcms2-2.20.tar.gz' `
    '18ff5504fa9cc8a2b1f3591180d90ead16c8a2ea78e530523b46eab70e1ca6b9'
$lcms = Join-Path $work 'lcms2-2.20'
$lcmsBuild = Join-Path $work 'lcms-build'
& cmake -S $lcms -B $lcmsBuild -G 'Visual Studio 17 2022' -A x64 `
    "-DCMAKE_INSTALL_PREFIX=$env:NVERT_NATIVE_PREFIX" `
    '-DLCMS2_BUILD_STATIC=OFF' '-DLCMS2_BUILD_TOOLS=OFF' '-DLCMS2_BUILD_TESTS=OFF'
if ($LASTEXITCODE -ne 0) { throw 'Little CMS configuration failed' }
& cmake --build $lcmsBuild --config Release --parallel 2
if ($LASTEXITCODE -ne 0) { throw 'Little CMS build failed' }
& cmake --install $lcmsBuild --config Release
if ($LASTEXITCODE -ne 0) { throw 'Little CMS installation failed' }
Copy-Item (Join-Path $lcms 'LICENSE') $env:NVERT_NATIVE_PREFIX
