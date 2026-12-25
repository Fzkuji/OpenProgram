"""Why a document was not read, or not completely, in the reader's language.

The index keeps the reason in English, as :mod:`.reading`, :mod:`.pictures`
and :mod:`.updating` write it, because another person may read the collection
later. The route of the Knowledge page adds the Chinese as the answer is sent.
"""
from __future__ import annotations

import re

from openprogram.host._platform.language import current

#: The English reason, and the Chinese one: ``{1}`` is what a group found, ``{kind}`` the word for a file or a
#: folder in the first, ``{r1}`` why pictures give no text.
_ZH = (
    (r"^the (file|folder) is not there; it was moved or deleted, or its drive is not connected$",
     "找不到此{kind}：它已被移动或删除，或所在的磁盘没有连接"),
    (r"^the system refuses to open (it|the file|the folder)$",
     "系统拒绝打开"),
    (r"^it holds no text$",
     "没有文字内容"),
    (r"^only its first (\d+) passages are searched$",
     "只搜索前 {1} 个段落"),
    (r"^the folder is empty; its drive may not be connected\. Update takes its documents out$",
     "文件夹是空的，所在的磁盘可能没有连接。点击“更新”会移除其中的文档"),
    (r"^(\d+) of its (\d+) pages are pictures without text: (.*)$",
     "{2} 页中有 {1} 页是没有文字的图片：{r3}"),
    (r"^the text in (\d+) of its (\d+) pictures is not searched: (.*)$",
     "{2} 张图片中有 {1} 张的文字不会被搜索：{r3}"),
    (r"^it is a picture: (.*)$",
     "这是图片：{r1}"),
    (r"^it is no picture, or it is damaged$",
     "不是图片，或文件已损坏"),
    (r"^it is not an Office file, or it is damaged$",
     "不是 Office 文件，或文件已损坏"),
    (r"^its XML is damaged",
     "文件内部的 XML 已损坏"),
    (r"^it is larger than (\d+) MiB$",
     "大于 {1} MiB"),
    (r"^its part .* is larger than (\d+) MiB$",
     "文件内有一部分大于 {1} MiB"),
    (r"^it (is a ZIP archive without|has no) (a )?(document|presentation|workbook)",
     "文件中没有文档、演示文稿或工作簿内容"),
    (r"^it has no sheet with cells$",
     "工作簿中没有包含单元格的工作表"),
    (r"^it has ([\d,]+) files; the first ([\d,]+) are read$",
     "共有 {1} 个文件，只读取前 {2} 个"),
    (r"^it is larger than (\d+) MB$",
     "大于 {1} MB"),
    (r"^it is a text larger than (\d+) MB$",
     "文本大于 {1} MB"),
    (r"^it is not a kind of file whose text can be read$",
     "无法读取此类文件的文字"),
    (r"^it is not a PDF file, or it is damaged",
     "不是 PDF 文件，或文件已损坏"),
    (r"^its content is in the cloud only; ",
     "内容只在云端：请先打开一次，或将文件夹保留在此电脑上"),
    (r"^reading it ended the reader twice: ",
     "读取它两次导致读取进程结束：文件已损坏，或需要超过 2 GB 内存"),
    (r"^the server does not answer in time$",
     "服务器没有及时响应"),
    (r"^the server answers (.+)$",
     "服务器返回 {1}"),
    (r"^the server cannot be reached",
     "无法连接服务器"),
    (r"^the page holds no text",
     "网页没有文字内容，可能由浏览器中的脚本生成"),
    (r"^the address may not be fetched",
     "不允许访问此地址"),
    (r"(?i)password",
     "文件有密码保护"),
    (r"LibreOffice",
     "此格式需要电脑上装有 LibreOffice 或 Microsoft Office 才能读取"),
    (r"^it is not an EPUB book, or it is damaged$",
     "不是 EPUB 电子书，或文件已损坏"),
    (r"^it is a PDF larger than 5 MB; ",
     "网上的 PDF 大于 5 MB：请下载后以文件添加"),
    (r"^it is no page with text \((.*)\)$",
     "不是含文字的网页（{1}）"),
    (r"^it was deleted while the collection was updated$",
     "更新期间文件被删除"),
    (r"^it cannot be read \((.*)\)$",
     "无法读取（{1}）"),
    (r"^the (file|folder) cannot be reached \((.*)\)$",
     "无法访问此{kind}（{2}）"),
)
#: Why an update ended (``operations/knowledge_updates.py``).
_ENDED_ZH = {
    "The reading process ended several times. The log says more.": "读取进程多次意外结束，日志中有更多信息。",
    "OpenProgram stopped before the update was finished.": "OpenProgram 在更新完成前停止了。",
    "The disk is full.": "磁盘已满。",
}
_PICTURES_ZH = (
    ("Windows has no", "Windows 没有其语言的文字识别组件，请在 Windows 设置中添加带文字识别的语言"),
    ("the text recognition of macOS", "无法使用 macOS 的文字识别"),
    ("text recognition needs tesseract", "文字识别需要 tesseract，此电脑没有安装"),
    ("they are stored", "图片的存储格式无法解码"),
)


def _pictures(reason: str) -> str:
    most = re.match(r"the text of (\d+) (pages|pictures)", reason)
    if most:
        return f"最多识别 {most[1]} {'页' if most[2] == 'pages' else '张图片'}的文字"
    return next((zh for begins, zh in _PICTURES_ZH if reason.startswith(begins)), reason)


def in_chinese(reason: str) -> str:
    """``reason`` in Chinese; one that is not known stays as it is."""
    if reason in _ENDED_ZH:
        return _ENDED_ZH[reason]
    for pattern, zh in _ZH:
        found = re.search(pattern, reason)
        if found is None:
            continue
        groups = [part or "" for part in found.groups()]
        words = {str(at): part for at, part in enumerate(groups, 1)}
        words |= {f"r{at}": _pictures(part) for at, part in enumerate(groups, 1)}
        words["kind"] = "文件" if groups[:1] == ["file"] else "文件夹"
        return re.sub(r"\{(\w+)\}", lambda place, words=words: words[place[1]], zh)
    return reason


def reason_text(reason: str) -> str:
    """``reason`` in the reader's language."""
    return in_chinese(reason) if current() == "zh" else reason


__all__ = ["in_chinese", "reason_text"]
