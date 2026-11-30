"""register_manifest_concepts.py: dry-run purity + idempotency on a throwaway sqlite DB."""

import importlib.util
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from fd_open_data_mcp.models import Base, Concept, ConceptFamily

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "register_manifest_concepts.py"


def _load():
    spec = importlib.util.spec_from_file_location("register_manifest_concepts", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fixture_manifests(tmp_path: Path) -> Path:
    d = tmp_path / "spiders"
    (d / "src_a").mkdir(parents=True)
    (d / "src_a" / "manifest.yaml").write_text(
        "concepts:\n"
        "  - {concept: economic.gdp, entity_type: region, measure: value, unit: usd, frequency: yearly}\n"
        "  - {concept: weather.temperature, entity_type: region, measure: value, unit: celsius, frequency: hourly}\n"
        "  - {column: x, concept: incomplete.only}\n",
        encoding="utf-8")
    (d / "src_b").mkdir()
    # same five-tuple as src_a -> deduped, not double-inserted
    (d / "src_b" / "manifest.yaml").write_text(
        "concepts:\n"
        "  - {concept: economic.gdp, entity_type: region, measure: value, unit: usd, frequency: yearly}\n",
        encoding="utf-8")
    return d


def _counts(url: str, engine):
    with Session(engine) as s:
        return s.query(Concept).count(), s.query(ConceptFamily).count()


def test_dry_run_writes_nothing_then_real_run_is_idempotent(tmp_path, capsys):
    mod = _load()
    manifests = _fixture_manifests(tmp_path)
    url = f"sqlite:///{tmp_path / 'reg.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)

    mod.main(["--manifests-dir", str(manifests), "--database-url", url, "--dry-run"])
    assert _counts(url, engine) == (0, 0)

    mod.main(["--manifests-dir", str(manifests), "--database-url", url])
    concepts, families = _counts(url, engine)
    assert concepts == 2                      # incomplete tuple skipped, dup deduped
    assert families == 2                      # macro_economy + climate_environment
    out = capsys.readouterr().out
    assert "created=2" in out and "families=2" in out

    mod.main(["--manifests-dir", str(manifests), "--database-url", url])
    assert _counts(url, engine) == (2, 2)
    assert "created=0 existed=2" in capsys.readouterr().out
