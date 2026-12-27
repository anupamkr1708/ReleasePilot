import os

import pytest

from scripts.p2_measure import Sample, identity, phases, summarize


def test_measurement_rejects_incomplete_or_mutating():
    with pytest.raises(ValueError):
        summarize([])
    case = dict(
        future={"issues": []},
        issues=[],
        recovery="failed",
        phases=[dict(phase="reverify", dispatches=1, mutated=False)],
    )
    with pytest.raises(ValueError, match="side effect"):
        phases(case)
    sample = Sample()
    if identity(os.getpid()):
        sample.tick()
        assert sample.n == 1 and sample.peaks["rss_kib"] > 0
