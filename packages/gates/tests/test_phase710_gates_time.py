from datetime import date

from mip_contracts.research import ResearchOutput
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_gates.bench import normalise


def test_bench_cache_key_uses_utc_date(monkeypatch) -> None:
    monkeypatch.setattr("mip_gates.bench.utc_today", lambda: date(2026, 8, 5))
    output = ResearchOutput.model_validate(next(iter(GOLDEN_RESEARCH_RUNS.values())).payload)
    run, _claims = normalise(output)
    assert str(run.cache_key).endswith("|2026-08-05")
