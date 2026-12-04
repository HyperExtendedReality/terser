import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "benchmark_integrity", Path(__file__).resolve().parents[1] / "scripts" / "benchmark_integrity.py"
)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def test_integrity_fixtures_pass():
    report = benchmark.run_integrity_benchmark()
    assert report["fixture_type"] == "synthetic"
    assert len(report["cases"]) == 4
    assert report["passed"], report


def test_cli_reports_failure(monkeypatch, capsys):
    monkeypatch.setattr(benchmark, "run_integrity_benchmark", lambda: {
        "passed": False, "cases": [{"name": "broken", "passed": False, "elapsed_ms": 1}]
    })
    assert benchmark.main([]) == 1
    assert "FAIL broken" in capsys.readouterr().out
