#!/usr/bin/env bash
# 版本递增 → 构建 → 覆盖安装 → 校验。
#
#   bash release.sh                   # 自动递增并装到手机
#   bash release.sh -n 0.2.0-proto    # 指定版本名
#   bash release.sh --build-only      # 只构建不安装
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

PROPS="$HERE/version.properties"

NAME_OVERRIDE=""
BUILD_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    -n) NAME_OVERRIDE="$2"; shift 2 ;;
    --build-only) BUILD_ONLY=1; shift ;;
    *) echo "未知参数：$1"; exit 1 ;;
  esac
done

# ---------- 1. 版本 +1 ----------
cur_code=$(grep -E '^VERSION_CODE=' "$PROPS" | cut -d= -f2 | tr -d ' \r')
cur_name=$(grep -E '^VERSION_NAME=' "$PROPS" | cut -d= -f2 | tr -d ' \r')
[ -n "$cur_code" ] && [ "$cur_code" -ge 0 ] || { echo "VERSION_CODE 无效"; exit 1; }
next_code=$((cur_code + 1))

if [ -n "$NAME_OVERRIDE" ]; then
  next_name="$NAME_OVERRIDE"
else
  next_name=$(printf '%s' "$cur_name" | awk -F'[-.]' 'BEGIN{OFS="-"} {core=$1"."$2"."($3+1); if (NF>=4) {s=""; for(i=4;i<=NF;i++) s=s (i>4?"-":"") $i; print core"-"s} else print core}' 2>/dev/null || printf '%s' "$cur_name")
  [ -n "$next_name" ] && [ "$next_name" != "$cur_name" ] || { echo "VERSION_NAME 格式无法递增：$cur_name"; exit 1; }
fi

{
  echo "# 版本迭代唯一真源。"
  echo "# 改这两行 = 发版；运行 release.sh 会自动把 VERSION_CODE 加一并构建覆盖安装。"
  echo "# 覆盖安装保留应用数据，卸载会清除模型文件。"
  echo "VERSION_CODE=$next_code"
  echo "VERSION_NAME=$next_name"
} > "$PROPS"

echo "▶ 版本：$cur_name ($cur_code)  →  $next_name ($next_code)"

# ---------- 2. 构建（环境由 build.sh 自动定位）----------
SO="$HERE/app/src/main/jniLibs/arm64-v8a/libfleet_llama.so"
if [ ! -f "$SO" ]; then
  echo "✗ 缺 $SO —— 先跑 bash build-llama.sh 编原生推理库"
  exit 1
fi

APK="$HERE/app/build/outputs/apk/debug/app-debug.apk"
rm -f "$APK"
echo "▶ 构建 debug APK（jniLibs 里的 .so 会一起打进去）…"
./build.sh debug

[ -f "$APK" ] || { echo "✗ 没产出 APK"; exit 1; }
SIZE_MB=$(awk -v b="$(wc -c < "$APK")" 'BEGIN{printf "%.1f", b/1048576}')
echo "▶ 产物：$APK（${SIZE_MB} MB）"

[ "$BUILD_ONLY" -eq 1 ] && { echo "✓ 只构建，未安装。"; exit 0; }

# ---------- 3. 覆盖安装 ----------
find_adb() {
  local d sdk
  [ -n "${ADB:-}" ] && [ -x "$ADB" ] && { printf '%s' "$ADB"; return 0; }
  d="$(command -v adb 2>/dev/null || true)"
  [ -n "$d" ] && { printf '%s' "$d"; return 0; }
  sdk="$(sed -n 's/^sdk\.dir=//p' "$HERE/local.properties" 2>/dev/null | tr -d '\r' \
        | sed 's/\\:/:/g; s/\\\\/\\/g' | head -1)"
  if [ -n "$sdk" ]; then
    sdk="$(cygpath -u "$sdk" 2>/dev/null || printf '%s' "$sdk")"
    for d in "$sdk/platform-tools/adb" "$sdk/platform-tools/adb.exe"; do
      [ -x "$d" ] && { printf '%s' "$d"; return 0; }
    done
  fi
  return 1
}
ADB="$(find_adb)" || { echo "✗ 找不到 adb（设 ADB 或安装 Android SDK platform-tools）"; exit 1; }

export MSYS_NO_PATHCONV=1
if ! "$ADB" devices | grep -qw "device$"; then
  echo "✗ 没检测到 USB 设备（adb devices 为空）"
  exit 1
fi

echo "▶ 覆盖安装（install -r，保留模型与数据）…"
APK_WIN=$(cygpath -m "$APK")
OUT=$("$ADB" install -r "$APK_WIN" 2>&1 | tail -3)
echo "$OUT"
case "$OUT" in
  *Success*) ;;
  *) echo "✗ 安装没成功，上面是原因"; exit 1 ;;
esac

# ---------- 4. 校验 ----------
sleep 1
INSTALLED=$("$ADB" shell dumpsys package app.skynet.tianwang.next 2>/dev/null \
  | grep -m1 'versionCode=' | tr -d '\r')
MODELS=$("$ADB" shell "ls /sdcard/Android/data/app.skynet.tianwang.next/files/models/ 2>/dev/null" \
  | tr -d '\r' | grep -c 'gguf' || true)

echo "▶ 手机实际：$INSTALLED"
echo "▶ 模型文件：${MODELS} 个还在"

if printf '%s' "$INSTALLED" | grep -q "versionCode=$next_code "; then
  echo "✓ 迭代完成：$next_name ($next_code) 已在手机上运行"
else
  echo "⚠ 装上了但版本号对不上预期 $next_code，检查是否被系统回滚"
  exit 1
fi
