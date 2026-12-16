# 基于官方镜像二次封装，不修改 DeepTutor 仓库任何源码
ARG DEEPTUTOR_IMAGE_TAG=latest
FROM ghcr.io/hkuds/deeptutor:${DEEPTUTOR_IMAGE_TAG}

RUN mkdir -p /opt/deeptutor-quota
COPY sitecustomize.py /opt/deeptutor-quota/sitecustomize.py

ENV PYTHONPATH="/opt/deeptutor-quota:${PYTHONPATH}"
ENV DEEPTUTOR_QUOTA_ENABLED="1"
