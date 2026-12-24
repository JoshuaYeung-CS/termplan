FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PORT=7860

# Hugging Face Spaces runs containers as uid 1000; Render and others are fine with it too.
RUN useradd -m -u 1000 app
WORKDIR /home/app/termplan

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=app:app termplan ./termplan
COPY --chown=app:app examples ./examples
USER app

EXPOSE 7860
# X-Forwarded-For is believed only from the platform's own network, and only the address its proxy
# added last: everything before that is whatever the visitor sent.
ENV FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,fd00::/8
CMD ["sh", "-c", "uvicorn termplan.app:app --host 0.0.0.0 --port ${PORT:-7860} --proxy-headers"]
