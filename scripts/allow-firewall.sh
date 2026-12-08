#!/usr/bin/env bash
set -euo pipefail

# Research Hub nftables 防火墙放行脚本
# 作用：幂等修改 /etc/nftables.conf，在 table inet filter -> chain input 的 reject 规则前
#       插入 8770 端口的内网（LAN）与 Tailscale 放行规则，校验语法并立即生效；失败自动回滚。

NFT_CONF="/etc/nftables.conf"
PORT="8770"
IFACES=""
LAN_CIDRS="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
ALLOW_TAILSCALE=1
TAILSCALE_IFACE="tailscale0"
MODE="apply" # apply | remove
DRY_RUN=0

usage() {
  cat <<'EOF'
用法:
  sudo ./scripts/allow-firewall.sh [选项]

选项:
  --port PORT              放行 TCP 端口（默认: 8770）
  --ifaces IF1,IF2         放行的局域网网卡列表（留空时自动探测本机物理网卡，如 eth0,wlan0）
  --lan-cidrs CIDR1,CIDR2  允许访问的局域网 IPv4 网段（默认: 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16）
                           若只想放行当前子网可传: --lan-cidrs 192.168.1.0/24
  --no-tailscale           不添加 tailscale0 放行规则
  --remove                 撤销本脚本添加的 Research Hub 放行规则并重载防火墙
  --dry-run                仅预览 diff 与语法检查，不修改 /etc/nftables.conf
  --config PATH            指定 nftables 配置文件路径（默认: /etc/nftables.conf）
  -h, --help               显示帮助

示例:
  # 1. 先预览将要修改的内容（无需 sudo）
  ./scripts/allow-firewall.sh --dry-run

  # 2. 放行内网与 Tailscale 访问 8770 端口（推荐）
  sudo ./scripts/allow-firewall.sh

  # 3. 仅放行指定子网 + Tailscale
  sudo ./scripts/allow-firewall.sh --lan-cidrs 192.168.1.0/24

  # 4. 撤销放行规则
  sudo ./scripts/allow-firewall.sh --remove
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port 需要参数}"
      shift 2
      ;;
    --ifaces)
      IFACES="${2:?--ifaces 需要参数}"
      shift 2
      ;;
    --lan-cidrs)
      LAN_CIDRS="${2:?--lan-cidrs 需要参数}"
      shift 2
      ;;
    --no-tailscale)
      ALLOW_TAILSCALE=0
      shift
      ;;
    --remove)
      MODE="remove"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --config)
      NFT_CONF="${2:?--config 需要参数}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误：未知参数 $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

for cmd in python3 nft; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "错误：未找到必需命令 $cmd" >&2
    exit 1
  fi
done

if [[ -z "$IFACES" && "$MODE" == "apply" ]]; then
  # 自动探测本机非回环、非虚拟网桥物理网卡
  IFACES="$(python3 -c '
import os
skip = ("lo", "docker", "br-", "veth", "virbr", "cni", "flannel", "tailscale")
names = sorted(n for n in os.listdir("/sys/class/net") if not n.startswith(skip))
print(",".join(names))
' 2>/dev/null || true)"
  if [[ -z "$IFACES" ]]; then
    echo "错误：未能自动探测局域网网卡，请显式传入 --ifaces eth0,wlan0" >&2
    exit 1
  fi
fi

if [[ ! -f "$NFT_CONF" ]]; then
  echo "错误：找不到配置文件 $NFT_CONF" >&2
  exit 1
fi

if [[ "$DRY_RUN" -eq 0 && "$EUID" -ne 0 ]]; then
  echo "错误：修改 $NFT_CONF 并重载 nftables 需要 root 权限。" >&2
  echo "请使用 sudo 运行，或先加 --dry-run 预览：" >&2
  if [[ "$MODE" == "remove" ]]; then
    echo "  sudo $0 --remove" >&2
  else
    echo "  sudo $0" >&2
  fi
  exit 1
fi

TMP_FILE="$(mktemp "${TMPDIR:-/tmp}/nftables.research-hub.XXXXXX")"
STAGE_FILE=""
cleanup() {
  rm -f "$TMP_FILE"
  if [[ -n "$STAGE_FILE" ]]; then
    rm -f "$STAGE_FILE"
  fi
}
trap cleanup EXIT

