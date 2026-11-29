#!/usr/bin/env bash
# 在甲骨文服务器上生成 OCI API 密钥对（私钥不离开服务器）
set -euo pipefail
D="${OCI_DIR:-$HOME/.oci}"
mkdir -p "$D"; chmod 700 "$D"

if [ -f "$D/oci_api_key.pem" ]; then
  echo "私钥已存在：$D/oci_api_key.pem（复用它）"
else
  openssl genrsa -out "$D/oci_api_key.pem" 2048 2>/dev/null
  chmod 600 "$D/oci_api_key.pem"
  echo "已生成私钥：$D/oci_api_key.pem"
fi

openssl rsa -pubout -in "$D/oci_api_key.pem" -out "$D/oci_api_key_public.pem" 2>/dev/null

TENANCY=$(curl -s -m 5 -H "Authorization: Bearer Oracle" \
  http://169.254.169.254/opc/v2/instance/ | \
  python3 -c "import sys,json;print(json.load(sys.stdin)['tenantId'])")

echo "Tenancy OCID: $TENANCY" > "$D/info.txt"

echo
echo "================ 复制下面整段（含首尾两行） ================"
cat "$D/oci_api_key_public.pem"
echo "=========================================================="
echo
echo "Tenancy OCID （已自动读出）: $TENANCY"
echo
echo "下一步：Oracle 控制台 → 右上头像 → My profile → API keys"
echo "        → Add API key → 选 Paste public key → 粘贴上面整段 → Add"
echo "        弹出的 Fingerprint（形如 12:34:ab:...）记下来"
