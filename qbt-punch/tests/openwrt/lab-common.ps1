# 实验脚本共用辅助：真实 SOAP over TCP（字节级 Content-Length，避免 PowerShell 换行转换破坏报文）
$script:LabClient = 'qbtowrt-client1'
$script:LabRouter = 'qbtowrt-router'
$script:LabHere = Split-Path -Parent $MyInvocation.MyCommand.Path

function Invoke-UpnpSoap {
  param(
    [Parameter(Mandatory)][ValidateSet('AddPortMapping','DeletePortMapping','GetSpecificPortMappingEntry','GetPortMappingNumberOfEntries')][string]$Action,
    [string]$ExternalPort = '',
    [string]$InternalPort = '',
    [string]$InternalClient = '10.100.0.2',
    [string]$Protocol = 'TCP',
    [int]$LeaseDuration = 0,
    [string]$Description = 'qbt-lab',
    [string]$RemoteHost = ''
  )
  $body = switch ($Action) {
    'AddPortMapping' {
      '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:AddPortMapping xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1"><NewRemoteHost>' + $RemoteHost + '</NewRemoteHost><NewExternalPort>' + $ExternalPort + '</NewExternalPort><NewProtocol>' + $Protocol + '</NewProtocol><NewInternalPort>' + $InternalPort + '</NewInternalPort><NewInternalClient>' + $InternalClient + '</NewInternalClient><NewEnabled>1</NewEnabled><NewPortMappingDescription>' + $Description + '</NewPortMappingDescription><NewLeaseDuration>' + $LeaseDuration + '</NewLeaseDuration></u:AddPortMapping></s:Body></s:Envelope>'
    }
    'DeletePortMapping' {
      '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:DeletePortMapping xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1"><NewRemoteHost>' + $RemoteHost + '</NewRemoteHost><NewExternalPort>' + $ExternalPort + '</NewExternalPort><NewProtocol>' + $Protocol + '</NewProtocol></u:DeletePortMapping></s:Body></s:Envelope>'
    }
    'GetSpecificPortMappingEntry' {
      '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:GetSpecificPortMappingEntry xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1"><NewRemoteHost>' + $RemoteHost + '</NewRemoteHost><NewExternalPort>' + $ExternalPort + '</NewExternalPort><NewProtocol>' + $Protocol + '</NewProtocol></u:GetSpecificPortMappingEntry></s:Body></s:Envelope>'
    }
    'GetPortMappingNumberOfEntries' {
      '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:GetPortMappingNumberOfEntries xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1"></u:GetPortMappingNumberOfEntries></s:Body></s:Envelope>'
    }
  }
  $enc = [System.Text.Encoding]::ASCII
  $bodyBytes = $enc.GetBytes($body)
  $header = "POST /ctl/IPConn HTTP/1.1`r`nHOST: 10.100.0.1:5000`r`nCONTENT-TYPE: text/xml; charset=`"utf-8`"`r`nSOAPACTION: `"urn:schemas-upnp-org:service:WANIPConnection:1#$Action`"`r`nCONTENT-LENGTH: $($bodyBytes.Length)`r`nCONNECTION: close`r`n`r`n"
  $all = New-Object byte[] ($enc.GetByteCount($header) + $bodyBytes.Length)
  [Array]::Copy($enc.GetBytes($header), 0, $all, 0, $header.Length)
  [Array]::Copy($bodyBytes, 0, $all, $header.Length, $bodyBytes.Length)

  $localTmp = Join-Path $env:TEMP ("qbt-soap-{0}.req" -f [guid]::NewGuid().ToString('N'))
  [System.IO.File]::WriteAllBytes($localTmp, $all)
  try {
    docker cp $localTmp "${script:LabClient}:/tmp/soap-req.bin" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'docker cp SOAP request failed' }
    $resp = (docker exec $script:LabClient sh -c 'nc 10.100.0.1 5000 < /tmp/soap-req.bin' 2>&1) -join "`n"
  } finally {
    Remove-Item $localTmp -Force -ErrorAction SilentlyContinue
  }
  $ok = ($resp -match 'HTTP/1\.1 200 OK') -and ($resp -notmatch '<errorCode>')
  $errCode = ''
  if ($resp -match '<errorCode>(\d+)</errorCode>') { $errCode = $Matches[1] }
  return [pscustomobject]@{ Action = $Action; ExternalPort = $ExternalPort; Ok = $ok; ErrorCode = $errCode; Raw = $resp }
}

function Reset-LabRouter {
  # 重建路由器容器以获得全新 netns（零 conntrack、零旧 nft 规则）；客户端/目标容器与后台探针保持运行
  docker compose -f (Join-Path $script:LabHere 'compose.yml') up -d --force-recreate --no-deps --wait router | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'recreate router failed' }
}

function Invoke-RouterNft {
  param([string]$NftCommand = 'list ruleset')
  $argList = @($NftCommand -split '\s+' | Where-Object { $_ -ne '' })
  return (docker exec $script:LabRouter nft @argList 2>&1) -join "`n"
}
