FROM python:3.13-alpine
WORKDIR /app
COPY --chmod=644 server.py hardware.py index.html ./
USER 65534:65534
EXPOSE 8081
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s CMD ["python", "-I", "-c", "import http.client as h, sys; c = h.HTTPConnection('127.0.0.1', 8081, timeout=3); c.request('GET', '/healthz'); sys.exit(c.getresponse().status != 200)"]
ENTRYPOINT ["python", "-E", "-s", "-B", "/app/server.py"]
