from heimdallr import shell, text


def test_clean_removes_escapes_and_applies_progress_bars():
    raw = b"\x1b[31mred\x1b[0m\r\n10%\r20%\r100%\r\n\x1b]0;title\x07done\r\nlong line\rok\x1b[K\r\n"
    assert text.clean(raw) == "red\n100%\ndone\nok\n"


def test_shorten_keeps_both_ends():
    short = text.shorten("a" * 500 + "b" * 500, 300)
    assert short.startswith("a" * 100) and short.endswith("b" * 200)
    assert "700 characters omitted" in short


def test_marks_survive_any_split():
    stream = b"a\x1b]133;C;hd=tok\x07b\x1b]133;D;7;hd=tok\x07c\x1b[1m\x1b]133;D;1;hd=other\x07"
    for size in range(1, len(stream)):
        parser = shell.MarkParser("tok")
        items = []
        for i in range(0, len(stream), size):
            items += parser.feed(stream[i : i + size])
        items.append(parser.flush())
        assert [i for i in items if isinstance(i, tuple)] == [("C", None), ("D", 7)]
        assert b"".join(i for i in items if isinstance(i, bytes)) == (
            b"abc\x1b[1m\x1b]133;D;1;hd=other\x07"
        )
