#!/usr/bin/env bash
# 手机端 Gradle 构建：自动定位 JDK、Android SDK 与 Gradle。
#
# 用法：
#   bash build.sh                          # release APK
#   bash build.sh debug                    # debug APK
#   bash build.sh :app:compileDebugKotlin  # 直接执行 Gradle 任务
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

MODE="${1:-release}"

die() { printf '%s\n' "$*" >&2; exit 1; }

win_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1" 2>/dev/null || printf '%s' "$1"
  else
    printf '%s' "$1"
  fi
}

unix_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -u "$1" 2>/dev/null || printf '%s' "$1"
  else
    printf '%s' "$1"
  fi
}

drive_roots() {
  local l d
  for l in c d e f g h i j k l m n o p q r s t u v w x y z; do
    for d in "/$l" "/mnt/$l"; do
      [ -d "$d" ] || continue
      printf '%s\n' "$d"
    done
  done
}

# 输出 javac 主版本；不可用时返回非 0
jdk_major() {
  local j v
  for j in "$1/bin/javac" "$1/bin/javac.exe"; do
    [ -x "$j" ] || continue
    v="$("$j" -version 2>&1 | sed -n 's/^javac \([0-9][0-9.]*\).*/\1/p' | head -1)"
    [ -n "$v" ] || continue
    case "$v" in
      1.*) v="${v#1.}"; v="${v%%.*}" ;;
      *.*) v="${v%%.*}" ;;
    esac
    printf '%s' "$v"
    return 0
  done
  return 1
}

JDK_BEST=""
JDK_BEST_V=0

consider_jdk() {
  local d="$1" v
  v="$(jdk_major "$d")" || return 0
  [ "$v" -ge 17 ] 2>/dev/null || return 0
  if [ "$v" -gt "$JDK_BEST_V" ]; then
    JDK_BEST="$d"
    JDK_BEST_V="$v"
  fi
}

find_jdk() {
  local d root top c
  # 先验证 JAVA_HOME 与 PATH 上的 javac；无效值直接绕过，不改系统环境变量
  for d in "${JAVA_HOME:-}" \
           "$(command -v javac >/dev/null 2>&1 && cd "$(dirname "$(command -v javac)")/.." && pwd)"; do
    [ -n "$d" ] && consider_jdk "$d"
  done

  # 各盘常见工具目录浅层搜索，取满足要求的最高版本
  while IFS= read -r root; do
    [ -d "$root" ] || continue
    for c in "$root"/*jdk*; do
      [ -d "$c" ] && consider_jdk "$c"
    done
    for top in "$root"/*; do
      [ -d "$top" ] || continue
      case "$(basename "$top")" in
        _tools|DevTools|dev|Java|tools|Program\ Files|Program\ Files\ \(x86\)|Android|Android\ Studio|scoop|huanjie|sdk) ;;
        *) continue ;;
      esac
      while IFS= read -r c; do
        consider_jdk "$c"
      done < <(find "$top" -maxdepth 3 -type d \( -iname 'jdk*' -o -iname 'jbr' \) 2>/dev/null)
    done
  done < <(drive_roots)

  [ -n "$JDK_BEST" ] || die "找不到 JDK 17+：JAVA_HOME=${JAVA_HOME:-<空>} 及常见工具目录均未命中"
  printf '%s' "$JDK_BEST"
}

valid_sdk() {
  [ -d "$1/platforms/android-35" ] && [ -d "$1/build-tools" ]
}

# 工作区 build/ 下的兼容映射只在自己生成时复用，不当作真实 SDK 去探测
skip_generated_sdk() {
  case "$1" in
    "$HERE"/build/*)
      [ "$1" = "$HERE/build/sdk-compat" ] && return 1
      return 0 ;;
  esac
  return 1
}

find_sdk() {
  local d root top c
  for d in "${ANDROID_HOME:-}" "${ANDROID_SDK_ROOT:-}" \
           "$HOME/Android/Sdk" "$HOME/AppData/Local/Android/Sdk"; do
    [ -n "$d" ] || continue
    skip_generated_sdk "$d" && continue
    valid_sdk "$d" && { printf '%s' "$d"; return 0; }
  done

  if [ -f local.properties ]; then
    d="$(sed -n 's/^sdk\.dir=//p' local.properties | tr -d '\r' \
        | sed 's/\\:/:/g; s/\\\\/\\/g' | head -1)"
    if [ -n "$d" ]; then
      d="$(unix_path "$d")"
      skip_generated_sdk "$d" || { valid_sdk "$d" && { printf '%s' "$d"; return 0; }; }
    fi
  fi

  while IFS= read -r root; do
    [ -d "$root" ] || continue
    for c in "$root"/android-sdk "$root"/sdk "$root"/Android/Sdk; do
      skip_generated_sdk "$c" && continue
      valid_sdk "$c" && { printf '%s' "$c"; return 0; }
    done
    for top in "$root"/*; do
      [ -d "$top" ] || continue
      skip_generated_sdk "$top" && continue
      while IFS= read -r c; do
        skip_generated_sdk "$c" && continue
        valid_sdk "$c" && { printf '%s' "$c"; return 0; }
      done < <(find "$top" -maxdepth 3 -type d \( -iname 'android-sdk*' -o -iname 'sdk' \) 2>/dev/null)
    done
  done < <(drive_roots)

  return 1
}

write_local_properties() {
  local win esc cur
  win="$(win_path "$1")"
  esc="${win//\\/\\\\}"
  esc="${esc//:/\\:}"
  cur=""
  [ -f local.properties ] && cur="$(tr -d '\r' < local.properties)"
  [ "$cur" = "sdk.dir=$esc" ] || printf 'sdk.dir=%s\n' "$esc" > local.properties
}

# 检测 build-tools 目录名与元数据声明版本是否一致；不一致输出「目录名|声明版本」
bt_mismatch() {
  local sdk="$1" d name rev xml_path declared
  for d in "$sdk"/build-tools/*; do
    [ -d "$d" ] || continue
    name="$(basename "$d")"
    rev="$(sed -n 's/^Pkg\.Revision=//p' "$d/source.properties" 2>/dev/null | tr -d '\r' | head -1)"
    xml_path="$(sed -n 's/.*localPackage path="build-tools;\([^"]*\)".*/\1/p' \
                "$d/package.xml" 2>/dev/null | head -1)"
    declared="${rev:-$xml_path}"
    [ -n "$declared" ] || continue
    if [ "$declared" != "$name" ]; then
      printf '%s|%s' "$name" "$declared"
      return 0
    fi
  done
  return 1
}

