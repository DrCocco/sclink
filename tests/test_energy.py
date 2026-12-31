import numpy as np

from sclink import energy


def test_levels_are_quintiles_and_follow_the_features():
    rng = np.random.default_rng(0)
    feats, bpm = {}, {}
    for i in range(100):
        e = i / 99  # 0 calm .. 1 peak
        feats[f"t{i}"] = {"v": energy.VERSION, "loud": -20 + 14 * e + rng.normal(0, .3), "low": .1 + .6 * e,
                          "flow": .2 + .3 * e, "flux": .3 + .1 * e, "beat": .2 + .7 * e}
        bpm[f"t{i}"] = 90 + 40 * e
    lv = energy.levels(feats, bpm)
    assert sorted(set(lv.values())) == [1, 2, 3, 4, 5]
    assert all(list(lv.values()).count(k) == 20 for k in range(1, 6))
    assert lv["t0"] == 1 and lv["t99"] == 5 and lv["t50"] == 3


def test_features_of_a_kick_loop_beat_a_quiet_pad():
    sr = energy.SR
    t = np.arange(sr * 20) / sr
    pad = (0.05 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    kick = np.zeros_like(pad)
    for b in np.arange(0, 20, 60 / 125):  # 125 BPM kicks
        i = int(b * sr)
        n = min(2000, len(kick) - i)
        kick[i:i + n] += 0.9 * np.sin(2 * np.pi * 55 * np.arange(n) / sr) * np.exp(-np.arange(n) / 400)
    a, b = energy.features(pad), energy.features(kick + pad)
    assert b["low"] > a["low"] and b["flow"] > a["flow"] and b["loud"] > a["loud"]
    lv = energy.levels({"pad": a, "kick": b, **{f"x{i}": {**a, "loud": a["loud"] + i} for i in range(3)}}, {})
    assert lv["kick"] == 5 and lv["pad"] < 5


def test_store_keeps_only_current_version(tmp_path):
    st = energy.Store(tmp_path / "e.sqlite")
    st.put("/a.mp3", 1, 1.0, {"v": energy.VERSION, "loud": -8})
    st.put("/b.mp3", 1, 1.0, {"v": 0, "loud": -8})
    st.put("/c.mp3", 1, 1.0, None)  # unreadable: remembered, not retried
    assert list(st.all()) == ["/a.mp3"] and st.stale() == {"/b.mp3"}
