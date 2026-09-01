SHELL := /bin/bash

.PHONY: up down build rebuild logs shell config

up:
	docker compose up -d

down:
	docker compose down

build:
	docker compose build --no-cache

rebuild:
	docker compose down
	docker compose build --no-cache
	docker compose up -d

logs:
	docker compose logs -f

shell:
	docker compose exec ai-devbox bash

config:
	docker compose config --quiet
