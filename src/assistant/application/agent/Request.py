"""Separate answer instructions from the user's database query."""
import re


QUOTES = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"\r\n]*"')
OUTPUT_INSTRUCTION = re.compile(
    r"(?:^|[.!?。！？;；,，]\s*)(?:"
    r"(?:please\s+)?(?:answer|respond|reply)\s+(?:(?:briefly|concisely)\s+)?in\s+(?:both\s+)?[A-Za-z]+(?:\s+and\s+(?!include\b)[A-Za-z]+)?"
    r"(?:\s+(?:briefly|concisely))?(?:\s+and\s+include\s+(?:the\s+)?source\s+links?)?"
    r"|(?:please\s+)?(?:list|show)\s+only\s+(?:experiment\s+)?IDs?\s+and\s+names?"
    r"|(?:please\s+)?(?:answer|respond|reply)\s+(?:briefly|concisely)"
    r"|(?:please\s+)?include\s+(?:the\s+)?source\s+links?"
    r"|(?:请)?只列(?:出)?(?:实验)?(?:编号|ID)(?:和|及|与)名称"
    r"|请?(?:简短|简要)(?:回答|回复)"
    r"|请?(?:用|以)(?:[\u4e00-\u9fff]{2,12}?)(?:简短|简要)?(?:回答|回复)(?:[，,]?(?:并)?附上来源链接)?"
    r")(?=$|[.!?。！？;；,，])",
    re.I,
)


def query_text(message: str) -> str:
    continuation = re.search(r'[,，]\s*(?:(?:page|segment)\s+[1-9][0-9]*|第\s*[1-9][0-9]*\s*[页段])\s*[.!?。！？]*$', message, re.I)
    suffix = message[continuation.start():] if continuation else ''
    message = message[:continuation.start()] if continuation else message
    masked = QUOTES.sub(lambda m: ' ' * len(m[0]), message)
    result = message
    for match in reversed(list(OUTPUT_INSTRUCTION.finditer(masked))):
        result = result[:match.start()] + result[match.end():]
    return result.strip(' \t\r\n.!?。！？;；,，') + suffix
