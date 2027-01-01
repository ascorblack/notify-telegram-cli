"""Pure legacy block helpers. New sends use native rich Markdown or typed blocks."""

from __future__ import annotations

import re
from pathlib import Path

IMAGE_LINE = re.compile(r'^\s*!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+)(?:\s+"[^"]*")?\)\s*$')
HEADING_LINE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<text>.*?)\s*#*\s*$")
BULLET_LINE = re.compile(r"^\s*[-*+]\s+(?P<text>.*)$")
ORDERED_LINE = re.compile(r"^\s*(?P<n>\d+)[.)]\s+(?P<text>.*)$")
QUOTE_LINE = re.compile(r"^\s*>\s?(?P<text>.*)$")
DIVIDER_LINE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
FENCE_LINE = re.compile(r"^\s*(?:```|~~~)\s*(?P<lang>[\w+-]*)\s*$")
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
TABLE_RULE = re.compile(r"^\s*\|(?:\s*:?-{2,}:?\s*\|)+\s*$")

# Inline runs, longest delimiter first so `**` never matches as two `*`.
INLINE_TOKEN = re.compile(
    r"(?P<code>`+)(?P<code_text>.+?)(?P=code)"
    r"|(?P<bold>\*\*|__)(?P<bold_text>.+?)(?P=bold)"
    r"|(?P<strike>~~)(?P<strike_text>.+?)(?P=strike)"
    r"|(?<![\w*])(?P<ital>[*_])(?P<ital_text>[^\s].*?)(?P=ital)(?![\w*])"
    r'|\[(?P<link_text>[^\]]*)\]\((?P<link_url>[^)\s]+)(?:\s+"[^"]*")?\)',
    re.DOTALL,
)


# Telegram auto-links a bare token whose last label is a registered TLD -- it
# links `файл.py`, because `.py` is Paraguay, but leaves `3.10.8` and
# `some.thing` alone. Shipping the full IANA list to reproduce that exactly is
# not worth it, so this covers schemes, `www.`, and the common TLDs; anything
# rarer should be written as an explicit [text](url) link.
BARE_URL = re.compile(
    r"(?<![\w@/.])("
    r"(?:https?://|www\.)[^\s<>()\[\]]+"
    r"|[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|ru|io|dev|ai|app|co|edu|gov|info|me"
    r"|xyz|tech|site|online|cloud|sh|so|to|tv|us|uk|de|fr|nl|eu|com\.ru)"
    r"(?:/[^\s<>()\[\]]*)?"
    r")(?<![.,;:!?])",
    re.IGNORECASE,
)


def _autolink(chunk: str) -> list[object]:
    """Plain prose -> that prose with bare URLs promoted to url entities."""
    out: list[object] = []
    pos = 0
    for m in BARE_URL.finditer(chunk):
        if m.start() > pos:
            out.append(chunk[pos : m.start()])
        out.append({"type": "url", "text": m.group(1), "url": m.group(1)})
        pos = m.end()
    if pos < len(chunk):
        out.append(chunk[pos:])
    return out


def compile_inline(text: str) -> object:
    """Markdown inline runs -> Telegram's `text` value.

    Telegram stores unstyled prose as a bare string and a lone run as the entity
    object itself, reserving the list form for genuinely mixed content. This
    mirrors that, so output is identical to what its own Markdown parser writes.
    """
    parts: list[object] = []
    pos = 0
    for m in INLINE_TOKEN.finditer(text):
        if m.start() > pos:
            parts.extend(_autolink(text[pos : m.start()]))
        if m.group("code") is not None:
            parts.append({"type": "code", "text": m.group("code_text")})
        elif m.group("bold") is not None:
            parts.append({"type": "bold", "text": m.group("bold_text")})
        elif m.group("strike") is not None:
            parts.append({"type": "strikethrough", "text": m.group("strike_text")})
        elif m.group("ital") is not None:
            parts.append({"type": "italic", "text": m.group("ital_text")})
        else:
            parts.append({"type": "url", "text": m.group("link_text"), "url": m.group("link_url")})
        pos = m.end()
    if pos < len(text):
        parts.extend(_autolink(text[pos:]))
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return parts


def _nested_inline(parts: list[object]) -> object:
    """Bold inside a run is not recursed into; entity text stays flat."""
    return parts[0] if len(parts) == 1 and isinstance(parts[0], str) else parts


