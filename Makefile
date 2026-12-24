# Everything runs in the image; the only thing this machine needs is Docker.
COMPOSE = docker compose
LAB     = $(COMPOSE) --profile tools run --rm lab

.PHONY: up down logs demo race race-sql chaos test coverage ood design checks validate

up:        ## the whole stack: engine, workers, exporter, PostgreSQL, mock system of record
	$(COMPOSE) up --build --detach --wait

down:      ## stop and delete the data
	$(COMPOSE) down --volumes

logs:
	$(COMPOSE) logs --follow engine workers

demo:      ## a scripted call over HTTP: verify, code, pitch, counters, read-back, booking
	$(COMPOSE) exec engine python scripts/demo.py --engine http://localhost:8080 --record http://record:8081

race:      ## eight verified callers say yes to one load in the same instant
	$(COMPOSE) exec engine python scripts/demo.py --engine http://localhost:8080 --record http://record:8081 --race 8

chaos:     ## the failure fixtures, against the stack's PostgreSQL
	$(LAB) python -m chaos.run

test:      ## unit tests, rules validation and the fixtures as tests
	$(LAB) python -m pytest -q

coverage:  ## the same tests with line and branch coverage of harness/ and mock/
	$(LAB) env COVERAGE_FILE=/tmp/.coverage python -m pytest -q --cov --cov-report=term-missing

ood:       ## out of distribution: what callers say that no reader was written for, and a random walk over the tool surface
	$(LAB) python -m evals.ood

design:    ## the design rules an import can break: one-way layers, pure readers, one module for the driver, one for HTTP
	$(LAB) lint-imports --no-cache

checks:    ## the schema's own accept/reject cases, in a transaction that is rolled back
	$(COMPOSE) exec -T db psql -q -v ON_ERROR_STOP=1 -U postgres -d harness < db/checks.sql

race-sql:  ## the race in SQL alone: eight sessions insert the same hold at the same instant, in a scratch database that is dropped
	$(COMPOSE) exec -T db sh -c 'cat > /tmp/schema.sql' < db/schema.sql
	$(COMPOSE) exec -T -e PGUSER=postgres -e RACE_SCHEMA=/tmp/schema.sql db sh -s 8 < db/race.sh

validate:  ## check the three rules files
	$(LAB) python -m harness.validate examples/sales/agent.yaml examples/clinic/agent.yaml examples/hotel/agent.yaml
