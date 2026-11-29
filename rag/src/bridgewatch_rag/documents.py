"""Format detection and text normalization for documentation ingestion."""

import json
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import yaml

FORMATS = {
    "markdown": ("md", "text/markdown"),
    "json": ("json", "application/json"),
    "openapi_json": ("json", "application/json"),
    "yaml": ("yaml", "application/yaml"),
    "openapi_yaml": ("yaml", "application/yaml"),
    "html": ("html", "text/html"),
    "text": ("txt", "text/plain"),
    "rst": ("rst", "text/plain"),
}
EXTENSIONS = {".md": "markdown", ".markdown": "markdown", ".json": "json",
              ".yaml": "yaml", ".yml": "yaml", ".html": "html", ".htm": "html",
              ".txt": "text", ".rst": "rst"}


def source_format(source):
    """An explicit format wins; extensionless legacy sources remain Markdown."""
    if "format" in source:
        return source["format"]
    suffix = PurePosixPath(urlsplit(source["source_uri"]).path).suffix.lower()
    return EXTENSIONS.get(suffix, "markdown" if not suffix else suffix.lstrip("."))


class HTMLText(HTMLParser):
    """Extract visible text without script/style/template contents."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "noscript"}:
            self.hidden.append(tag)
        if not self.hidden and tag in {"p", "div", "br", "li", "pre", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

        if tag == "img" and not self.hidden and (alt := dict(attrs).get("alt")):
            self.parts.extend((" ", alt, " "))
        if not self.hidden and tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag in {"p", "div", "li", "pre", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def structured_sections(value, path="", ancestors=()):
    """Keep small objects intact; subdivide large objects with JSON-pointer paths.

    References remain literal evidence; ingestion never fetches remote $refs.
    YAML aliases may form cycles, which cannot be indexed meaningfully.
    """
    if isinstance(value, (dict, list)):
        if id(value) in ancestors:
            raise ValueError("Recursive YAML aliases are not supported")
        ancestors = (*ancestors, id(value))
        items = value.items() if isinstance(value, dict) else enumerate(value)
        children = list(items)
        # Walk first to validate aliases and preserve all fields in large objects.
        descendants = []
        for key, child in children:
            pointer = str(key).replace("~", "~0").replace("/", "~1")
            descendants.extend(structured_sections(child, f"{path}/{pointer}", ancestors))
        rendered = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        if len(rendered) <= 2400 or not children:
            yield path or "/", rendered
        else:
            yield from descendants
    else:
        yield path or "/", json.dumps(value, ensure_ascii=False, default=str)


def document_sections(text, format):
    if format not in FORMATS:
        raise ValueError(f"Unsupported document format: {format}")
    if format in {"json", "openapi_json", "yaml", "openapi_yaml"}:
        value = json.loads(text) if format in {"json", "openapi_json"} else yaml.safe_load(text)
        yield from structured_sections(value)
    elif format == "html":
        parser = HTMLText()
        parser.feed(text)
        parser.close()
        yield "", "".join(parser.parts).strip()
    else:
        yield "", text