python3 - "$NFT_CONF" "$TMP_FILE" "$MODE" "$PORT" "$IFACES" "$LAN_CIDRS" "$ALLOW_TAILSCALE" "$TAILSCALE_IFACE" <<'PY'
import ipaddress
import re
import sys
from pathlib import Path

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])
mode = sys.argv[3]
port_raw = sys.argv[4]
ifaces_raw = sys.argv[5]
cidrs_raw = sys.argv[6]
allow_tailscale = sys.argv[7] == "1"
tailscale_iface = sys.argv[8]

if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
    sys.exit(f"错误：无效端口号 {port_raw!r}（需为 1-65535）")
port = int(port_raw)

ifaces = [x.strip() for x in ifaces_raw.split(",") if x.strip()]
if mode == "apply" and not ifaces:
    sys.exit("错误：--ifaces 不能为空")
for iface in ifaces:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", iface):
        sys.exit(f"错误：无效网卡名 {iface!r}")

cidrs = [x.strip() for x in cidrs_raw.split(",") if x.strip()]
if mode == "apply" and not cidrs:
    sys.exit("错误：--lan-cidrs 不能为空")
normalized_cidrs = []
for c in cidrs:
    try:
        net = ipaddress.ip_network(c, strict=False)
    except ValueError as exc:
        sys.exit(f"错误：无效网段 {c!r}: {exc}")
    if net.version != 4:
        sys.exit(f"错误：--lan-cidrs 仅支持 IPv4 网段，收到 {c!r}")
    normalized_cidrs.append(str(net))

orig_text = src_path.read_text(encoding="utf-8")
lines = orig_text.splitlines(keepends=True)

# 1. 移除旧的 research-hub 管理块（保证完全幂等，并支持修改参数后重新应用）
begin_re = re.compile(r"^\s*#\s*research-hub:begin\b")
end_re = re.compile(r"^\s*#\s*research-hub:end\b")
cleaned = []
in_block = False
for line in lines:
    if begin_re.match(line):
        in_block = True
        continue
    if in_block:
        if end_re.match(line):
            in_block = False
        continue
    cleaned.append(line)

if in_block:
    sys.exit("错误：检测到未闭合的 '# research-hub:begin' 标记，请手动检查配置文件。")

if mode == "remove":
    dst_path.write_text("".join(cleaned), encoding="utf-8")
    sys.exit(0)

# 2. 精确定位 table inet filter -> chain input 的边界
table_start = None
chain_start = None
chain_end = None
brace_depth = 0
in_filter_table = False
table_depth = 0
in_input_chain = False
chain_depth = 0

for idx, raw_line in enumerate(cleaned):
    code = raw_line.split("#", 1)[0]
    opens = code.count("{")
    closes = code.count("}")

    if not in_filter_table and re.search(r"\btable\s+inet\s+filter\b", code):
        table_start = idx
        if opens > closes:
            in_filter_table = True
            table_depth = brace_depth + (opens - closes)

    elif in_filter_table and not in_input_chain and re.search(r"\bchain\s+input\b", code):
        chain_start = idx
        if opens > closes:
            in_input_chain = True
            chain_depth = brace_depth + (opens - closes)

    brace_depth += opens - closes

    if in_input_chain and brace_depth < chain_depth:
        chain_end = idx
        in_input_chain = False
        break

    if in_filter_table and brace_depth < table_depth:
        in_filter_table = False

if table_start is None or chain_start is None or chain_end is None:
    sys.exit("错误：未在配置文件中找到 'table inet filter { chain input { ... } }' 结构，已中止修改。")

# 3. 优先插在 chain input 中第一条 reject 规则之前；若无 reject 则插在 chain 结束前
insert_idx = chain_end
indent = "    "
for idx in range(chain_start + 1, chain_end):
    code = cleaned[idx].split("#", 1)[0]
    if re.search(r"\breject\b", code):
        insert_idx = idx
        m = re.match(r"^(\s*)", cleaned[idx])
        if m and m.group(1):
            indent = m.group(1)
        break
else:
    for idx in range(chain_start + 1, chain_end):
        if cleaned[idx].strip() and not cleaned[idx].lstrip().startswith("#"):
            m = re.match(r"^(\s*)", cleaned[idx])
            if m and m.group(1):
                indent = m.group(1)
            break

def fmt_set(items, quote=False):
    formatted = [f'"{x}"' if quote else x for x in items]
    if len(formatted) == 1:
        return formatted[0]
    return "{ " + ", ".join(formatted) + " }"