link_dir() {
  local src="$1" dst="$2"
  [ -e "$dst" ] && rm -rf "$dst"
  if command -v cygpath >/dev/null 2>&1 && command -v cmd >/dev/null 2>&1; then
    if cmd //c mklink //J "$(cygpath -w "$dst")" "$(cygpath -w "$src")" >/dev/null 2>&1; then
      return 0
    fi
  fi
  ln -s "$src" "$dst" 2>/dev/null || cp -R "$src" "$dst"
}

patch_bt_meta() {
  local dir="$1" ver="$2" maj min mic
  IFS=. read -r maj min mic <<< "$ver"
  local sp="$dir/source.properties" px="$dir/package.xml"
  if [ -f "$sp" ]; then
    sed -i.bak -E "s/^Pkg\.Revision=.*/Pkg.Revision=$ver/" "$sp"
    rm -f "$sp.bak"
  fi
  if [ -f "$px" ]; then
    sed -i.bak -E \
      -e "s|localPackage path=\"build-tools;[^\"]*\"|localPackage path=\"build-tools;$ver\"|" \
      -e "s|<revision><major>[0-9]+</major><minor>[0-9]+</minor><micro>[0-9]+</micro></revision>|<revision><major>$maj</major><minor>$min</minor><micro>$mic</micro></revision>|" \
      -e "s|<display-name>Android SDK Build-Tools [^<]*</display-name>|<display-name>Android SDK Build-Tools $ver</display-name>|" \
      "$px"
    rm -f "$px.bak"
  fi
}

