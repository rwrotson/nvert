$ErrorActionPreference = 'Stop'

if (-not [System.IO.Path]::IsPathFullyQualified($env:NVERT_NATIVE_PREFIX)) {
    throw 'NVERT_NATIVE_PREFIX must be an absolute path'
}

$work = Join-Path $env:RUNNER_TEMP 'nvert-native-sources'
New-Item -ItemType Directory -Force $work, $env:NVERT_NATIVE_PREFIX | Out-Null

function Get-VerifiedArchive {
    param([string]$Url, [string]$Name, [string]$Sha256)
    $archive = Join-Path $work $Name
    & curl.exe --fail --location --retry 3 --output $archive $Url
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
    'https://github.com/qpdf/qpdf/releases/download/v12.4.2/qpdf-12.4.2.tar.gz' `
    'qpdf-12.4.2.tar.gz' `
    '8a58af5b6141319287c1883bec8bd1bd545b7567b7fc5e6ce5d25a1c85f36397'
$qpdf = Join-Path $work 'qpdf-12.4.2'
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
Copy-Item (Join-Path $qpdf 'LICENSE.txt') $env:NVERT_NATIVE_PREFIX

Get-VerifiedArchive `
    'https://downloads.sourceforge.net/project/lcms/lcms/2.19.1/lcms2-2.19.1.tar.gz' `
    'lcms2-2.19.1.tar.gz' `
    'bfc54f7bab59fbc921012014a8032e4cba4abd46db47d46b76416a8c0b2815c8'
$lcms = Join-Path $work 'lcms2-2.19.1'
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
