FROM python:3.12-slim
WORKDIR /opt/euno-impact
COPY pyproject.toml README.md ./
COPY euno_impact ./euno_impact
RUN pip install --no-cache-dir . && useradd --create-home euno
USER euno
ENTRYPOINT []
CMD ["euno-impact", "--help"]
