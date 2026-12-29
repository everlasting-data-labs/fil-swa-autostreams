FROM python:3.12-alpine

WORKDIR /app
COPY --chown=65534:65534 . /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 65534:65534
CMD ["python3", "-m", "swa_sim.run_benchmarks"]
