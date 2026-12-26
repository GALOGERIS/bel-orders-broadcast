import re

# UTRONIX PULSE visual identity: Telegram Premium Custom Emoji.
EMOJI = {
    "📲": "6208727830298106966",
    "✈️": "6210520695676346836",
    "💎": "6208481732967014311",
    "🔥": "6208724626252504773",
    "👋": "6208548004312391573",
    "⚙️": "6208732198279847906",
    "🔎": "6208401661891714862",
    "🤝": "6208265077636734644",
    "💍": "6208524918863175161",
    "💼": "6208637408351625817",
    "🔗": "6208647784992611670",
    "⚡️": "6208407026305867226",
    "⚡": "6208457380502446688",
    "❓": "6208759007465709014",
    "📢": "6208463367686856292",
    "🖤": "6208212399862850109",
    "⭐": "6208304075939782420",
    "🌐": "6208229704286084834",
    "🔊": "5375410054960795477",
    "💬": "5296258510684712098",
    "❗️": "5258382581375723416",
    "🖼": "5296541196842200155",
    "➕": "5343584360182349563",
    "⏳": "5296482716567495148",
    "💠": "5307554373457440075",
}

_PROTECTED = re.compile(r"(<tg-emoji\b[^>]*>.*?</tg-emoji>|<[^>]+>)", re.I | re.S)
_EMOJI_RE = re.compile("|".join(re.escape(x) for x in sorted(EMOJI, key=len, reverse=True)))

def stylize_text(value: str | None) -> str | None:
    if not value:
        return value
    text = value
    parts = _PROTECTED.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = _EMOJI_RE.sub(
            lambda match: f'<tg-emoji emoji-id="{EMOJI[match.group(0)]}">{match.group(0)}</tg-emoji>',
            parts[i],
        )
    return "".join(parts)

class PresentationMiddleware:
    """Applies the bot's visual identity to all outgoing text and captions."""

    async def __call__(self, make_request, bot, method):
        method_name = method.__class__.__name__
        if method_name in {"SendMessage", "EditMessageText"} and getattr(method, "text", None):
            method = method.model_copy(update={"text": stylize_text(method.text)})
        elif method_name in {"SendPhoto", "SendVideo", "SendAnimation", "SendDocument", "SendAudio", "SendVoice"} and getattr(method, "caption", None):
            method = method.model_copy(update={"caption": stylize_text(method.caption)})
        return await make_request(bot, method)
