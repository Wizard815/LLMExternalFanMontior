import ilo_fan


def test_clock_reads_are_cached(monkeypatch):
    reads = []
    now = [100.0]
    monkeypatch.setattr(ilo_fan, "_clock_cache", {})
    monkeypatch.setattr(ilo_fan.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ilo_fan, "_read_num", lambda path: reads.append(path) or 1_000_000_000)
    monkeypatch.setattr(ilo_fan, "_top_mclk", lambda dev: 1000)

    assert ilo_fan._clocks("card1", "hw") == (1000.0, 1000)
    now[0] += ilo_fan.CLOCK_TTL_SEC - 0.1
    ilo_fan._clocks("card1", "hw")
    assert len(reads) == 1
    now[0] += 0.2
    ilo_fan._clocks("card1", "hw")
    assert len(reads) == 2
