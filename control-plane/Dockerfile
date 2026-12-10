FROM golang:1.26.11-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY . .
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /out/stratos ./cmd/server

FROM build AS routing-build
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /out/stratos-router ./cmd/router

FROM scratch AS routing-binary
COPY --from=routing-build /out/stratos-router /stratos-router

FROM build AS verify
RUN go vet -mod=readonly ./... && go test -mod=readonly -race -cover ./...

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/stratos /stratos
USER 65532:65532
ENTRYPOINT ["/stratos"]
CMD ["serve"]
