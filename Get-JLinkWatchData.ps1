param(
    [ValidateSet('status','variables','history','start','stop','reset','watch-add','watch-remove','compile','download','keil')][string]$Query = 'variables',
    [string]$Variable = '',
    [int]$Limit = 1000,
    [long]$AfterId = 0,
    [string]$Endpoint = (Join-Path $PSScriptRoot 'endpoint.json'),
    [string]$JobId = ''
)
$ErrorActionPreference = 'Stop'
# 从软件本次运行生成的文件读取接口地址和密钥，不输出密钥。
if (-not (Test-Path -LiteralPath $Endpoint)) {
    $candidate = Join-Path $PSScriptRoot 'dist\JLinkWatch\endpoint.json'
    if (Test-Path -LiteralPath $candidate) { $Endpoint = $candidate }
    else { throw '请先启动 JLinkWatch 软件。' }
}
$config = Get-Content -LiteralPath $Endpoint -Raw | ConvertFrom-Json
$route = '/api/' + $Query.Replace('-', '/')
if ($Query -eq 'history') {
    $route += '?variable=' + [Uri]::EscapeDataString($Variable) + '&limit=' + $Limit + '&after_id=' + $AfterId
}
if ($Query -eq 'keil' -and $JobId) {
    $route += '?job_id=' + [Uri]::EscapeDataString($JobId)
}
$arguments = @{Uri=($config.baseUrl + $route); Headers=@{'X-JLinkWatch-Token'=$config.token}; TimeoutSec=10}
if ($Query -in ('start','stop','reset','watch-add','watch-remove','compile','download')) {
    $arguments.Method = 'POST'
    if ($Query -in ('watch-add','watch-remove')) {
        $arguments.ContentType = 'application/json; charset=utf-8'
        $arguments.Body = [Text.Encoding]::UTF8.GetBytes((@{name=$Variable} | ConvertTo-Json -Compress))
    }
}
Invoke-RestMethod @arguments | ConvertTo-Json -Depth 8
