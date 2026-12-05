FROM python:3.11-slim

# 演练台只需要 Flask + gunicorn；不依赖任何系统级 NUMA 工具（节点是模拟的）。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# 状态在进程内存中：必须单 worker；多线程处理并发（扣回执不阻塞其他申请）。
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8000", "--timeout", "60", "app.server:app"]
