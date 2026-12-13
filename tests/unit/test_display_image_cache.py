"""Display JPEG cache tests (synthetic images only)."""

import io
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

from frameflow.derivatives import DisplayFailures, DisplayImageCache, DisplayImageError
from frameflow.derivatives import display as display_module
from frameflow.domain import LocalSource, Photo, ReferenceSource
from frameflow.metadata import register_image_formats

pytestmark = pytest.mark.unit

HeicFactory = Callable[[Path, tuple[int, int]], Path]

ORIENTATION = 0x0112
XMP_ORIENTATION_6 = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF'
    b' xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description'
    b' xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/></rdf:RDF></x:xmpmeta>'
)


def _photo(path: Path, photo_id: str = "ab" * 32) -> Photo:
    return Photo(id=photo_id, library_id="default", source=LocalSource(path), content_hash=photo_id)


def _marked(size: tuple[int, int]) -> Image.Image:
    """Red left half, blue right half, green top strip: tells rotations apart."""

    width, height = size
    image = Image.new("RGB", size, (255, 0, 0))
    image.paste((0, 0, 255), (width // 2, 0, width, height))
    image.paste((0, 255, 0), (0, 0, width, height // 8))
    return image


def _exif(orientation: int) -> bytes:
    exif = Image.Exif()
    exif[ORIENTATION] = orientation
    return exif.tobytes()


def _dominant(pixel: object) -> str:
    assert isinstance(pixel, tuple)
    return "rgb"[max(range(3), key=lambda channel: pixel[channel])]


def _open_output(path: Path) -> Image.Image:
    image = Image.open(path)
    assert image.format == "JPEG"
    return image


@pytest.mark.parametrize(
    "suffix, pil_format", [(".png", "PNG"), (".webp", "WEBP"), (".jpg", "JPEG")]
)
def test_renders_jpeg_from_common_formats(tmp_path: Path, suffix: str, pil_format: str) -> None:
    source = tmp_path / f"photo{suffix}"
    Image.new("RGB", (640, 480), (10, 200, 30)).save(source, format=pil_format)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == (640, 480)


def test_renders_jpeg_from_heic(tmp_path: Path, make_heic: HeicFactory) -> None:
    source = make_heic(tmp_path / "IMG_0001.HEIC", (640, 480))

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == (640, 480)


def test_renders_rgba_png_as_rgb_jpeg(tmp_path: Path) -> None:
    source = tmp_path / "alpha.png"
    Image.new("RGBA", (64, 64), (10, 20, 30, 0)).save(source)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.mode == "RGB"


@pytest.mark.parametrize("pil_format", ["PNG", "JPEG"])
def test_longest_edge_is_capped(tmp_path: Path, pil_format: str) -> None:
    # JPEG exercises the Image.draft path, PNG the full decode.
    source = tmp_path / f"big.{pil_format.lower()}"
    Image.new("RGB", (4000, 3000), (90, 90, 90)).save(source, format=pil_format)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == (1920, 1440)


def test_small_images_are_not_upscaled(tmp_path: Path) -> None:
    source = tmp_path / "small.jpg"
    Image.new("RGB", (800, 600)).save(source)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == (800, 600)


@pytest.mark.parametrize(
    "orientation, size, top_left",
    [(1, (200, 100), "g"), (3, (200, 100), "b"), (6, (100, 200), "r"), (8, (100, 200), "g")],
)
def test_jpeg_exif_orientation_is_applied(
    tmp_path: Path, orientation: int, size: tuple[int, int], top_left: str
) -> None:
    source = tmp_path / "oriented.jpg"
    _marked((200, 100)).save(source, format="JPEG", exif=_exif(orientation), quality=95)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == size
        assert _dominant(image.getpixel((2, 2))) == top_left
        assert image.getexif().get(ORIENTATION) in (None, 1)


@pytest.mark.parametrize(
    "metadata",
    [{"exif": _exif(6)}, {"exif": _exif(6), "xmp": XMP_ORIENTATION_6}, {"xmp": XMP_ORIENTATION_6}],
    ids=["exif", "exif+xmp", "xmp"],
)
def test_heic_orientation_is_applied_exactly_once(
    tmp_path: Path, metadata: dict[str, bytes]
) -> None:
    # Regression guard: pillow-heif rotates HEIC on open and resets the orientation tags.
    # If it stopped resetting them, exif_transpose would rotate a second time (200x100);
    # if it stopped rotating, the output would stay landscape. Either fails here.
    register_image_formats()
    source = tmp_path / "portrait.heic"
    _marked((200, 100)).save(source, format="HEIF", quality=95, **metadata)

    output = DisplayImageCache(tmp_path / "generated", 1920).get_or_create(_photo(source))

    with _open_output(output) as image:
        assert image.size == (100, 200)
        assert _dominant(image.getpixel((2, 2))) == "r"


def test_cache_hit_returns_existing_file_without_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "photo.jpg"
    Image.new("RGB", (64, 48)).save(source)
    cache = DisplayImageCache(tmp_path / "generated", 1920)
    first = cache.get_or_create(_photo(source))

    def fail_open(*args: object, **kwargs: object) -> Image.Image:
        raise AssertionError("cache hit must not decode the original")

    monkeypatch.setattr("frameflow.derivatives.display.Image.open", fail_open)

    assert cache.get_or_create(_photo(source)) == first


def test_deleting_generated_files_regenerates_them(tmp_path: Path) -> None:
    source = tmp_path / "photo.png"
    Image.new("RGB", (2400, 1600), (1, 2, 3)).save(source)
    root = tmp_path / "generated"
    cache = DisplayImageCache(root, 1920)
    first = cache.get_or_create(_photo(source))
    with Image.open(first) as image:
        first_size = image.size

    shutil.rmtree(root)
    second = cache.get_or_create(_photo(source))

    assert second == first
    with Image.open(second) as image:
        assert image.size == first_size


def test_path_is_keyed_by_photo_id_and_recipe(tmp_path: Path) -> None:
    root = tmp_path / "generated"
    photo = _photo(tmp_path / "photo.jpg", photo_id="c0ffee" + "0" * 58)

    path = DisplayImageCache(root, 1920).path_for(photo)

    assert path == root / "display" / "max1920-q85-v1" / "default" / "c0" / f"{photo.id}.jpg"
    assert DisplayImageCache(root, 1280).path_for(photo) != path


def test_undecodable_heic_raises_display_image_error(
    tmp_path: Path, make_data_truncated_heic: HeicFactory
) -> None:
    source = make_data_truncated_heic(tmp_path / "truncated.heic", (640, 480))
    root = tmp_path / "generated"

    with pytest.raises(DisplayImageError) as caught:
        DisplayImageCache(root, 1920).get_or_create(_photo(source))

    assert caught.value.error_type == "ValueError"
    assert caught.value.source_path == source
    assert not root.exists()


def test_write_failure_raises_os_error_and_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "photo.jpg"
    Image.new("RGB", (64, 48)).save(source)
    root = tmp_path / "generated"

    def fail_replace(src: str, dst: Path) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr("frameflow.derivatives.display.os.replace", fail_replace)

    with pytest.raises(OSError, match="No space left") as caught:
        DisplayImageCache(root, 1920).get_or_create(_photo(source))

    assert not isinstance(caught.value, DisplayImageError)
    assert [path for path in root.rglob("*") if path.is_file()] == []


def test_original_bytes_are_unchanged(tmp_path: Path) -> None:
    source = tmp_path / "photo.jpg"
    _marked((300, 200)).save(source, format="JPEG", exif=_exif(6))
    before = source.read_bytes()
    before_mtime = source.stat().st_mtime_ns

    DisplayImageCache(tmp_path / "generated", 100).get_or_create(_photo(source))

    assert source.read_bytes() == before
    assert source.stat().st_mtime_ns == before_mtime
    assert sorted(path.name for path in tmp_path.iterdir()) == ["generated", "photo.jpg"]


def test_draft_size_keeps_aspect_ratio_and_reaches_max_edge() -> None:
    assert display_module._draft_size((4032, 3024), 1920) == (1920, 1440)
    assert display_module._draft_size((3024, 4032), 1920) == (1440, 1920)
    assert display_module._draft_size((800, 600), 1920) == (800, 600)


def test_display_failures_record_and_snapshot(tmp_path: Path) -> None:
    failures = DisplayFailures()
    failures.record(_photo(tmp_path / "b.heic", photo_id="id-b"), "ValueError")
    failures.record(_photo(tmp_path / "a.heic", photo_id="id-a"), "OSError")

    assert failures.contains("id-a")
    assert not failures.contains("id-c")
    assert [(f.photo_id, f.error) for f in failures.snapshot()] == [
        ("id-a", "OSError"),
        ("id-b", "ValueError"),
    ]


# --- Per-library paths and the startup move (RM2b, #140) ---

RECIPE = Path("display") / "max1920-q85-v1"


def test_local_path_is_under_default_library_and_id_shard(tmp_path: Path) -> None:
    photo = _photo(tmp_path / "photo.jpg", photo_id="3d" + "1" * 62)

    path = DisplayImageCache(tmp_path, 1920).path_for(photo)

    assert path == tmp_path / RECIPE / "default" / "3d" / f"{photo.id}.jpg"


def test_reference_path_shards_on_the_hash_part(tmp_path: Path) -> None:
    photo_id = "ck-3f" + "9" * 62
    photo = Photo(id=photo_id, library_id="family", source=ReferenceSource("ck", "asset-1"))

    path = DisplayImageCache(tmp_path, 1920).path_for(photo)

    assert path == tmp_path / RECIPE / "family" / "3f" / f"{photo_id}.jpg"


def _legacy_file(root: Path, photo_id: str, content: bytes = b"jpeg") -> Path:
    path = root / RECIPE / photo_id[:2] / f"{photo_id}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_move_legacy_files_moves_into_default_and_removes_empty_shard(tmp_path: Path) -> None:
    photo_id = "ab" + "c" * 62
    legacy = _legacy_file(tmp_path, photo_id)
    cache = DisplayImageCache(tmp_path, 1920)

    assert cache.move_legacy_files() == 1

    moved = cache.path_for(_photo(tmp_path / "photo.jpg", photo_id))
    assert moved == tmp_path / RECIPE / "default" / "ab" / f"{photo_id}.jpg"
    assert moved.read_bytes() == b"jpeg"
    assert not legacy.exists()
    assert not legacy.parent.exists()


def test_move_legacy_files_second_run_is_a_quiet_no_op(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _legacy_file(tmp_path, "ab" + "c" * 62)
    cache = DisplayImageCache(tmp_path, 1920)
    cache.move_legacy_files()
    caplog.clear()
    caplog.set_level(logging.DEBUG)

    assert cache.move_legacy_files() == 0
    assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []


def test_move_legacy_files_without_a_recipe_folder_returns_zero(tmp_path: Path) -> None:
    assert DisplayImageCache(tmp_path / "missing", 1920).move_legacy_files() == 0


def test_move_legacy_files_leaves_everything_else_alone(tmp_path: Path) -> None:
    recipe = tmp_path / RECIPE
    keep = [
        # Not a 64-hex name, a .tmp partial, and a file whose name does not match its shard.
        recipe / "ab" / "notes.jpg",
        recipe / "ab" / ".abcdef.tmp",
        recipe / "cd" / f"{'ab' * 32}.jpg",
        # Library folders, including one whose slug is 2 hex characters.
        recipe / "default" / "ef" / f"{'ef' * 32}.jpg",
        recipe / "aa" / "12" / f"{'12' * 32}.jpg",
        # Another recipe's legacy layout.
        tmp_path / "display" / "max1280-q85-v1" / "ab" / f"{'ab' * 32}.jpg",
    ]
    for path in keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    assert DisplayImageCache(tmp_path, 1920).move_legacy_files() == 0

    assert all(path.is_file() for path in keep)


def test_move_legacy_files_keeps_unmovable_files_and_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = _legacy_file(tmp_path, "ab" + "c" * 62)
    movable = _legacy_file(tmp_path, "cd" + "e" * 62)
    destination = tmp_path / RECIPE / "default" / "ab"
    destination.mkdir(parents=True)
    destination.chmod(0o500)
    caplog.set_level(logging.DEBUG)
    try:
        moved = DisplayImageCache(tmp_path, 1920).move_legacy_files()
    finally:
        destination.chmod(0o700)

    assert moved == 1
    assert blocked.is_file()
    assert not movable.exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].endswith("moved=1 failed=1")
    assert str(tmp_path) not in warnings[0]


# --- Reference renditions (RM6a) --------------------------------------------------------

GPS_IFD = 0x8825
MAKE = 0x010F


def _jpeg_with_gps(size: tuple[int, int] = (2400, 1600)) -> bytes:
    """A synthetic JPEG carrying camera and GPS EXIF tags, as an Apple rendition might."""

    exif = Image.Exif()
    exif[MAKE] = "SynthCam"
    gps = exif.get_ifd(GPS_IFD)
    gps[1] = "N"
    gps[2] = (41.0, 52.0, 30.0)
    buffer = io.BytesIO()
    Image.new("RGB", size, (10, 200, 90)).save(buffer, format="JPEG", exif=exif.tobytes())
    data = buffer.getvalue()
    with Image.open(io.BytesIO(data)) as check:
        assert check.getexif().get_ifd(GPS_IFD)  # the fixture really has GPS
    return data


def _reference_photo(photo_id: str = "ck-" + "3f" * 32) -> Photo:
    return Photo(
        id=photo_id,
        library_id="family",
        source=ReferenceSource("ck", "synthetic-asset-1"),
    )


def test_render_bytes_fits_max_edge_and_drops_exif_and_gps(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)

    jpeg = cache.render_bytes(_jpeg_with_gps())

    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        assert image.size == (1920, 1280)
        assert not image.getexif()
        assert "exif" not in image.info
        assert "xmp" not in image.info


def test_render_bytes_raises_display_image_error_for_undecodable_bytes(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)

    with pytest.raises(DisplayImageError) as caught:
        cache.render_bytes(b"not an image")

    assert caught.value.source_path is None
    assert caught.value.error_type == "UnidentifiedImageError"


def test_cached_returns_none_until_stored_then_the_path(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)
    photo = _reference_photo()
    assert cache.cached(photo) is None

    path = cache.store(photo, cache.render_bytes(_jpeg_with_gps((64, 48))))

    assert path == cache.path_for(photo)
    assert cache.cached(photo) == path
    assert cache.get_or_create(photo) == path  # a cached reference photo needs no original


def test_concurrent_stores_of_one_photo_leave_one_valid_file(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)
    photo = _reference_photo()
    jpegs = [cache.render_bytes(_jpeg_with_gps((64 + i, 48))) for i in range(2)]
    barrier = threading.Barrier(8)

    def store(index: int) -> None:
        barrier.wait()
        for _ in range(20):
            cache.store(photo, jpegs[index % 2])

    threads = [threading.Thread(target=store, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    files = list(cache.path_for(photo).parent.iterdir())
    assert files == [cache.path_for(photo)]  # no temporary files left behind
    assert cache.path_for(photo).read_bytes() in jpegs


# --- Cache cap: touch and evict_library (RM6b) -------------------------------------------


def _aged_file(cache: DisplayImageCache, library_id: str, name: str, age: float) -> Path:
    """A 1,000-byte cached JPEG for a synthetic photo, last served `age` seconds ago."""

    photo = Photo(
        id=f"ck-{name * 32}",
        library_id=library_id,
        source=ReferenceSource("ck", f"synthetic-{name}"),
    )
    path = cache.store(photo, b"j" * 1000)
    when = time.time() - age
    os.utime(path, (when, when))
    return path


def test_touch_sets_mtime_to_now_and_reports_a_missing_file(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)
    path = _aged_file(cache, "family", "a1", age=3600)

    assert cache.touch(path) is True
    assert path.stat().st_mtime > time.time() - 5

    path.unlink()
    assert cache.touch(path) is False


def test_evict_deletes_least_recently_served_first(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=2500)
    oldest = _aged_file(cache, "family", "a1", age=4 * 3600)
    older = _aged_file(cache, "family", "b2", age=3 * 3600)
    old = _aged_file(cache, "family", "c3", age=2 * 3600)
    newest = _aged_file(cache, "family", "d4", age=3600)

    assert cache.evict_library("family", keep=newest) == 2

    assert not oldest.exists()
    assert not older.exists()
    assert old.exists()
    assert newest.exists()


def test_evict_under_the_cap_deletes_nothing(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=2000)
    first = _aged_file(cache, "family", "a1", age=7200)
    second = _aged_file(cache, "family", "b2", age=3600)

    assert cache.evict_library("family", keep=second) == 0
    assert first.exists()


def test_evict_touches_only_its_own_library(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1000)
    other = [_aged_file(cache, "other", name, age=9 * 3600) for name in ("e5", "f6")]
    mine_old = _aged_file(cache, "family", "a1", age=2 * 3600)
    mine_new = _aged_file(cache, "family", "b2", age=3600)

    assert cache.evict_library("family", keep=mine_new) == 1

    assert not mine_old.exists()
    assert mine_new.exists()
    assert all(path.exists() for path in other)  # older, but another library's


def test_evict_never_touches_the_local_default_library(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1)
    local = [_aged_file(cache, "default", name, age=9 * 3600) for name in ("a1", "b2")]

    assert cache.evict_library("default", keep=local[0]) == 0
    assert all(path.exists() for path in local)


def test_evict_without_a_cap_deletes_nothing(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920)
    files = [_aged_file(cache, "family", name, age=9 * 3600) for name in ("a1", "b2")]

    assert cache.evict_library("family", keep=files[1]) == 0
    assert all(path.exists() for path in files)


def test_evict_keeps_keep_and_recently_served_files(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1)
    keep = _aged_file(cache, "family", "a1", age=9 * 3600)  # oldest, but the caller's file
    recent = _aged_file(cache, "family", "b2", age=10)  # inside the grace period
    old = _aged_file(cache, "family", "c3", age=3600)

    assert cache.evict_library("family", keep=keep) == 1

    assert keep.exists()
    assert recent.exists()
    assert not old.exists()


def test_evict_ignores_temporary_files(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1500)
    keep = _aged_file(cache, "family", "a1", age=3600)
    temporary = keep.parent / ".write-in-progress.tmp"
    temporary.write_bytes(b"t" * 100_000)

    assert cache.evict_library("family", keep=keep) == 0  # 1,000 bytes counted, not 101,000
    assert temporary.exists()


def test_evict_keeps_a_file_served_after_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1)
    keep = _aged_file(cache, "family", "a1", age=3600)
    served = _aged_file(cache, "family", "b2", age=7200)
    real_scan = cache._scan

    def scan_then_serve(folder: Path) -> tuple[list[tuple[float, int, Path]], int, int]:
        result = real_scan(folder)
        assert cache.touch(served)  # a display serves it between the scan and the delete
        return result

    monkeypatch.setattr(cache, "_scan", scan_then_serve)

    assert cache.evict_library("family", keep=keep) == 0
    assert served.exists()


def test_evict_logs_library_and_counts_but_no_file_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = DisplayImageCache(tmp_path, max_edge=1920, reference_cap_bytes=1000)
    old = _aged_file(cache, "family", "a1", age=7200)
    keep = _aged_file(cache, "family", "b2", age=3600)

    with caplog.at_level(logging.INFO, logger="frameflow.derivatives.display"):
        cache.evict_library("family", keep=keep)

    assert not old.exists()
    lines = [record.getMessage() for record in caplog.records]
    assert any("display cache evict library=family removed=1" in line for line in lines)
    assert not any("a1a1" in line or "synthetic" in line for line in lines)


# --- remove_library (RM7b) --------------------------------------------------------------


def _library_folder(cache: DisplayImageCache, library_id: str) -> Path:
    shard = cache._directory / library_id / "ab"
    shard.mkdir(parents=True)
    (shard / "x.jpg").write_bytes(b"synthetic")
    return cache._directory / library_id


def test_remove_library_deletes_the_whole_folder_and_is_idempotent(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, 1920)
    folder = _library_folder(cache, "family")
    other = _library_folder(cache, "other")

    assert cache.remove_library("family") is True
    assert cache.remove_library("family") is False  # already gone

    assert not folder.exists()
    assert other.exists()


def test_remove_library_never_touches_the_default_library(tmp_path: Path) -> None:
    cache = DisplayImageCache(tmp_path, 1920)
    folder = _library_folder(cache, "default")

    assert cache.remove_library("default") is False

    assert folder.exists()


def test_remove_library_logs_and_survives_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cache = DisplayImageCache(tmp_path, 1920)
    folder = _library_folder(cache, "family")

    def broken(path: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr("frameflow.derivatives.display.shutil.rmtree", broken)

    assert cache.remove_library("family") is False

    assert folder.exists()  # the next sweep retries
    assert "library=family" in caplog.text and "PermissionError" in caplog.text
