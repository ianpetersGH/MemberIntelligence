# Member Intelligence

Research and scoring for membership organizations. You give it a person or a list. It checks
public records, runs web research through a language model, keeps the source for every claim,
scores the household, and writes a short report.

The property and company sources it knows are New York State ones. The county and towns in this
repository ("Larkspur County", "Alderbrook" and the rest) are invented, and so are the example
people and records. **County property lookups find nothing until you put in your own county**; see
"Set your own county" below.

**Read [RESPONSIBLE-USE.md](RESPONSIBLE-USE.md) before researching a real person.**

## What you need

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Postgres 16
- An [OpenRouter](https://openrouter.ai) key. Set a spending limit on the key itself.
- Optional: a [Parallel](https://parallel.ai) key for the extra web research provider

## Set up

```bash
uv sync
cp .env.example .env
```

Create an empty Postgres database, for example with Docker:

```bash
docker run -d --name mip-pg -p 127.0.0.1:5432:5432 -e POSTGRES_USER=mip -e POSTGRES_PASSWORD=change-me -e POSTGRES_DB=mip postgres:16
```

Make an encryption key and paste it into `.env` as `MIP_VAULT_KEY`. Keep a copy somewhere safe.

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Fill in `OPENROUTER_API_KEY` and `MIP_PG_DSN`, then load the file and create the tables:

```bash
set -a; . ./.env; set +a
MIP_PG_MIGRATE_DSN="$MIP_PG_DSN" uv run python -c "import mip_store; mip_store.open_store()"
```

## Use it

```bash
uv run mip seed examples/person.yaml   # add a person, no model calls
uv run mip run --all-queued            # research and score everyone queued (costs money)
uv run mip status
uv run mip digest                      # summary across households
```

`mip run` prints what each step cost. Reports are written under `out/`. `mip --help` lists the
rest.

To import a list, use the columns in
`packages/ingest/tests/fixtures/roster/example-roster.csv` and start with
`uv run mip roster inspect <file>`. Importing takes a review step on purpose, so two people
with the same name are not merged by accident.

The local web screen needs two terminals, with `.env` loaded in both and
`MIP_WORKBENCH_TOKEN` set:

```bash
uv run mip-workbench --factory mip_orchestrator.evaluation_runtime:build_workbench_application --host 127.0.0.1 --port 8765
```

```bash
uv run mip evaluation-worker --loop --poll-seconds 1
```

## Settings to change in `config.yaml`

- `territorial.catchment`: the towns you care about. The codes are New York SWIS codes.
- `budgets`, `bench`, and `llm_profiles`: spending limits and models. The limits start low.
  They stop new work once reached, but one model call already running can go past its estimate.
- `delivery`: email addresses. They are placeholders.
- `runtime.connectors`: which public sources run. The parcel, deed, and company sources are
  New York only. SEC and IRS are national. FEC donor lookups are off by default: see
  RESPONSIBLE-USE.md before turning them on.

The scoring weights are guesses that were never checked against real outcomes.

## Set your own county

SWIS codes are New York's six-digit town codes; the first two digits are the county. The invented
codes here start with 99. Replace the county name and codes in all of these:

- `territorial.catchment` in `config.yaml` (add it if missing), or the default list in
  `packages/contracts/src/mip_contracts/config.py`
- `COUNTY_CODES` and `LARKSPUR_SWIS_MUNICIPALITIES` in
  `packages/enrichment/src/mip_enrichment/connectors/deeds.py`
- `DEFAULT_COUNTY` in `packages/enrichment/src/mip_enrichment/connectors/parcel.py`
- the county and town names in `packages/orchestrator/src/mip_orchestrator/cli/data_in.py` and
  `property_matches.py`
- `fetcher_allowlist` in `packages/contracts/src/mip_contracts/config.py`, if you add your
  county's own website

The research prompts in `packages/research/src/mip_research/prompts` also name the invented county.
Their contents are checked by tests, so add a new prompt version instead of editing an old one.

## Tests

```bash
uv run pytest -n auto -m "not browser"
```

```bash
scripts/test-postgres.sh
```

The second one starts its own throwaway database in Docker. **Never run pytest with
`MIP_PG_DSN` set to a database you care about.** Database tests erase their target. Guards
refuse any database not named `mip_test*`, but do not rely on them.

## Backups

`scripts/backup.sh` and `scripts/restore.sh` cover the database and the encrypted files.
`scripts/backup-nightly.sh` needs `flock`, which Linux has and macOS does not. Schedule
examples are in `ops/supervision`.

## Reading the code

Each folder in `packages/` is one component. `contracts` holds the shared types, and the
components talk through it. `orchestrator` runs the steps. Comments mention ADRs, issues, and
`specs/` or `docs/` files from the private project this came from. Those are not included.

## License

MIT. See [LICENSE](LICENSE).
