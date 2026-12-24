# 基于官方镜像二次封装，不修改 DeepTutor 仓库任何源码
# 默认锁定 1.7.7 的镜像 digest；升级时同步更新此默认值与 docker-compose.yml / .env.example
ARG DEEPTUTOR_IMAGE_TAG=1.7.7@sha256:288c5a731cfbeed951a5676101372ef076db789cd1858e1ced6e9b84086af594
FROM ghcr.io/hkuds/deeptutor:${DEEPTUTOR_IMAGE_TAG}

RUN mkdir -p /opt/deeptutor-quota
COPY sitecustomize.py /opt/deeptutor-quota/sitecustomize.py

# 基础镜像的 supervisord 为 backend 显式设置 PYTHONPATH=/app，会覆盖容器 ENV；
# 通过 site-packages 的 .pth 在解释器启动早期把 overlay 目录插到 sys.path 最前，
# 保证 sitecustomize 仍被自动导入（模块内用 DEEPTUTOR_QUOTA_ENABLED 控制是否启用）。
RUN python -c "import site; p = site.getsitepackages()[0]; open(p + '/deeptutor_quota.pth', 'w').write('import sys; sys.path.insert(0, \"/opt/deeptutor-quota\")\n'); print('installed pth in', p)"

ENV PYTHONPATH="/opt/deeptutor-quota:${PYTHONPATH}"
ENV DEEPTUTOR_QUOTA_ENABLED="1"
