"""Web pages as text: their encoding, and their HTML as Markdown."""
import pytest

from openprogram.programs.tools.web._page_text import page_markdown, page_source

CHINESE = "关于做好学校放假安排的通知。各学院，各部门：根据国务院办公厅通知精神，现将有关事项通知如下，请遵照执行。"


@pytest.mark.parametrize("text, encoding", [
    (CHINESE, "gbk"),
    ("關於學校放假安排的通知，各學院各部門請依照規定辦理，並於下週一前回報負責單位。", "big5"),
    ("お知らせ：来週の月曜日は休みになります。詳しくはこちらをご覧ください。", "cp932"),
    ("お知らせ：来週の月曜日は休みになります。詳しくはこちらをご覧ください。", "euc_jp"),
    ("안녕하세요. 이번 주 월요일은 휴일입니다. 자세한 내용은 아래를 확인하십시오.", "euc_kr"),
    ("Le café est fermé à Noël, déjà réservé pour l'été.", "cp1252"),
    (CHINESE, "utf-8"),
])
@pytest.mark.parametrize("server", ["text/html", "text/html; charset=iso-8859-1", "text/html; charset=utf-8"])
def test_a_page_that_names_no_encoding_is_read_in_its_own(text, encoding, server):
    assert page_source(f"<p>{text}</p>".encode(encoding), server) == (f"<p>{text}</p>", True)


def test_a_declared_encoding_holds_with_a_damaged_byte():
    # 镕 is in GBK and not in GB 2312, which such pages declare.
    page = f'<meta charset="gb2312"><p>朱镕基 {CHINESE}'.encode("gbk") + b"\xff"
    text, known = page_source(page, "text/html")
    assert known and "朱镕基" in text and CHINESE in text


def test_a_page_that_is_not_the_utf_8_it_declares_is_read_in_its_own():
    page = f'<meta charset="utf-8"><p>{CHINESE}'
    assert page_source(page.encode("gbk"), "text/html") == (page, True)


def test_an_encoding_that_cannot_be_told_is_said():
    assert page_source("Уважаемые коллеги, сообщаем вам".encode("cp1251"), "text/html")[1] is False


PAGE = """<html><head><title>API &amp; more</title><style>p {}</style><body>
<nav><a href="/menu">Menu</a></nav><div role="navigation"><nav><div>Menu</div>Menu</nav>Menu</div>
<h1>The API <a class="headerlink" href="#api">¶</a></h1>
<p>Call <a href="ref/run.html">the
  <b>run</b></a> with <code>x=1</code>.</p>
<ul><li><code>one</code><li><p>two</p><ol><li>inner</li></ol></li></ul>
<pre><code>def run():
    # not a heading
    return 1
</code></pre>
<table><tr><th>name</th><th>unit</th><th>size</th></tr><tr><td>a</td><td></td><td>2</td></tr></table>
<button>Copy</button><footer>About us</footer></body></html>"""


def test_a_page_keeps_headings_lists_links_code_and_cells_and_loses_navigation():
    assert page_markdown(PAGE, base="https://e.org/docs/index.html", links=True) == ("API & more", """# The API

Call [the run](https://e.org/docs/ref/run.html) with `x=1`.

- `one`
- two

  1. inner

```
def run():
    # not a heading
    return 1
```

name | unit | size
a | | 2""")
    plain = page_markdown(PAGE, markdown=False)[1]
    assert plain.startswith("The API ¶\n\nCall the run with x=1.\n\none\n") and "`" not in plain and "Menu" not in plain


def test_the_main_part_of_a_page_is_the_page():
    body = "The text of the article. " * 20
    page = f"<head><title>T</title><body><div>Sign in</div><main><h1>Article</h1><p>{body}</p></main><div>Related</div>"
    assert page_markdown(page)[1] == f"# Article\n\n{body.strip()}"
    # One of navigation alone is still read, and so is one whose head has no end.
    assert page_markdown("<nav><a href=/a>Index</a></nav>") == ("", "Index")


def test_long_runs_of_blanks_take_no_time():
    # A search for blanks before a line end would take minutes for each, and hold up every other thread.
    page = f"<pre>a{' ' * 400_000}b{chr(10) * 400_000}c</pre>"
    assert page_markdown(page)[1].endswith("b" + "\n" * 400_000 + "c\n```")
