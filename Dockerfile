FROM python:3.12-slim
ARG BUILD_SHA=unknown
ENV BUILD_SHA=${BUILD_SHA}
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt && groupadd -r app && useradd -r -g app -d /app app && mkdir /data && chown app:app /data
COPY agentiqt /app/agentiqt
COPY web /app/web
USER app
EXPOSE 8000
CMD ["uvicorn","agentiqt.app:app","--host","0.0.0.0","--port","8000","--workers","1"]
