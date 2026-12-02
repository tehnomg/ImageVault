from core.ocr import parse_tsv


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
