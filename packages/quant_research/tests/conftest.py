from pathlib import Path

import pytest
from fixtures.generate import archives
from quant_research.data_store import ResearchStore
from quant_research.ingestion import SYNTHETIC_FIXTURE, ArchiveInput

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_store(tmp_path):
    def make(name="fixture", **options):
        paths = archives(tmp_path / name, **options)
        store = ResearchStore(tmp_path / f"{name}.sqlite")
        store.ingest([ArchiveInput.infer(path, source_kind=SYNTHETIC_FIXTURE) for path in paths])
        return store

    return make
