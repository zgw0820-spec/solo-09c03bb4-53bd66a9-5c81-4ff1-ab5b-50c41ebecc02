#!/usr/bin/env bash
# 用 ffmpeg 生成三个短小、可播放、字节互不相同的演示 MP4（H.264 + AAC）。
# 产物落在 samples/，会被打进 Docker 镜像并由 seed 服务上传。
# 用法：./scripts/make-samples.sh [ffmpeg路径]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

FFMPEG="${1:-ffmpeg}"
if ! command -v "$FFMPEG" >/dev/null 2>&1 && [ ! -x "$FFMPEG" ]; then
  echo "找不到 ffmpeg（可传入 ffmpeg 可执行文件路径）" >&2
  exit 1
fi

mkdir -p samples

# 1) 原始历史版：3s testsrc 480x270，440Hz 音轨
"$FFMPEG" -y -loglevel error \
  -f lavfi -i "testsrc=duration=3:size=480x270:rate=24" \
  -f lavfi -i "sine=frequency=440:duration=3" \
  -c:v libx264 -preset veryfast -crf 28 -pix_fmt yuv420p \
  -c:a aac -b:a 64k -shortest \
  samples/robotics-lecture-original.mp4

# 2) 下架时在线的精剪版：2.5s testsrc2 + 色相偏移，330Hz
"$FFMPEG" -y -loglevel error \
  -f lavfi -i "testsrc2=duration=2.5:size=480x270:rate=24, hue=h=120" \
  -f lavfi -i "sine=frequency=330:duration=2.5" \
  -c:v libx264 -preset veryfast -crf 28 -pix_fmt yuv420p \
  -c:a aac -b:a 64k -shortest \
  samples/robotics-lecture-cut.mp4

# 3) 抢先发布的同名新录像：4s 640x360 testsrc2，660Hz
"$FFMPEG" -y -loglevel error \
  -f lavfi -i "testsrc2=duration=4:size=640x360:rate=24" \
  -f lavfi -i "sine=frequency=660:duration=4" \
  -c:v libx264 -preset veryfast -crf 26 -pix_fmt yuv420p \
  -c:a aac -b:a 96k -shortest \
  samples/robotics-lecture-new.mp4

ls -lh samples/*.mp4
echo "样例已生成。"
