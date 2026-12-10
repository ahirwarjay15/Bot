"""Normalize Markdown-like user text into Telegram HTML without exposing markers."""
import re
from html import escape


def normalize_telegram_text(value: str | None) -> str:
    """Convert supported Markdown to Telegram HTML; leave formatting markers invisible."""
    text = str(value or "")
    # Repair legacy values with any number of literal backslashes before n.
    text = re.sub(r"\\+n", "\n", text)

    code_blocks = []

    def save_code(match):
        code_blocks.append("<pre>" + escape(match.group(1).strip("\n")) + "</pre>")
        return f"\x00CODE{len(code_blocks) - 1}\x00"

    text = re.sub(r"```\s*\n?(.*?)\n?```", save_code, text, flags=re.DOTALL)
    text = re.sub(r"(?m)^> ?", "", text)
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", text, flags=re.DOTALL)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"`([^`\n]+?)`", r"<code>\1</code>", text)
    for i, block in enumerate(code_blocks):
        text = text.replace(f"\x00CODE{i}\x00", block)
    return text


def italicize_unformatted_text(value: str | None) -> str | None:
    """Wrap genuinely unformatted outgoing text in Telegram italic HTML."""
    from html import escape
    import re

    if not isinstance(value, str) or not value.strip():
        return value
    # Do not alter content that already contains Telegram formatting/entities.
    if re.search(
        r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|tg-emoji|a)\b|&(?:amp|lt|gt|quot|#\d+|#x[0-9a-f]+);",
        value,
        flags=re.IGNORECASE,
    ):
        return value
    return f"<i>{escape(value)}</i>"


class PlainTextItalicMiddleware:
    """Italicize plain outgoing Telegram messages while preserving existing formatting."""

    async def __call__(self, make_request, bot, method):
        method_name = method.__class__.__name__
        if method_name in {"SendMessage", "EditMessageText"}:
            field = "text"
        elif method_name in {"SendPhoto", "SendVideo", "SendAnimation", "SendDocument", "SendAudio", "SendVoice"}:
            field = "caption"
        else:
            return await make_request(bot, method)

        value = getattr(method, field, None)
        parse_mode = getattr(method, "parse_mode", None)
        entities = getattr(method, "entities" if field == "text" else "caption_entities", None)
        # Explicit parse modes and entity-formatted messages are intentionally untouched.
        if isinstance(value, str) and (not isinstance(parse_mode, str) or parse_mode.upper() == "HTML") and not entities:
            formatted = italicize_unformatted_text(value)
            if formatted != value:
                setattr(method, field, formatted)
                method.parse_mode = "HTML"
        return await make_request(bot, method)
