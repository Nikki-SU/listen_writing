#!/usr/bin/env bash
# listen_writing 启动主体（Linux / macOS）。
# 由 start.sh 换入并执行；网页更新时写成 run.sh.new，下次启动自动替换，
# 所以这个文件可以随版本自动更新，不会出现“覆盖正在运行的脚本”的问题。
#
# 不要求电脑里已安装 Python：首次运行会把一份便携 Python 下载到 .runtime/，
# 依赖也装进这份运行时里，随后启动本地后端。
#
# 网络：国内镜像优先，不通再依次尝试第三方代理与 GitHub 官方源；每个下载都用官方 SHA256 校验，
# 校验不过就丢弃换下一个源（避免拿到损坏或被篡改的文件）。

set -u
cd "$(dirname "$0")"
export PIP_CACHE_DIR="$PWD/.runtime/pip-cache"

PYTAG=20261026
PYVER=3.12.16
GHBASE="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTAG}"

case "$(uname -s)" in
  Darwin)
    case "$(uname -m)" in
      arm64|aarch64)
        TRIPLE=aarch64-apple-darwin
        SHA=fbf4afef53c2a6b72bb741bc06d5671a9dfaf87bd84e5aa73ac9b3d0d589f14e
        ;;
      *)
        TRIPLE=x86_64-apple-darwin
        SHA=a962e47df522889eaa7ff0d6a56203f1079f68aabb65ffdbe8455f362bc769f3
        ;;
    esac
    ;;
  Linux)
    case "$(uname -m)" in
      x86_64|amd64)
        TRIPLE=x86_64-unknown-linux-gnu
        SHA=6a79e922e50006b601f29e688407659da1c2b86ebcd4e9c7254cf234be8b89de
        ;;
      aarch64|arm64)
        TRIPLE=aarch64-unknown-linux-gnu
        SHA=a945427411dc6851a1393533b74a4a1ac434321ae397f2ec69897a9b4fde032b
        ;;
      *)
        echo "[错误] 暂不支持此 CPU 架构：$(uname -m)"
        read -r -p "按回车关闭..." _
        exit 1
        ;;
    esac
    ;;
  *)
    echo "[错误] 暂不支持当前系统：$(uname -s)"
    read -r -p "按回车关闭..." _
    exit 1
    ;;
esac

PKG="cpython-${PYVER}+${PYTAG}-${TRIPLE}-install_only.tar.gz"
PY=.runtime/bin/python3

# Exact Content-Length of each runtime package (from the NJU mirror HEAD response).
case "$TRIPLE" in
  aarch64-apple-darwin)    RUNTIME_SIZE=25172086 ;;
  x86_64-apple-darwin)     RUNTIME_SIZE=24873291 ;;
  x86_64-unknown-linux-gnu) RUNTIME_SIZE=67921566 ;;
  aarch64-unknown-linux-gnu) RUNTIME_SIZE=53051192 ;;
esac

hash_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# 依次尝试：国内镜像（不需要用户开代理）→ 第三方代理 → GitHub 官方兜底。
# 下载后都校验 SHA256，不符即丢弃。
fetch_runtime() {
  for url in \
    "https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone/${PYTAG}/${PKG}" \
    "https://mirrors.huaweicloud.com/github-release/astral-sh/python-build-standalone/${PYTAG}/${PKG}" \
    "https://ghproxy.net/${GHBASE}/${PKG}" \
    "${GHBASE}/${PKG}"
  do
    echo "      下载地址：${url}"
    # 断点续传：保留上次中断留下的部分文件，不从零开始重下。
    if command -v curl >/dev/null 2>&1; then
      curl -L --fail -C - --connect-timeout 10 --speed-limit 1024 --speed-time 20 \
        --retry 2 --retry-delay 2 -o python-runtime.tar.gz "$url"
    elif command -v wget >/dev/null 2>&1; then
      # wget 的 -c（续传）与 -O 一起使用时，需把 -c 放在 -O 前面且目标为本地文件。
      wget -c -T 20 -t 2 -O python-runtime.tar.gz "$url"
    else
      echo "[错误] 这台电脑没有 curl 或 wget，无法下载运行组件。"
      return 1
    fi || { echo "      该地址不可用，换下一个……"; continue; }

    # 先查精确大小，再算哈希：截断文件不必浪费时间做哈希，且完整但错误的文件要丢弃。
    actual_size=$(wc -c < python-runtime.tar.gz | tr -d ' ')
    if [ "$actual_size" != "$RUNTIME_SIZE" ]; then
      # 比目标小 = 可续传的部分文件，保留给下次；比目标大 = 拿到错误页面，丢弃。
      if [ "$actual_size" -gt "$RUNTIME_SIZE" ] 2>/dev/null; then
        echo "      文件大小异常（${actual_size} > ${RUNTIME_SIZE}），丢弃并换下一个……"
        rm -f python-runtime.tar.gz
      else
        echo "      文件不完整（${actual_size}/${RUNTIME_SIZE} 字节），保留以便下次续传，换下一个……"
      fi
      continue
    fi
    if [ "$(hash_of python-runtime.tar.gz)" = "$SHA" ]; then
      return 0
    fi
    echo "      校验不通过（文件损坏或被篡改），丢弃并换下一个……"
    rm -f python-runtime.tar.gz
  done
  return 1
}

