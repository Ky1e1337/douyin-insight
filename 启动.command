#!/bin/bash
# 双击打开抖音聚合采集

cd "$(dirname "$0")" || exit 1

PY=""
for cand in \
  "/opt/anaconda3/bin/python3" \
  "/usr/bin/python3" \
  "$(command -v python3 2>/dev/null)"
do
  [ -z "$cand" ] && continue
  [ ! -x "$cand" ] && continue
  if "$cand" -c "import tkinter, wreq" >/dev/null 2>&1; then
    PY="$cand"
    break
  fi
done

if [ -z "$PY" ]; then
  osascript -e 'display alert "缺少依赖" message "没找到同时装了 tkinter 和 wreq 的 Python。

请先在终端运行：
  pip3 install wreq

如果用 Homebrew 的 Python，还需要：
  brew install python-tk"'
  exit 1
fi

# 直接 exec，GUI 在前台跑。窗口关掉后终端会自己结束。
exec "$PY" src/gui.py
