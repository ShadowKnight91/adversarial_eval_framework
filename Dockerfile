# Nova's web service (nova/api.py).
#
#   docker build .                  the service
#   docker build --target test .    the same packages plus the tests; fails if a test fails

FROM python:3.13.18-slim-trixie AS packages
WORKDIR /app
COPY requirements-docker.txt .
RUN pip install --no-cache-dir --no-deps --disable-pip-version-check --root-user-action=ignore \
    -r requirements-docker.txt

FROM packages AS test
COPY . .
RUN python -m unittest discover -s tests_agent

FROM packages AS service
# Only what the service needs: no red-team code, no attack data, no test questions.
COPY nova/ nova/
COPY redteam/__init__.py redteam/scenario.py redteam/
COPY data/knowledge_base/ data/knowledge_base/
COPY data/agent/orders.json data/agent/
RUN python -m compileall -q nova redteam \
    && useradd --uid 10001 --no-create-home nova \
    && install --directory --owner nova /state
USER nova
ENV NOVA_DB=/state/nova.db HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=6s --start-period=30s --start-interval=1s CMD ["python", "-c", \
    "import os, urllib.request as r; r.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/health', timeout=5)"]
CMD ["python", "-m", "nova.api"]
