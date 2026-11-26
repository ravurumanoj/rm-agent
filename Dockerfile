# syntax=docker/dockerfile:1

FROM p-5946-docker-local.artifactory-dogen.group.echonet/docker-base-ubi9-python-314/docker-base-ubi9-python-314:latest

ARG ARTI_USER
ARG ARTI_PASS
ARG REPO_URL

ARG UV_INDEX_ARTIFACTORY_PASSWORD=${ARTI_PASS}
ARG UV_INDEX_ARTIFACTORY_USERNAME=${ARTI_USER}

LABEL bnpp.container.governance.image.maintainer="maintainer_contact@bnpparibas.com" \
      bnpp.container.governance.image.security-champion="security_champion_contact@bnpparibas.com" \
      org.opencontainers.image.description="Docker image for rm-agent-ochestrator-langgraph" \
      bnpp.container.governance.image.auid="AP90219" \
      bnpp.container.governance.image.auid.instances="AP90219" \
      bnpp.container.governance.image.category="MIDDLEWARE" \
      org.opencontainer.image.base.name="p-5946-docker-local.artifactory-dogen.group.echonet/docker-base-ubi9-minimal/docker-base-ubi9-minimal:1.0.3" \
      org.opencontainers.image.created="2025-12-17 15:24:20Z" \
      org.opencontainers.image.vendor="BNPP"

# Install the project into `/applis/src`
WORKDIR ${HOME}

# Copy the source code to the container
COPY app ${HOME}/app
COPY main.py ${HOME}/
COPY pyproject.toml \
     uv.lock \
     README.md \
     ${HOME}/

RUN uv sync --locked --no-cache --no-install-project

# Place executables in the environment at the front of the path
USER root

ENV PATH="${HOME}/.venv/bin:$PATH"

RUN chown -R appuser:appgroup ${APP_ROOT}
# RUN chown -R appuser:appgroup ${HOME}

USER appuser:appgroup

# Expose the application's port
EXPOSE 8000

# Run the application
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--env-file", "/usr/local/config/.env"]