"""Independent CommonMark text oracle for variable live LLM responses."""
from html.parser import HTMLParser

from win07_oracle import require


class TextCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def assert_rendered_text(source, actual):
    # Use a separate CommonMark implementation, never the application's React
    # renderer. Raw HTML remains literal text; no generated HTML is executed.
    from markdown_it import MarkdownIt

    collector = TextCollector()
    collector.feed(MarkdownIt("commonmark", {"html": False}).render(source))
    expected = " ".join("".join(collector.parts).split())
    require(bool(expected) and isinstance(actual, str) and " ".join(actual.split()) == expected,
            "rendered text differs from Council response")


def deanonymize(source, labels):
    for label, row in labels.items():
        source = source.replace(label, "**" + row["model"].split("/", 1)[1] + "**")
    return source
