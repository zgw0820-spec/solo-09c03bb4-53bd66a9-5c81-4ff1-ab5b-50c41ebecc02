FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码、测试、演示脚本与随仓样例视频
COPY app ./app
COPY scripts ./scripts
COPY tests ./tests
COPY samples ./samples

RUN mkdir -p /data /app/demo

EXPOSE 8000

# 默认启动 API；seed 服务在 Compose 中覆盖为 python -m app.seed_demo
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