# 在工作区 build/ 下按元数据声明的版本生成兼容 SDK；不改动原 SDK
make_compat_sdk() {
  local real_sdk="$1" mismatch="$2" compat="$HERE/build/sdk-compat"
  local dir_name declared src dst d p extra
  dir_name="${mismatch%%|*}"
  declared="${mismatch##*|}"
  mkdir -p "$compat/build-tools" "$compat/platforms"
  src="$real_sdk/build-tools/$dir_name"
  dst="$compat/build-tools/$declared"
  rm -rf "$dst"
  cp -R "$src" "$dst"
  patch_bt_meta "$dst" "$declared"
  for d in "$real_sdk"/build-tools/*; do
    [ -d "$d" ] || continue
    [ "$(basename "$d")" = "$dir_name" ] && continue
    link_dir "$d" "$compat/build-tools/$(basename "$d")"
  done
  for p in "$real_sdk"/platforms/*; do
    [ -d "$p" ] || continue
    link_dir "$p" "$compat/platforms/$(basename "$p")"
  done
  for extra in platform-tools ndk cmdline-tools tools licenses; do
    [ -d "$real_sdk/$extra" ] && link_dir "$real_sdk/$extra" "$compat/$extra"
  done
  printf '%s' "$compat"
}

JAVA_HOME="$(find_jdk)"
export JAVA_HOME

SDK="$(find_sdk)" || die "找不到 Android SDK（需含 platforms/android-35 与 build-tools）"
if mismatch="$(bt_mismatch "$SDK")"; then
  echo "SDK 元数据不一致：build-tools/${mismatch%%|*} 声明为 ${mismatch##*|}，生成兼容映射"
  SDK="$(make_compat_sdk "$SDK" "$mismatch")"
  export ANDROID_HOME="$SDK"
  export ANDROID_SDK_ROOT="$SDK"
fi
write_local_properties "$SDK"

find_gradle_home() {
  local d root c
  for d in "${GRADLE_USER_HOME:-}" "$HOME/.gradle" "${USERPROFILE:-}/.gradle"; do
    [ -n "$d" ] && [ -d "$d/wrapper/dists" ] && { printf '%s' "$d"; return 0; }
  done
  while IFS= read -r root; do
    [ -d "$root" ] || continue
    for c in "$root"/.gradle "$root"/gradle-home; do
      [ -d "$c/wrapper/dists" ] && { printf '%s' "$c"; return 0; }
    done
  done < <(drive_roots)
  return 1
}

GRADLE_USER_HOME="$(find_gradle_home || printf '%s' "$HOME/.gradle")"
export GRADLE_USER_HOME

# 宿主注入的超长环境变量会让 Gradle 启动脚本里的 xargs 超过 exec 上限
while IFS= read -r entry; do
  name="${entry%%=*}"
  val="${entry#*=}"
  case "$name" in
    PATH|HOME|JAVA_HOME|GRADLE_USER_HOME|USERPROFILE|SYSTEMROOT|TEMP|TMP) continue ;;
  esac
  [ "${#val}" -gt 8192 ] && unset "$name" 2>/dev/null || true
done < <(env)

echo "JAVA     = $JAVA_HOME (javac $(jdk_major "$JAVA_HOME"))"
echo "SDK      = $SDK"
echo "GRADLE_HOME = $GRADLE_USER_HOME"

if [ -n "${GRADLE_BIN:-}" ]; then
  GRADLE_CMD=("$GRADLE_BIN")
elif [ -f ./gradlew ]; then
  GRADLE_CMD=(bash ./gradlew)
else
  g="$(command -v gradle 2>/dev/null || true)"
  [ -n "$g" ] || die "找不到 Gradle：需要项目自带 gradlew 或设置 GRADLE_BIN"
  GRADLE_CMD=("$g")
fi
"${GRADLE_CMD[@]}" --version >/dev/null 2>&1 || die "Gradle 不可用：${GRADLE_CMD[*]}"
echo "GRADLE   = ${GRADLE_CMD[*]}"

if [[ "$MODE" == :* ]]; then
  "${GRADLE_CMD[@]}" "$MODE" "${@:2}" --console=plain
  exit 0
fi

case "$MODE" in
  debug)   TASK=":app:assembleDebug";   APK="app/build/outputs/apk/debug/app-debug.apk" ;;
  release) TASK=":app:assembleRelease"; APK="app/build/outputs/apk/release/app-release.apk" ;;
  *) die "用法：$0 [release|debug|<Gradle 任务>]" ;;
esac

rm -f "$APK"
"${GRADLE_CMD[@]}" "$TASK" --console=plain -q

mkdir -p build
cp "$APK" build/tianwang-next.apk
SIZE="$(wc -c < build/tianwang-next.apk | tr -d ' ')"
echo "--------"
echo "产物：tianwang_app/build/tianwang-next.apk  ${SIZE} 字节（$MODE）"
echo "安装：adb install -r tianwang_app/build/tianwang-next.apk"
