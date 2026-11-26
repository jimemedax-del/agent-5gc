# R3 业务引导（steer）功能容器镜像（纯 Python 标准库，控制面+数据面双端口，无特权运行）
FROM local/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    R3_STATE_DIR=/var/lib/r3-steer \
    R3_INSTANCE_ID=r3-steer-pod-01 \
    R3_BIND_HOST=0.0.0.0 \
    R3_CONTROL_PORT=8777 \
    R3_DATA_PORT=18774

WORKDIR /app

COPY src/ /app/
COPY config.json /app/config.json
COPY entrypoint.py /app/entrypoint.py

RUN mkdir -p /var/lib/r3-steer \
    && useradd -r -u 10002 -d /var/lib/r3-steer r3worker \
    && chown -R r3worker:r3worker /var/lib/r3-steer

USER 10002
EXPOSE 8777 18774

ENTRYPOINT ["python3", "/app/entrypoint.py"]
