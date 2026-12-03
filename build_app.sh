#!/bin/bash
# 把项目打包成 macOS .app。产物：dist/抖音聚合采集.app
#
# 做法：不用 py2app/pyinstaller，直接手搓 bundle 结构。
# 好处是可控、可读、出问题好排查；代价是包会带上整个 Python。

set -e
cd "$(dirname "$0")"

APP_NAME="抖音聚合采集"
BUNDLE="dist/${APP_NAME}.app"
BASE_PY="/opt/anaconda3"

echo "==> 清理旧产物"
rm -rf "$BUNDLE" dist/_stage
mkdir -p dist

echo "==> 建 bundle 骨架"
mkdir -p "$BUNDLE/Contents/MacOS"
mkdir -p "$BUNDLE/Contents/Resources"

echo "==> 拷贝源码"
cp -R src "$BUNDLE/Contents/Resources/src"
rm -rf "$BUNDLE/Contents/Resources/src/__pycache__"
find "$BUNDLE/Contents/Resources/src" -name "*.pyc" -delete

echo "==> 拷贝 launcher"
cp app/launcher.py "$BUNDLE/Contents/Resources/launcher.py"

echo "==> 拷贝 Python 运行时"
# anaconda 整个 lib 有 3G（Qt/LLVM/clang 占绝大部分），本应用只用标准库 +
# tkinter + wreq。按白名单拷，避免打个 3G 的包。
PY_ROOT="$BUNDLE/Contents/Resources/python"
mkdir -p "$PY_ROOT/bin" "$PY_ROOT/lib"

# 1. python 本体和它的动态库
cp "$BASE_PY/bin/python3.13" "$PY_ROOT/bin/python3" 2>/dev/null || \
  cp "$BASE_PY/bin/python3" "$PY_ROOT/bin/python3"
chmod +x "$PY_ROOT/bin/python3"

# 2. 标准库（去掉 test/idlelib/tkinter 的测试数据）
rsync -a --quiet \
  --exclude 'test/' --exclude 'tests/' --exclude 'idlelib/' \
  --exclude '__pycache__/' --exclude '*.pyc' \
  --exclude 'site-packages/' \
  "$BASE_PY/lib/python3.13/" "$PY_ROOT/lib/python3.13/"

# 3. site-packages 只挑 wreq 和它的依赖
mkdir -p "$PY_ROOT/lib/python3.13/site-packages"
for pkg in wreq wreq-*.dist-info; do
  [ -e "$BASE_PY/lib/python3.13/site-packages/$pkg" ] && \
    cp -R "$BASE_PY/lib/python3.13/site-packages/$pkg" \
          "$PY_ROOT/lib/python3.13/site-packages/" 2>/dev/null
done

# 4. tcl/tk 运行时（tkinter 必需）
for d in tcl8.6 tk8.6 tcl8 tcl8.6.16 tk8.6.16; do
  [ -d "$BASE_PY/lib/$d" ] && cp -R "$BASE_PY/lib/$d" "$PY_ROOT/lib/" 2>/dev/null
done

