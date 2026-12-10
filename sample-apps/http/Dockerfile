FROM cgr.dev/chainguard/python@sha256:dbf4eef72b07e2112cc104eec4fed2ddf58d2a7e2e488283371f96bab9b94ae8
WORKDIR /app
COPY app.py .
USER 65532:65532
ENTRYPOINT ["python", "-I", "app.py", "--listen", "0.0.0.0"]