iface_expr = fmt_set(ifaces, quote=True)
cidr_expr = fmt_set(normalized_cidrs, quote=False)

block = [
    f"{indent}# research-hub:begin (port {port})\n",
    f'{indent}iifname {iface_expr} ip saddr {cidr_expr} tcp dport {port} accept comment "research-hub LAN access"\n',
]
if allow_tailscale:
    block.append(
        f'{indent}iifname "{tailscale_iface}" tcp dport {port} accept comment "research-hub Tailscale access"\n'
    )
block.append(f"{indent}# research-hub:end\n")

# 若插入位置前已有非空行且不是空行，保持可读性（若下一行就是 reject 且前一行已是空行，则紧贴前一块）
if insert_idx > chain_start + 1 and cleaned[insert_idx - 1].strip() == "":
    # 把新块放在空行之前，让 reject 之前保留原有的空行分隔
    insert_idx -= 1

result = cleaned[:insert_idx] + block + cleaned[insert_idx:]
dst_path.write_text("".join(result), encoding="utf-8")
PY

echo "=== 配置变更预览 ($NFT_CONF) ==="
if diff -u "$NFT_CONF" "$TMP_FILE"; then
  echo "(配置文件无内容变更)"
  HAS_CHANGES=0
else
  HAS_CHANGES=1
fi

echo
echo "=== 校验 nftables 语法 (nft -c -f) ==="
if [[ "$DRY_RUN" -eq 1 ]]; then
  if [[ "$EUID" -eq 0 ]]; then
    nft -c -f "$TMP_FILE"
    echo "语法校验通过。"
  else
    if nft -c -f "$TMP_FILE" 2>/dev/null; then
      echo "语法校验通过。"
    else
      echo "提示：非 root 下 nft -c -f 因内核 netlink 权限限制跳过；正式使用 sudo 执行时会严格校验语法，不通过绝不会写入配置。"
    fi
  fi
  echo
  echo "[dry-run] 未修改 $NFT_CONF，也未重载防火墙。"
  exit 0
fi

nft -c -f "$TMP_FILE"
echo "语法校验通过。"

BACKUP_FILE=""
if [[ "$HAS_CHANGES" -eq 1 ]]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  BACKUP_FILE="${NFT_CONF}.bak.${TS}"
  cp -a "$NFT_CONF" "$BACKUP_FILE"
  echo "已备份原配置至: $BACKUP_FILE"

  # 在同目录写临时文件后原子替换，保留原文件权限
  STAGE_FILE="$(mktemp "${NFT_CONF}.tmp.XXXXXX")"
  chmod --reference="$NFT_CONF" "$STAGE_FILE" 2>/dev/null || chmod 0644 "$STAGE_FILE"
  cat "$TMP_FILE" > "$STAGE_FILE"
  mv -f "$STAGE_FILE" "$NFT_CONF"
  STAGE_FILE=""
  echo "已更新配置: $NFT_CONF"
fi

echo
echo "=== 重载 nftables 规则 ==="
if ! nft -f "$NFT_CONF"; then
  echo "错误：加载 $NFT_CONF 失败！" >&2
  if [[ -n "$BACKUP_FILE" && -f "$BACKUP_FILE" ]]; then
    echo "正在自动回滚至 $BACKUP_FILE ..." >&2
    cp -a "$BACKUP_FILE" "$NFT_CONF"
    nft -f "$NFT_CONF" || true
  fi
  exit 1
fi

echo "规则已生效。"
echo
echo "=== 当前内核 chain input 中的 Research Hub 规则 ==="
if ! nft list chain inet filter input | grep -E "research-hub|dport ${PORT}\b"; then
  if [[ "$MODE" == "remove" ]]; then
    echo "(已确认端口 ${PORT} 的 Research Hub 规则已移除)"
  else
    echo "警告：未在 nft list 输出中匹配到端口 ${PORT}，请检查 nft list ruleset。" >&2
  fi
fi

if command -v systemctl >/dev/null 2>&1; then
  ENABLED_STATE="$(systemctl is-enabled nftables.service 2>/dev/null || true)"
  echo
  echo "nftables.service 开机自启状态: ${ENABLED_STATE:-unknown}"
  if [[ "$ENABLED_STATE" != "enabled" ]]; then
    echo "提示：如需重启后自动生效，可执行: sudo systemctl enable nftables.service"
  fi
fi
