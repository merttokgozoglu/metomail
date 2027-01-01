# Image for running the full test suite (unit + end-to-end) in a container.
FROM python:3.15-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends notmuch isync libsasl2-modules-kdexoauth2 ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
 && pip install --no-cache-dir pytest pytest-cov httpx ruff mypy
# As in the Dockerfile of metomail: away from Ubuntu's AppArmor profile.
RUN mv /usr/bin/mbsync /usr/local/bin/mbsync
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider"]
