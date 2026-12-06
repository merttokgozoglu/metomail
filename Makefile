.PHONY: dev seed test lint web image

dev:            ## start metomail and a test IMAP server
	docker compose -f docker-compose.dev.yml up -d --build

seed:           ## fill the test server with a demo inbox
	scripts/demo-seed

lint:
	ruff check metomail tests
	ruff format --check metomail tests
	mypy metomail
	cd frontend && npm run lint

test:           ## unit + end-to-end tests (needs `make dev`)
	METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest
	cd frontend && npm test

web:
	cd frontend && npm ci && npm run build

image:
	docker build -t metomail:local .
