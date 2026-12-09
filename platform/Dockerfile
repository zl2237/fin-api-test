# 构建上下文 = 仓库根（render.yaml 中 dockerContext 指定）
# ---------- 前端构建 ----------
FROM node:22-alpine AS frontend
WORKDIR /build
COPY platform/frontend/package.json platform/frontend/package-lock.json ./
RUN npm ci
COPY platform/frontend/ ./
RUN npm run build

# ---------- 运行镜像 ----------
# 目录结构与仓库保持一致（/workspace = 仓库根）：main.py 以 parents[2] 定位 platform/，
# 前端构建产物放在 platform/frontend/dist
FROM python:3.12-slim
# libgomp1：onnxruntime（ddddocr 依赖）运行时需要；ca-certificates：TiDB TLS 连接
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1
WORKDIR /workspace
# 依赖按锁文件安装（带哈希校验）：与内网部署、CI 装的是同一份。
# 锁文件改动才重建这一层；重新生成的方法见 scripts/check_lock.py
COPY platform/backend/requirements.lock ./platform/backend/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r platform/backend/requirements.lock
COPY platform/backend/ ./platform/backend/
COPY --from=frontend /build/dist ./platform/frontend/dist
EXPOSE 8000
# 单 worker：定时调度器为 in-process，多 worker 会重复调度；PORT 由 Render 注入
CMD ["sh", "-c", "cd platform/backend && python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
