# R3 流量识别功能容器镜像（纯 Python 标准库，无特权运行）
FROM local/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    R3_STATE_DIR=/var/lib/r3-identify \
    R3_INSTANCE_ID=r3-identify-pod-01 \
    R3_BIND_HOST=0.0.0.0 \
    R3_CONTROL_PORT=8775

WORKDIR /app

# 仅复制经校验的最小源码集合与容器配置/入口，保证构建可复现
COPY src/ /app/
COPY config.json /app/config.json
COPY entrypoint.py /app/entrypoint.py

RUN mkdir -p /var/lib/r3-identify /data/pcap \
    && useradd -r -u 10001 -d /var/lib/r3-identify r3worker \
    && chown -R r3worker:r3worker /var/lib/r3-identify /data/pcap

USER 10001
EXPOSE 8775

ENTRYPOINT ["python3", "/app/entrypoint.py"]
