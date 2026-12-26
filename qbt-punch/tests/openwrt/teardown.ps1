# 清理 qbt-punch OpenWrt 实验栈（只删 compose 项目 qbt-owrt-lab 的资源，不动镜像和其他项目）
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
docker compose -f (Join-Path $here 'compose.yml') down --remove-orphans
Write-Host 'teardown done. 本地镜像 qbt-owrt-lab:24.10.5 与 assets/ 保留，可离线重新部署。'