if [ ! -x "$PY" ]; then
  echo "[1/4] 首次准备自带的 Python 运行时（约 25–70MB，你不需要自己安装 Python）……"
  mkdir -p .runtime
  fetch_runtime || {
    echo "[错误] 所有下载源都不通或校验失败。可能是网络屏蔽了 github.com。"
    echo "        可以换一个网络（例如手机热点）后重新运行；"
    echo "        或让能上网的电脑下载这个文件，放到本文件夹里再运行："
    echo "        ${PKG}"
    read -r -p "按回车关闭..." _
    exit 1
  }

  echo "[2/4] 解压运行时……"
  tar -xzf python-runtime.tar.gz -C .runtime --strip-components=1 || {
    echo "[错误] 解压失败，请删除 .runtime 文件夹后重新运行。"
    read -r -p "按回车关闭..." _
    exit 1
  }
  rm -f python-runtime.tar.gz
fi

if [ ! -x "$PY" ]; then
  echo "[错误] Python 运行时未就绪，请删除 .runtime 文件夹后重新运行。"
  read -r -p "按回车关闭..." _
  exit 1
fi

while :; do
echo "[3/4] 首次安装组件（约 600MB，需要联网）……"
: > .runtime/install.log
pip_ok=0
for mirror in \
  https://mirrors.huaweicloud.com/repository/pypi/simple \
  https://mirrors.aliyun.com/pypi/simple \
  https://pypi.tuna.tsinghua.edu.cn/simple \
  https://pypi.mirrors.ustc.edu.cn/simple
do
  echo "      尝试国内镜像: $mirror"
  if "$PY" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 20 --retries 2 \
    -r requirements.txt -i "$mirror"; then
    pip_ok=1
    break
  fi
done
if [ "$pip_ok" -ne 1 ]; then
  echo "      国内镜像全部失败，改用官方源重试……"
  "$PY" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 20 --retries 2 -r requirements.txt || {
    echo "[错误] 组件安装失败，请检查网络后重新运行。"
    read -r -p "按回车关闭..." _
    exit 1
  }
fi

