FROM golang:1.26.11-bookworm AS build
WORKDIR /src
COPY control-plane/go.mod control-plane/go.sum ./
RUN go mod download && go mod verify
COPY control-plane/ ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /stratos-router ./cmd/router

FROM python:3.13-slim
COPY --from=build /stratos-router /stratos-router
COPY tests/canary_router_fixture.py /canary_router_fixture.py
ENTRYPOINT ["python3", "/canary_router_fixture.py"]
