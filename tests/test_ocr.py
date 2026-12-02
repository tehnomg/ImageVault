from pathlib import Path\nfrom subprocess import CompletedProcess\n\nfrom PIL import Image\n\nfrom core.ocr import parse_tsv, recognize_image


def test_parse_tesseract_tsv_groups_words_into_lines_and_normalizes_confidence():
    data = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t90\tHello\n"
        "5\t1\t1\t1\t1\t2\t12\t0\t10\t10\t80\tworld\n"
        "5\t1\t1\t1\t2\t1\t0\t20\t10\t10\t100\tStrata\n"
        "5\t1\t1\t1\t2\t2\t12\t20\t10\t10\t-1\t\n"
    )
    result = parse_tsv(data)
    assert result.text == "Hello world\nStrata"
    assert result.words == 3
    assert result.confidence == 0.9


def test_parse_empty_tesseract_result():
    data = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "1\t1\t0\t0\t0\t0\t0\t0\t0\t0\t-1\t\n"
    )
    result = parse_tsv(data)
    assert result.text == ""
    assert result.words == 0
    assert result.confidence is None


def test_recognize_image_uses_oriented_temporary_png_and_cleans_it(tmp_path, monkeypatch):
    source = tmp_path / "source.jpg"
    image = Image.new("RGB", (40, 20), "white")
    exif = Image.Exif()
    exif[274] = 6
    image.save(source, exif=exif)
    seen = []

    tsv = (
        "level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\tleft\\ttop\\twidth\\theight\\tconf\\ttext\\n"
        "5\\t1\\t1\\t1\\t1\\t1\\t0\\t0\\t10\\t10\\t95\\tHello\\n"
    )

    def fake_run(command, **kwargs):
        temp_path = Path(command[1])
        seen.append(temp_path)
        assert temp_path.exists()
        with Image.open(temp_path) as normalized:
            assert normalized.format == "PNG"
            assert normalized.size == (20, 40)
        return CompletedProcess(command, 0, stdout=tsv, stderr="")

    monkeypatch.setattr("core.ocr.subprocess.run", fake_run)
    result = recognize_image(
        source, executable="tesseract-test", languages="eng", timeout_seconds=5
    )
    assert result.text == "Hello"
    assert result.confidence == 0.95
    assert len(seen) == 1
    assert not seen[0].exists()
    assert source.exists()
