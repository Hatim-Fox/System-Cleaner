"""Tests for core/media_cleaner.py duplicate hashing, pHash/dHash similarity, and consolidation."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.media_cleaner import (
    calculate_recoverable_space,
    collect_media_files,
    compute_dhash,
    compute_phash,
    consolidate_media,
    find_exact_duplicates,
    find_similar_images,
    hamming_distance,
    load_thumbnail_image,
    trash_media_files,
)


def _create_sample_image(path: Path, color: tuple[int, int, int], with_box: bool = True) -> None:
    img = Image.new("RGB", (128, 128), color)
    if with_box:
        draw = ImageDraw.Draw(img)
        draw.rectangle([24, 24, 96, 96], fill=(240, 240, 240))
        draw.line([10, 10, 118, 118], fill=(20, 20, 20), width=6)
    img.save(path, format="PNG")


def test_exact_duplicates_and_size_prefilter(tmp_path: Path) -> None:
    a = tmp_path / "photo1.png"
    b = tmp_path / "sub" / "photo1_copy.png"
    b.parent.mkdir()
    c = tmp_path / "different.png"
    txt = tmp_path / "notes.txt"

    _create_sample_image(a, (60, 120, 220))
    b.write_bytes(a.read_bytes())
    _create_sample_image(c, (220, 60, 60), with_box=False)
    txt.write_text("hello", encoding="utf-8")

    media_only = collect_media_files(tmp_path, scan_all=False)
    assert len(media_only) == 3
    all_files = collect_media_files(tmp_path, scan_all=True)
    assert len(all_files) == 4

    groups = find_exact_duplicates(media_only)
    assert len(groups) == 1
    assert len(groups[0]) == 2
    assert {Path(f.path).name for f in groups[0]} == {"photo1.png", "photo1_copy.png"}
    assert calculate_recoverable_space(groups) == a.stat().st_size


def test_similar_images_phash_and_dhash_without_external_imagehash(tmp_path: Path) -> None:
    orig = tmp_path / "orig.png"
    resized = tmp_path / "resized.jpg"
    unrelated = tmp_path / "unrelated.png"

    _create_sample_image(orig, (40, 90, 200), with_box=True)
    with Image.open(orig) as img:
        img.resize((96, 96), Image.Resampling.BILINEAR).save(resized, format="JPEG", quality=85)

    # Distinct pattern
    unrel_img = Image.new("RGB", (128, 128), (10, 10, 10))
    draw = ImageDraw.Draw(unrel_img)
    for y in range(0, 128, 16):
        draw.rectangle([0, y, 128, y + 8], fill=(245, 245, 245))
    unrel_img.save(unrelated, format="PNG")

    h1 = compute_phash(str(orig))
    h2 = compute_phash(str(resized))
    h3 = compute_phash(str(unrelated))
    assert h1 is not None and h2 is not None and h3 is not None
    assert hamming_distance(h1, h2) <= 6
    assert hamming_distance(h1, h3) > 10

    dh1 = compute_dhash(str(orig))
    dh2 = compute_dhash(str(resized))
    assert dh1 is not None and dh2 is not None
    assert hamming_distance(dh1, dh2) <= 8

    groups = find_similar_images([str(orig), str(resized), str(unrelated)], threshold=8, hash_type="phash")
    assert len(groups) == 1
    assert {Path(f.path).name for f in groups[0]} == {"orig.png", "resized.jpg"}


def test_consolidate_media_and_thumbnail_and_trash(tmp_path: Path) -> None:
    src = tmp_path / "messy"
    (src / "a").mkdir(parents=True)
    (src / "b").mkdir(parents=True)

    valid1 = src / "a" / "pic.png"
    valid2 = src / "b" / "pic.png"  # collision name
    corrupt = src / "b" / "broken.png"
    _create_sample_image(valid1, (100, 200, 100))
    _create_sample_image(valid2, (200, 100, 100))
    corrupt.write_bytes(b"not-a-valid-png")

    thumb = load_thumbnail_image(str(valid1), max_size=(48, 48))
    assert thumb is not None
    assert max(thumb.size) <= 48

    stats = consolidate_media(src)
    assert stats["moved"] == 2
    assert stats["failed"] == 1
    cleaned_dir = src / "Cleaned_Media"
    assert (cleaned_dir / "pic.png").is_file()
    assert (cleaned_dir / "pic (1).png").is_file()

    with patch("core.media_cleaner.send2trash") as mock_trash:
        deleted, missing, errors = trash_media_files(
            [str(cleaned_dir / "pic.png"), str(tmp_path / "missing.png")]
        )
        assert len(deleted) == 2
        assert missing == ["missing.png"]
        assert errors == []
        mock_trash.assert_called_once_with(str(cleaned_dir / "pic.png"))
