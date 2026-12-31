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
