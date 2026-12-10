.PHONY: up test acceptance offline verify benchmark benchmark-autoscale benchmark-platform benchmark-all
up:
	docker compose up -d --build api

test:
	@if command -v go >/dev/null 2>&1; then \
		cd control-plane && go test -race -mod=readonly ./...; \
	else \
		docker build --target verify ./control-plane; \
	fi

offline:
	python3 -m unittest discover -s tests -v

acceptance:
	python3 tests/acceptance.py

verify:
	python3 scripts/verify.py

benchmark:
	image=$$(docker build -q --target build ./control-plane) && \
		docker run --rm --network none "$$image" go test -mod=readonly -run '^$$' \
		-bench '^BenchmarkWeightedBackendSelection$$' -count 3 ./internal/routing

benchmark-autoscale:
	python3 scripts/benchmark_autoscale.py

benchmark-platform:
	python3 scripts/benchmark_platform.py

benchmark-all: benchmark benchmark-autoscale benchmark-platform
