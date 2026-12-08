"""3.6.0: covers come straight from Suwayomi's thumbnails folder, without conversion or cache."""
from manga_manager.config import Config
from manga_manager.covers import CoverStore, sniff_mime

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


class Api:
    def __init__(self, data=None):
        self.data, self.calls = data, 0

    def download_thumbnail(self, manga_id):
        self.calls += 1
        return self.data


def test_sniff_mime():
    assert sniff_mime(PNG) == "image/png" and sniff_mime(JPEG) == "image/jpeg"
    assert sniff_mime(b"RIFF\0\0\0\0WEBPxx") == "image/webp" and sniff_mime(b"junk") == "application/octet-stream"


def test_file_is_used_as_is_with_its_real_type(tmp_path):
    (tmp_path / "7.png").write_bytes(JPEG)            # misleading extension: the content decides
    (tmp_path / "70.png").write_bytes(PNG)
    store = CoverStore(tmp_path, Api())
    cover = store.find(7)
    assert cover.mime == "image/jpeg" and cover.path == tmp_path / "7.png" and cover.read() == JPEG
    assert store.find(8) is None and not (tmp_path / "thumbnails").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["7.png", "70.png"]     # nothing written


def test_api_is_only_a_fallback_and_is_not_stored(tmp_path):
    api = Api(JPEG)
    store = CoverStore(tmp_path, api)
    (tmp_path / "1.jpg").write_bytes(PNG)
    assert store.get(1).mime == "image/png" and api.calls == 0
    cover = store.get(2)
    assert cover.mime == "image/jpeg" and cover.path is None and api.calls == 1
    assert [p.name for p in tmp_path.iterdir()] == ["1.jpg"]
    assert CoverStore(tmp_path, Api(b"not an image")).get(3) is None


def test_cover_file_keeps_the_real_extension(tmp_path):
    thumbs, folder = tmp_path / "t", tmp_path / "series"
    thumbs.mkdir(); folder.mkdir()
    (thumbs / "5.png").write_bytes(JPEG)
    store = CoverStore(thumbs, None)
    assert store.write_cover_file(5, folder, "cover.png") and (folder / "cover.jpg").read_bytes() == JPEG
    assert not store.write_cover_file(5, folder, "cover.png")      # an existing cover.* is never replaced


def test_thumb_route_serves_the_original_file(tmp_path):
    from manga_manager.web import create_app
    from test_alias_auto import FakeHistory
    thumbs = tmp_path / "thumbs"; thumbs.mkdir()
    (thumbs / "9.png").write_bytes(JPEG)
    cfg = Config(suwayomi_thumbnails=thumbs, data_dir=tmp_path, auth_enabled=False)
    client = create_app(cfg, FakeHistory(), CoverStore(thumbs, Api(PNG)), None).test_client()
    r = client.get("/thumb/9.png")
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.data == JPEG
    r = client.get("/thumb/10.png")                                 # no file: Suwayomi's API answers
    assert r.status_code == 200 and r.mimetype == "image/png" and r.data == PNG
    assert not (tmp_path / "thumbnails").exists()
