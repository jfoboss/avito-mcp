
import pytest

from avito_mcp import files
from avito_mcp.browser import AvitoError
from avito_mcp.files import download_destination, download_image, validate_images


@pytest.mark.parametrize(
    "name, header",
    [
        ("one.jpg", b"\xff\xd8\xffrest"),
        ("one.png", b"\x89PNG\r\n\x1a\nrest"),
        ("one.webp", b"RIFF1234WEBPrest"),
    ],
)
def test_validate_images_inside_root(tmp_path, name, header):
    root = tmp_path / "uploads"
    root.mkdir()
    image = root / name
    image.write_bytes(header)
    assert validate_images([str(image)], [root]) == [image.resolve()]


def test_validate_images_rejects_outside_traversal_and_bad_content(tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8\xffrest")
    with pytest.raises(AvitoError, match="вне разрешённых"):
        validate_images([str(outside)], [root])

    bad = root / "bad.jpg"
    bad.write_bytes(b"not an image")
    with pytest.raises(AvitoError, match="Содержимое"):
        validate_images([str(bad)], [root])

    wrong_extension = root / "image.txt"
    wrong_extension.write_bytes(b"\xff\xd8\xffrest")
    with pytest.raises(AvitoError, match="Не изображение"):
        validate_images([str(wrong_extension)], [root])


def test_validate_images_rejects_too_many_and_too_large(tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    with pytest.raises(AvitoError, match="от 1 до 10"):
        validate_images([], [root])
    image = root / "large.jpg"
    with image.open("wb") as stream:
        stream.write(b"\xff\xd8\xff")
        stream.truncate(files.MAX_IMAGE_BYTES + 1)
    with pytest.raises(AvitoError, match="больше 20"):
        validate_images([str(image)], [root])


def test_download_destination_checks_before_creating_directory(tmp_path):
    root = tmp_path / "downloads"
    outside = tmp_path / "must-not-exist"
    with pytest.raises(AvitoError, match="вне AVITO_MCP_DOWNLOAD_ROOT"):
        download_destination(root, str(outside), "item")
    assert not outside.exists()
    destination, prefix = download_destination(root, "nested", "item-1")
    assert destination == (root / "nested").resolve()
    assert destination.is_dir()
    assert prefix == "item-1"


class _Headers:
    def __init__(self, content_type="image/jpeg"):
        self.content_type = content_type

    def get_content_type(self):
        return self.content_type


class _Response:
    def __init__(self, data=b"image", content_type="image/jpeg"):
        self.data = data
        self.headers = _Headers(content_type)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, limit=-1):
        return self.data if limit < 0 else self.data[:limit]


class _Opener:
    def __init__(self, response):
        self.response = response

    def open(self, request, timeout):
        return self.response


def test_download_never_deletes_an_existing_file(tmp_path, monkeypatch):
    target = tmp_path / "existing.jpg"
    target.write_bytes(b"original")
    monkeypatch.setattr(files.urllib.request, "build_opener", lambda handler: _Opener(_Response()))
    with pytest.raises(AvitoError, match="перезапись запрещена"):
        download_image("https://80.img.avito.st/image.jpg", target)
    assert target.read_bytes() == b"original"


def test_download_rejects_oversize_and_empty_without_artifact(tmp_path, monkeypatch):
    target = tmp_path / "new.jpg"
    monkeypatch.setattr(files.urllib.request, "build_opener", lambda handler: _Opener(_Response(b"x" * 11)))
    with pytest.raises(AvitoError, match="превышает"):
        download_image("https://80.img.avito.st/image.jpg", target, max_bytes=10)
    assert not target.exists()

    monkeypatch.setattr(files.urllib.request, "build_opener", lambda handler: _Opener(_Response(b"")))
    with pytest.raises(AvitoError, match="Пустой"):
        download_image("https://80.img.avito.st/image.jpg", target)
    assert not target.exists()