# AI 语义纠错运行时：PyPI 只有源码包，必须从项目自带的 CPU wheel 源装。
# 失败不阻塞启动（转写、校对、脱敏都不依赖它），界面会如实提示未安装。
if ! "$PY" -c "import llama_cpp" >/dev/null 2>&1; then
  echo "[3/4] 安装本地 AI 运行时（可选，约 30MB）……"
  # 国内 PyPI 镜像只有源码包，Windows wheel 只挂在 GitHub Release 上：
  # 先用 ghfast / ghproxy 加速器下载官方 wheel，官方 GitHub 兜底。
  AI_WHEEL="${TMPDIR:-/tmp}/llama_cpp_python-0.3.36-py3-none-win_amd64.whl"
  AI_SHA="ae5e88a2cf464e5a2dde7c8898c2d5c71cc24d03cac6396bf7509456bde0b9fb"
  AI_SIZE=7767370
  AI_BASE="https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.36/llama_cpp_python-0.3.36-py3-none-win_amd64.whl"
  ai_ok=0
  for src in \
    "https://ghfast.top/$AI_BASE" \
    "https://ghproxy.net/$AI_BASE" \
    "$AI_BASE"
  do
    echo "      尝试下载源: ${src:0:60}"
    if command -v curl >/dev/null 2>&1; then
      curl -L --fail -C - --connect-timeout 10 --speed-limit 1024 --speed-time 20 \
        -o "$AI_WHEEL" "$src" >>".runtime/install.log" 2>&1 || continue
    elif command -v wget >/dev/null 2>&1; then
      wget -c -T 20 -t 2 -O "$AI_WHEEL" "$src" >>".runtime/install.log" 2>&1 || continue
    else
      break
    fi
    # A slow proxy may return an HTML error page that curl -f still accepts.
    # A short file is a resumable partial (keep it); an oversized one is junk (drop it).
    wheel_size=$(wc -c < "$AI_WHEEL" | tr -d ' ')
    if [ "$wheel_size" != "$AI_SIZE" ]; then
      [ "$wheel_size" -gt "$AI_SIZE" ] 2>/dev/null && rm -f "$AI_WHEEL"
      continue
    fi
    if command -v sha256sum >/dev/null 2>&1; then
      [ "$(sha256sum "$AI_WHEEL" | cut -d' ' -f1)" = "$AI_SHA" ] || continue
    elif command -v shasum >/dev/null 2>&1; then
      [ "$(shasum -a 256 "$AI_WHEEL" | cut -d' ' -f1)" = "$AI_SHA" ] || continue
    fi
    # Install from the local wheel; its dependencies come from a domestic mirror.
    if "$PY" -m pip install --disable-pip-version-check --no-warn-script-location \
      --timeout 30 --retries 2 "$AI_WHEEL" \
      -i https://mirrors.huaweicloud.com/repository/pypi/simple >>.runtime/install.log 2>&1; then
      ai_ok=1
      break
    fi
  done
  if [ "$ai_ok" -ne 1 ]; then
    echo "      AI 纠错运行时安装失败（不影响录音转写），原因见 .runtime/install.log；"
    echo "      下次运行启动器会自动重试。"
  fi
fi

# Qwen3-ASR 需要 torch。PyPI 默认包在 Linux 上会拖入 CUDA/NVIDIA 依赖（数 GB），
# 所以明确从 CPU wheel 源安装。失败不阻塞（Whisper / SenseVoice 照常可用），
# 设置页会把该档如实标为「本机运行时未安装」。
if ! "$PY" -c "import torch" >/dev/null 2>&1; then
  echo "[3/4] 安装 Qwen3-ASR 运行时（可选，约 200MB）……"
  torch_ok=0
  for mirror in \
    https://mirrors.huaweicloud.com/repository/pypi/simple \
    https://mirrors.aliyun.com/pypi/simple \
    https://pypi.tuna.tsinghua.edu.cn/simple \
    https://pypi.mirrors.ustc.edu.cn/simple
  do
    echo "      尝试国内镜像: $mirror"
    if "$PY" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 30 --retries 2 \
      torch==2.15.0 -i "$mirror" >>.runtime/install.log 2>&1; then
      torch_ok=1
      break
    fi
  done
  if [ "$torch_ok" -ne 1 ]; then
    "$PY" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 30 --retries 2 \
      torch==2.15.0 >>.runtime/install.log 2>&1
  fi
  if ! "$PY" -c "import torch" >/dev/null 2>&1; then
    echo "      Qwen3-ASR 运行时安装失败（不影响 Whisper / SenseVoice），原因见 .runtime/install.log；"
    echo "      下次运行启动器会自动重试。"
  fi
fi

echo "[4/4] 模型和组件会在网页里后台下载并显示进度，不用盯着本窗口。"
if [ "${LW_PRELOAD_SYNC:-0}" = "1" ]; then
  "$PY" backend/preload.py
fi

echo
echo "============================================================"
echo " 访谈录音台 本地后端正在启动：http://127.0.0.1:7850"
echo " 请保持本窗口开启；关掉窗口就等于停止后端。"
echo "============================================================"
echo
"$PY" backend/main.py
code=$?
# 退出码 86 = 页面把新文件写回了文件夹，要求重启。回到开头重装依赖，
# 这样 requirements.txt 有变化时也能生效；其它退出码则正常结束。
[ "$code" -eq 86 ] || break
echo
echo "[更新] 本地文件已更新，正在重新安装组件并重启后端……"
# 重新走 start.sh：它会先把 run.sh.new 换入，再 exec 新的 run.sh。
exec bash "$(dirname "$0")/start.sh"
done
