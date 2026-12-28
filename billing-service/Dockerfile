FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY requirements.txt requirements.lock ./
# 使用精确锁定的依赖版本构建，保证可复现（含 psycopg2-binary 以支持 PostgreSQL）
# 国内构建可传 --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple（可选，默认官方源）
ARG PIP_INDEX_URL=
RUN pip install --no-cache-dir --timeout 120 --retries 10 ${PIP_INDEX_URL:+-i "$PIP_INDEX_URL"} -r requirements.lock

COPY app ./app
RUN mkdir -p /data

EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"
# SQLite 单 worker 写死（WAL+busy_timeout 见 app/database.py）：多 worker/
# 多副本写同一 SQLite 会放大锁竞争与 nonce/限速单进程口径失效；
# 扩容先切 PostgreSQL 并过死锁门槛，不得只改 workers 数
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