# 5. 动态库：用 otool 递归解析真实依赖，只拷用得上的。
#    直接全拷会把 openblas/arrow/icu 这些几十 MB 的科研库带进来（809M）。
collect_dylibs() {
  local dest="$1"; shift
  local -a queue=("$@")
  local seen=""
  while [ ${#queue[@]} -gt 0 ]; do
    local f="${queue[0]}"; queue=("${queue[@]:1}")
    [ -z "$f" ] && continue
    case " $seen " in *" $f "*) continue;; esac
    seen="$seen $f"
    [ -f "$f" ] || continue
    local base; base=$(basename "$f")
    [ -e "$dest/$base" ] || cp "$f" "$dest/" 2>/dev/null
    # 找它依赖的、位于 anaconda 内的库
    while IFS= read -r dep; do
      case "$dep" in
        @rpath/*) dep="$BASE_PY/lib/${dep#@rpath/}";;
        "$BASE_PY"/*) ;;
        *) continue;;
      esac
      [ -f "$dep" ] && queue+=("$dep")
    done < <(otool -L "$f" 2>/dev/null | tail -n +2 | awk '{print $1}')
  done
}

# 从 python 本体、tcl/tk、以及所有 C 扩展出发递归收集
SEEDS=("$BASE_PY/lib/libpython3.13.dylib"
       "$BASE_PY/lib/libtcl8.6.dylib"
       "$BASE_PY/lib/libtk8.6.dylib")
for so in "$BASE_PY/lib/python3.13/lib-dynload"/*.so; do
  [ -e "$so" ] && SEEDS+=("$so")
done
# wreq 的 Rust 扩展
for so in "$BASE_PY/lib/python3.13/site-packages/wreq"/*.so \
          "$BASE_PY/lib/python3.13/site-packages/wreq"/*/*.so; do
  [ -e "$so" ] && SEEDS+=("$so")
done

collect_dylibs "$PY_ROOT/lib" "${SEEDS[@]}"
echo "   收集到 $(ls "$PY_ROOT/lib"/*.dylib 2>/dev/null | wc -l | tr -d ' ') 个动态库"

# 6. lib-dynload 里 tcl/tk 相关扩展如果缺库，顺手补
if [ -d "$PY_ROOT/lib/python3.13/lib-dynload" ]; then
  for ext in "$PY_ROOT/lib/python3.13/lib-dynload"/*.so; do
    [ -e "$ext" ] || continue
    otool -L "$ext" 2>/dev/null | grep -q "libtk8.6\|libtcl8.6" && \
      echo "   tk 扩展: $(basename "$ext")"
  done
fi

echo "==> 确认 wreq 和 tkinter 在包里"
"$PY_ROOT/bin/python3" -c "import tkinter, wreq" || {
  echo "包内 Python 缺 tkinter 或 wreq，打包中止"
  exit 1
}

echo "==> 写启动脚本"
cat > "$BUNDLE/Contents/MacOS/launch" <<'LAUNCH'
#!/bin/bash
# 记日志：Finder 启动没有终端，出事只能靠文件
LOG="$HOME/Library/Logs/douyin-insight.log"
mkdir -p "$HOME/Library/Logs" 2>/dev/null
echo "[$(date '+%F %T')] launch 开始" >> "$LOG"

DIR="$(cd "$(dirname "$0")/../Resources" && pwd)"
echo "[$(date '+%F %T')] DIR=$DIR" >> "$LOG"

export PYTHONHOME="$DIR/python"
export PYTHONPATH="$DIR/python/lib/python3.13:$DIR/python/lib/python3.13/lib-dynload:$DIR/src"
export TCL_LIBRARY="$DIR/python/lib/tcl8.6"
export TK_LIBRARY="$DIR/python/lib/tk8.6"
export DYLD_LIBRARY_PATH="$DIR/python/lib"
export DYLD_FALLBACK_LIBRARY_PATH="$DIR/python/lib"
cd "$HOME"
echo "[$(date '+%F %T')] 执行 python" >> "$LOG"
"$DIR/python/bin/python3" "$DIR/launcher.py" >> "$LOG" 2>&1
echo "[$(date '+%F %T')] python 退出码 $?" >> "$LOG"
LAUNCH
chmod +x "$BUNDLE/Contents/MacOS/launch"

echo "==> 写 Info.plist"
cat > "$BUNDLE/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>抖音聚合采集</string>
  <key>CFBundleDisplayName</key><string>抖音聚合采集</string>
  <key>CFBundleIdentifier</key><string>com.douyininsight.app</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>launch</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.productivity</string>
</dict>
</plist>
PLIST

echo "==> 生成图标"
/opt/anaconda3/bin/python3 app/make_icon.py "$BUNDLE/Contents/Resources/icon.icns" 2>/dev/null || \
  echo "   图标生成失败，用系统默认图标"

echo "==> 移除隔离属性"
xattr -cr "$BUNDLE" 2>/dev/null || true

echo ""
echo "完成：$BUNDLE"
du -sh "$BUNDLE"