def compile_markdown_blocks(text: str) -> list[dict[str, object]]:
    """Markdown -> Telegram rich blocks, matching what its own parser produces."""
    lines = text.splitlines()
    blocks: list[dict[str, object]] = []
    para: list[str] = []
    i = 0

    def flush_para() -> None:
        body = " ".join(s.strip() for s in para if s.strip())
        para.clear()
        if body:
            blocks.append({"type": "paragraph", "text": compile_inline(body)})

    def list_item(raw: str) -> list[dict[str, object]]:
        return [{"type": "paragraph", "text": compile_inline(raw.strip())}]

    while i < len(lines):
        line = lines[i]

        if not line.strip():
            flush_para()
            i += 1
            continue

        fence = FENCE_LINE.match(line)
        if fence:
            flush_para()
            body: list[str] = []
            i += 1
            while i < len(lines) and not FENCE_LINE.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1
            block: dict[str, object] = {"type": "pre", "text": "\n".join(body).strip("\n")}
            if fence.group("lang"):
                block["language"] = fence.group("lang")
            blocks.append(block)
            continue

        if DIVIDER_LINE.match(line):
            flush_para()
            blocks.append({"type": "divider"})
            i += 1
            continue

        heading = HEADING_LINE.match(line)
        if heading:
            flush_para()
            blocks.append(
                {
                    "type": "heading",
                    "text": compile_inline(heading.group("text")),
                    "size": len(heading.group("hashes")),
                }
            )
            i += 1
            continue

        if TABLE_ROW.match(line):
            flush_para()
            rows: list[str] = []
            while i < len(lines) and TABLE_ROW.match(lines[i]):
                rows.append(lines[i])
                i += 1
            blocks.append(_compile_table(rows))
            continue

        if QUOTE_LINE.match(line):
            flush_para()
            quoted: list[str] = []
            while i < len(lines) and (QUOTE_LINE.match(lines[i]) or (quoted and lines[i].strip())):
                hit = QUOTE_LINE.match(lines[i])
                quoted.append(hit.group("text") if hit else lines[i])
                i += 1
            blocks.append({"type": "blockquote", "blocks": compile_markdown_blocks("\n".join(quoted))})
            continue

        if BULLET_LINE.match(line) or ORDERED_LINE.match(line):
            flush_para()
            items: list[dict[str, object]] = []
            while i < len(lines):
                bullet = BULLET_LINE.match(lines[i])
                ordered = ORDERED_LINE.match(lines[i])
                if bullet:
                    items.append({"label": "•", "blocks": list_item(bullet.group("text"))})
                elif ordered:
                    n = int(ordered.group("n"))
                    items.append(
                        {
                            "label": f"{n}.",
                            "blocks": list_item(ordered.group("text")),
                            "type": "1",
                            "value": n,
                        }
                    )
                else:
                    break
                i += 1
            blocks.append({"type": "list", "items": items})
            continue

        para.append(line)
        i += 1

    flush_para()
    return blocks


def _compile_table(rows: list[str]) -> dict[str, object]:
    def cells_of(row: str) -> list[str]:
        return [c.strip() for c in row.strip().strip("|").split("|")]

    body = [r for r in rows if not TABLE_RULE.match(r)]
    has_header = len(body) < len(rows)
    cells: list[list[dict[str, object]]] = []
    for index, row in enumerate(body):
        header = has_header and index == 0
        cells.append(
            [
                {
                    "text": compile_inline(value),
                    **({"is_header": True} if header else {}),
                    "align": "center" if header else "left",
                    "valign": "middle",
                }
                for value in cells_of(row)
            ]
        )
    return {"type": "table", "cells": cells, "is_bordered": True, "is_striped": True}


def _is_remote(src: str) -> bool:
    return src.startswith(("http://", "https://"))


def split_markdown_into_rich_blocks(
    text: str,
    *,
    declared: tuple[str, ...] = (),
) -> tuple[list[dict[str, object]], dict[str, Path]]:
    """Markdown -> (rich blocks, files to upload keyed by their attach name).

    Image lines become photo blocks in place; a run of them with no prose between
    becomes one collage. Everything else stays Markdown and keeps Telegram's
    native rendering of tables, headings and lists.
    """
    blocks: list[dict[str, object]] = []
    uploads: dict[str, Path] = {}
    prose: list[str] = []
    pending: list[tuple[str, str]] = []

    def flush_prose() -> None:
        body = "\n".join(prose).strip()
        prose.clear()
        if body:
            blocks.extend(compile_markdown_blocks(body))

    def media_for(src: str) -> dict[str, str]:
        if _is_remote(src):
            return {"type": "photo", "media": src}
        if src not in declared:
            raise ValueError("Images must be explicitly declared.")
        path = Path(src)
        key = f"img{len(uploads)}"
        uploads[key] = path
        return {"type": "photo", "media": f"attach://{key}"}

    def flush_images() -> None:
        if not pending:
            return
        if len(pending) == 1:
            alt, src = pending[0]
            photo: dict[str, object] = {"type": "photo", "photo": media_for(src)}
            if alt.strip():
                photo["caption"] = {"text": compile_inline(alt.strip())}
            blocks.append(photo)
        else:
            # A collage is a CONTAINER of photo blocks, not a list of media --
            # `photos` parses and then renders nothing, which the API reports
            # only as RICH_MESSAGE_EMPTY.
            blocks.append(
                {
                    "type": "collage",
                    "blocks": [
                        {
                            "type": "photo",
                            "photo": media_for(src),
                            **({"caption": {"text": compile_inline(alt)}} if alt else {}),
                        }
                        for alt, src in pending
                    ],
                }
            )
        pending.clear()

    fence = None
    for line in text.splitlines():
        if marker := re.match(r"^\s*(`{3,}|~{3,})", line):
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence):
                fence = None
        hit = None if fence else IMAGE_LINE.match(line)
        if hit:
            flush_prose()
            pending.append((hit.group("alt"), hit.group("src")))
            continue
        if pending and line.strip():
            flush_images()
        if not pending:
            prose.append(line)
    flush_images()
    flush_prose()
    return blocks, uploads


def count_empty_blocks(blocks: object) -> int:
    """Blocks Telegram stored with no text at all, counted recursively.

    A photo or divider carries no text by nature and is never counted; a
    paragraph, heading or table cell that came back blank means its content was
    silently discarded on the way in.
    """
    if not isinstance(blocks, list):
        return 0
    empty = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in {"photo", "divider", "collage", "video", "animation"}:
            empty += count_empty_blocks(block.get("blocks"))
            continue
        if kind in {"blockquote", "list"}:
            empty += count_empty_blocks(block.get("blocks"))
            for item in block.get("items") or []:
                if isinstance(item, dict):
                    empty += count_empty_blocks(item.get("blocks"))
            continue
        if kind == "table":
            cells = [c for row in block.get("cells") or [] for c in row]
            if cells and all(not (c or {}).get("text") for c in cells):
                empty += 1
            continue
        if not block.get("text"):
            empty += 1
    return empty
