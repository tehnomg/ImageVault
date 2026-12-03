from PIL import Image, ImageDraw

from core.duplicate_confirmation import confirm_visual_duplicate


def _pattern(size=(640, 480)):
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    for x in range(20, size[0] - 20, 35):
        for y in range(20, size[1] - 20, 35):
            draw.rectangle((x, y, x + 17, y + 17),
                           fill=((x * 3) % 255, (y * 5) % 255, (x + y) % 255))
    draw.ellipse((size[0] // 4, size[1] // 4,
                  size[0] * 3 // 4, size[1] * 3 // 4),
                 outline="black", width=9)
    return image


def test_reencoded_same_frame_is_confirmed(tmp_path):
    original = _pattern()
    a, b = tmp_path / "a.png", tmp_path / "b.jpg"
    original.save(a)
    original.save(b, quality=82)
    result = confirm_visual_duplicate(a, b)
    assert result.confirmed
    assert result.method == "ssim"


def test_small_edge_crop_is_confirmed(tmp_path):
    original = _pattern()
    cropped = original.crop((15, 10, 625, 470))
    a, b = tmp_path / "full.png", tmp_path / "trim.png"
    original.save(a)
    cropped.save(b, quality=90)
    result = confirm_visual_duplicate(a, b, max_crop_fraction=0.10)
    assert result.confirmed
    assert result.overlap_fraction is not None
    assert result.overlap_fraction >= 0.90


def test_quarter_area_crop_is_not_confirmed(tmp_path):
    original = _pattern()
    cropped = original.crop((0, 0, 480, 480))
    a, b = tmp_path / "full.png", tmp_path / "quarter.png"
    original.save(a)
    cropped.save(b)
    result = confirm_visual_duplicate(a, b, max_crop_fraction=0.10)
    assert not result.confirmed
    assert result.overlap_fraction is None or result.overlap_fraction < 0.90


def test_unrelated_images_are_not_confirmed(tmp_path):
    _pattern().save(tmp_path / "a.png")
    Image.new("RGB", (640, 480), "black").save(tmp_path / "b.png")
    result = confirm_visual_duplicate(tmp_path / "a.png", tmp_path / "b.png")
    assert not result.confirmed

def test_resized_same_frame_is_confirmed_by_geometry(tmp_path):
    original = _pattern()
    resized = original.resize((320, 240))
    a, b = tmp_path / "original.png", tmp_path / "resized.png"
    original.save(a)
    resized.save(b)
    result = confirm_visual_duplicate(a, b)
    assert result.confirmed
    assert result.overlap_fraction is not None
    assert result.overlap_fraction >= 0.90


def test_symmetric_quarter_crop_is_not_confirmed(tmp_path):
    original = _pattern()
    cropped = original.crop((80, 60, 560, 420))
    a, b = tmp_path / "full.png", tmp_path / "symmetric-crop.png"
    original.save(a)
    cropped.save(b)
    result = confirm_visual_duplicate(a, b, max_crop_fraction=0.10)
    assert not result.confirmed
    assert result.overlap_fraction is None or result.overlap_fraction < 0.90
