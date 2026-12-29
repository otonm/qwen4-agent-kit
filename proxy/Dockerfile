FROM python:3.13-alpine
WORKDIR /app
COPY --chmod=644 proxy.py ./
USER 65534:65534
EXPOSE 8080 8082
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s CMD ["python", "-I", "-c", "import http.client as h, sys; c = h.HTTPConnection('127.0.0.1', 8082, timeout=3); c.request('GET', '/healthz'); sys.exit(c.getresponse().status != 200)"]
ENTRYPOINT ["python", "-I", "-B", "/app/proxy.py"]
