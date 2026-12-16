FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

WORKDIR /app

# 安装依赖
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制项目文件
COPY . .

# 创建输出和日志目录
RUN mkdir -p output logs

# 默认以非 root 运行；宿主机的 output/logs 挂载目录需对应用户可写。
ARG MCTTK_UID=1000
ARG MCTTK_GID=1000
RUN groupadd --gid "${MCTTK_GID}" mcttk \
    && useradd --uid "${MCTTK_UID}" --gid mcttk --create-home --shell /usr/sbin/nologin mcttk \
    && chown -R mcttk:mcttk /app
USER mcttk

# 注意：自动词表（glossary/glossary.auto.json / glossary/glossary.auto.index.json）不在这里生成。
# 它由宿主机手动执行 python -m mcttk.tools.sync_glossary 生成后以只读方式挂载进容器，
# 避免构建或运行时联网下载术语表，网络不通时不会卡住启动。

CMD ["python", "-m", "mcttk.scheduler"]
