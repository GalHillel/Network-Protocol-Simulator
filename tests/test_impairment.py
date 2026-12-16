import pytest

from netlab.impairment import DOWN, PROFILES, UP, Impairment, Profile, Rule


def verdicts(profile, count=2000, *, seed=1, direction=DOWN, gap=0.0, size=1000):
    impairment = Impairment(profile, seed)
    return [impairment.judge(direction, "DATA", i, size, i * gap) for i in range(count)]


def test_perfect_link_changes_nothing():
    for i, verdict in enumerate(verdicts(PROFILES["perfect"], gap=1.0)):
        assert verdict.deliveries == (float(i),)


def test_loss_rate_and_direction():
    profile = Profile(loss=0.3, ack_loss=0.1)
    down = sum(not v.deliveries for v in verdicts(profile)) / 2000
    up = sum(not v.deliveries for v in verdicts(profile, direction=UP)) / 2000
    assert down == pytest.approx(0.3, abs=0.03)
    assert up == pytest.approx(0.1, abs=0.03)


def test_decisions_belong_to_the_packet_and_not_to_the_order():
    profile = Profile(loss=0.5)
    forward, backward = Impairment(profile, 4), Impairment(profile, 4)
    first = {i: forward.judge(DOWN, "DATA", i, 100, 0) for i in range(200)}
    second = {i: backward.judge(DOWN, "DATA", i, 100, 0) for i in reversed(range(200))}
    assert first == second
    other = Impairment(profile, 5)
    assert first != {i: other.judge(DOWN, "DATA", i, 100, 0) for i in range(200)}


def test_turning_on_duplication_does_not_change_which_packets_are_lost():
    lost = [not v.deliveries for v in verdicts(Profile(loss=0.2))]
    assert lost == [not v.deliveries for v in verdicts(Profile(loss=0.2, duplicate=0.5))]


def test_jitter_keeps_the_order_and_reordering_breaks_it():
    times = [v.deliveries[0] for v in verdicts(Profile(latency_ms=10, jitter_ms=50), gap=0.001)]
    assert times == sorted(times)
    assert all(t - i * 0.001 + 1e-9 >= 0.010 for i, t in enumerate(times))
    times = [v.deliveries[0] for v in verdicts(Profile(reorder=0.2, reorder_gap_ms=5), gap=0.001)]
    assert times != sorted(times)


def test_duplicates():
    copies = [len(v.deliveries) for v in verdicts(Profile(duplicate=0.25))]
    assert copies.count(2) / len(copies) == pytest.approx(0.25, abs=0.03)


def test_bandwidth_spaces_packets_and_the_queue_overflows():
    # 1000 bytes at 1 Mbit/s take 8 ms. Four fit in a 4 KiB queue.
    got = verdicts(Profile(bandwidth_kbps=1000, queue_kb=4), 6)
    assert [v.deliveries[0] for v in got[:4]] == pytest.approx([0.008, 0.016, 0.024, 0.032])
    assert [v.cause for v in got[4:]] == ["queue", "queue"]


def test_burst_loses_packets_in_a_row():
    causes = [v.cause for v in verdicts(Profile(burst=0.02, burst_length=6), 5000)]
    runs = [len(r) for r in "".join("x" if c else "." for c in causes).split(".") if r]
    assert runs
    assert all(run % 6 == 0 for run in runs[:-1])


def test_outage_begins_after_n_packets_and_ends():
    got = verdicts(Profile(outage_after=10, outage_ms=490), 100, gap=0.02)
    assert [i for i, v in enumerate(got) if v.cause == "outage"] == list(range(10, 35))
    got = verdicts(Profile(outage_after=10), 100, gap=1.0)
    assert all(v.cause == "outage" for v in got[10:])


def test_rules_hit_one_copy_of_one_packet():
    profile = Profile(rules=(Rule("drop", "DATA", 5, 2), Rule("duplicate", "DATA", 6)))
    impairment = Impairment(profile)
    assert impairment.judge(DOWN, "DATA", 5, 1, 0).deliveries
    assert impairment.judge(DOWN, "DATA", 5, 1, 0).cause == "rule"
    assert impairment.judge(DOWN, "DATA", 5, 1, 0).deliveries
    assert len(impairment.judge(DOWN, "DATA", 6, 1, 0).deliveries) == 2


def test_profiles_round_trip_and_reject_nonsense():
    for profile in PROFILES.values():
        assert Profile.from_dict(profile.to_dict()) == profile
    for bad in ({"loss": 1.1}, {"latency_ms": -1}, {"surprise": 1}, {"queue_kb": 0}):
        with pytest.raises(ValueError):
            Profile.from_dict(bad)
