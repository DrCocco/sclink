from sclink import styles
from sclink.pclink.suggest import discogs_family


def test_discogs_query():
    q = styles.query_of
    assert q("Hot Since 82 feat. X", "Knee Deep in Louise (Original Mix)") == ("Hot Since 82", "Knee Deep in Louise")
    assert q("Tiësto Feat. Maxi Jazz", "Dance4life") == ("Tiësto", "Dance4life")
    assert q("", "01 - Snap - Rhythm Is A Dancer") == ("", "Snap Rhythm Is A Dancer")  # free text, no track number
    assert styles.Cache.key("Snap!", "Rhythm Is A Dancer (7'' Edit)") == "snap!|rhythm is a dancer"


def test_discogs_family():
    assert discogs_family(["Euro House", "Trance", "Eurodance"], ["Electronic"]) == "house"
    assert discogs_family(["Deep House", "Tech House"], []) == "house"
    assert discogs_family(["Vocal", "Ballad"], ["Pop"]) == "pop"
    assert discogs_family([], ["Rock"]) == "rock"
    assert discogs_family(["Synth-pop", "New Wave"], []) == "dancepop"


def test_cache_roundtrip(tmp_path):
    c = styles.Cache(tmp_path / "d.sqlite")
    c.put("Burnski", "Me and You", {"styles": ["Deep House"], "genres": ["Electronic"]})
    assert c.get("burnski", "Me and You (Original Mix)") == {"styles": ["Deep House"], "genres": ["Electronic"]}


def test_search_keeps_label_year_cover_popularity(monkeypatch):
    answer = {"results": [
        {"style": ["Deep House"], "genre": ["Electronic"], "label": ["Moda Black", "Defected"], "year": "2013",
         "cover_image": "https://i.discogs.com/a.jpg", "community": {"have": 300, "want": 120}},
        {"style": ["House"], "genre": ["Electronic"], "label": ["Not On Label (Hot Since 82 Self-released)"],
         "year": "2012", "cover_image": "https://st.discogs.com/spacer.gif", "community": {"have": 900, "want": 50}},
    ]}
    monkeypatch.setattr(styles, "_get", lambda tok, params: answer)
    r = styles.search("t", "Hot Since 82", "Knee Deep in Louise")
    assert r["styles"] == ["Deep House", "House"] and r["label"] == "Moda Black" and r["year"] == 2012
    assert r["cover"] == "https://i.discogs.com/a.jpg" and (r["have"], r["want"]) == (900, 120) and r["v"] == styles.VERSION
