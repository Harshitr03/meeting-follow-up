FROM python:3.13-alpine
WORKDIR /app
COPY audio.py errors.py jobs.py server.py ./
ENV BOT_HOST=0.0.0.0
USER 65534:65534
EXPOSE 8080
CMD ["python", "-u", "server.py"]
