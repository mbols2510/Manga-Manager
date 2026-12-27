"""Ports of tests/test_v36_covers.py: covers come straight from Suwayomi's thumbnails folder."""
from manga_manager.app.pipeline.covers import CoverStore, sniff_mime

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


class Api:
    def __init__(self, data=None):
        self.data, self.calls = data, 0

    async def download_thumbnail(self, manga_id):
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


async def test_api_is_only_a_fallback_and_is_not_stored(tmp_path):
    api = Api(JPEG)
    store = CoverStore(tmp_path, api)
    (tmp_path / "1.jpg").write_bytes(PNG)
    assert (await store.get(1)).mime == "image/png" and api.calls == 0
    cover = await store.get(2)
    assert cover.mime == "image/jpeg" and cover.path is None and api.calls == 1
    assert [p.name for p in tmp_path.iterdir()] == ["1.jpg"]
    assert await CoverStore(tmp_path, Api(b"not an image")).get(3) is None


async def test_cover_file_keeps_the_real_extension(tmp_path):
    thumbs, folder = tmp_path / "t", tmp_path / "series"
    thumbs.mkdir()
    folder.mkdir()
    (thumbs / "5.png").write_bytes(JPEG)
    store = CoverStore(thumbs, None)
    assert await store.write_cover_file(5, folder, "cover.png") and (folder / "cover.jpg").read_bytes() == JPEG
    assert not await store.write_cover_file(5, folder, "cover.png")      # an existing cover.* is never replaced


async def test_suwayomi_client_thumbnail_fallback(env):
    store = CoverStore(env.thumbs, env.pipe.d.suwayomi)
    cover = await store.get(99)
    assert cover.mime == "image/jpeg" and cover.path is None


def test_sniff_mime_knows_the_avif_thumbnails_suwayomi_writes(tmp_path):
    avif = b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00"
    assert sniff_mime(avif) == "image/avif"
    (tmp_path / "7.avif").write_bytes(avif)
    cover = CoverStore(tmp_path).find(7)
    assert cover is not None and cover.suffix == ".avif"
