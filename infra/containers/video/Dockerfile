# R3 边缘视频处理（video_process）功能容器镜像（Python + 静态 FFmpeg/FFprobe，无特权运行）
FROM local/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    R3_STATE_DIR=/var/lib/r3-video \
    R3_INSTANCE_ID=r3-video-pod-01 \
    R3_BIND_HOST=0.0.0.0 \
    R3_CONTROL_PORT=8781 \
    R3_DATA_PORT=18782 \
    R3_FFMPEG_BIN=/usr/local/bin/ffmpeg \
    R3_FFPROBE_BIN=/usr/local/bin/ffprobe

WORKDIR /app

# 内置经校验的静态 Linux ffmpeg/ffprobe 二进制，确保完全离线可复现
COPY bin/ffmpeg /usr/local/bin/ffmpeg
COPY bin/ffprobe /usr/local/bin/ffprobe
RUN chmod 0755 /usr/local/bin/ffmpeg /usr/local/bin/ffprobe

COPY src/ /app/
COPY config.json /app/config.json
COPY entrypoint.py /app/entrypoint.py

RUN mkdir -p /var/lib/r3-video \
    && useradd -r -u 10003 -d /var/lib/r3-video r3worker \
    && chown -R r3worker:r3worker /var/lib/r3-video

USER 10003
EXPOSE 8781 18782

ENTRYPOINT ["python3", "/app/entrypoint.py"]
