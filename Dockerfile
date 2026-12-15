FROM python:3.12-slim AS picon-assets
COPY picon_220x132 /assets
COPY core/picon_bundle.py /tmp/picon_bundle.py
RUN python /tmp/picon_bundle.py /assets

FROM python:3.12-slim
ARG EPG_VERSION=development
ARG VCS_REF=unknown
LABEL org.opencontainers.image.title="Modular EPG" \
      org.opencontainers.image.source="https://github.com/ivzaislu/epg_parser" \
      org.opencontainers.image.version="$EPG_VERSION" \
      org.opencontainers.image.revision="$VCS_REF"
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY api api
COPY core core
COPY sources sources
COPY webui webui
COPY --from=picon-assets /assets picon_220x132
COPY main.py config.json VERSION ./
RUN python -m compileall -q api core sources webui main.py
RUN useradd -u 10001 -m epg && mkdir /data && chown epg:epg /data
# COPY preserves host file permissions; keep app code root-owned and readable by epg.
RUN chgrp -R epg /app && chmod -R g+rX /app
USER epg
# Fail the build if the runtime user cannot read the application tree.
RUN python -c 'from pathlib import Path; import os; bad = [str(p) for p in Path("/app").rglob("*") if not os.access(p, os.R_OK | (os.X_OK if p.is_dir() else 0))]; assert not bad, bad'
ENV EPG_DATA=/data
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
