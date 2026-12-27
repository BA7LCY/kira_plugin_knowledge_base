"""EPUB parser regression tests ported from AstrBot."""
from kira_plugin_knowledge_base.engine.knowledge_base.parsers.epub_parser import (
    _is_internal,
    _strip_links,
)


def test_epub_preserves_external_links_while_stripping_internal_ones():
    assert _is_internal("#backup")
    assert _is_internal("text00000.html#filepos0000045863")
    assert not _is_internal("https://example.com/guide.html")
    assert not _is_internal("//example.com/reference.xhtml#note-1")

    text = (
        "[External guide](https://example.com/guide.html) "
        "[External reference](//example.com/reference.xhtml#note-1) "
        "[Local](chapter.html) [Backup](#backup)"
    )
    result = _strip_links(text)
    assert "[External guide](https://example.com/guide.html)" in result
    assert "[External reference](//example.com/reference.xhtml#note-1)" in result
    assert "Local" in result
    assert "chapter.html" not in result
    assert "Backup" in result
