# lxrec 一体化网页音乐服务（server 模式）镜像
# 说明：无头音源解析主机（Node，单文件无第三方依赖）+ lxrec 后端（Python 3 标准库）
# 自定义音源脚本不随仓库分发：默认运行时从 FeiChangDao URL 下载并缓存到 /data/source_cache/；
# 也可挂载本地脚本到 /scripts/lx-source.js 并在配置中设置 source.script 覆盖
FROM node:24-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY src ./src
COPY config ./config
ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    LXREC_CONFIG=/app/config/docker.json

EXPOSE 23341
VOLUME ["/data"]

# 默认用 server 模式（不依赖洛雪桌面进程）；数据（事件库/令牌/用户）持久化在 /data
CMD ["python3", "-m", "lxrec.cli", "serve", "--mode", "server", "--host", "0.0.0.0", "--port", "23341"]
