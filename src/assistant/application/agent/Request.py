"""Separate answer instructions from the user's database query."""
import re


QUOTES = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"\r\n]*"')
OUTPUT_INSTRUCTION = re.compile(
    r"(?:^|[.!?。！？;；]\s*)(?:"
    r"(?:please\s+)?(?:answer|respond|reply)\s+(?:(?:briefly|concisely)\s+)?in\s+(?:English|Chinese)"
    r"(?:\s+(?:briefly|concisely))?(?:\s+and\s+include\s+(?:the\s+)?source\s+links?)?"
    r"|(?:please\s+)?(?:list|show)\s+only\s+(?:experiment\s+)?IDs?\s+and\s+names?"
    r"|(?:please\s+)?(?:answer|respond|reply)\s+(?:briefly|concisely)"
    r"|(?:please\s+)?include\s+(?:the\s+)?source\s+links?"
    r"|请?(?:用|以)(?:英文|英语|中文|汉语)(?:简短|简要)?(?:回答|回复)(?:[，,]?(?:并)?附上来源链接)?"
    r")(?=$|[.!?。！？;；])",
    re.I,
)


def query_text(message: str) -> str:
    masked = QUOTES.sub(lambda m: ' ' * len(m[0]), message)
    result = message
    for match in reversed(list(OUTPUT_INSTRUCTION.finditer(masked))):
        result = result[:match.start()] + result[match.end():]
    return result.strip(' \t\r\n.!?。！？;；,，')
