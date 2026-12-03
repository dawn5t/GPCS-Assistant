"""Per-request reply preferences."""
import re
from dataclasses import dataclass
from typing import Literal

from assistant.i18n.Catalog import Language

ResponseStyle = Literal['default', 'brief', 'ids_names']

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


@dataclass(frozen=True)
class ReplyOptions:
    language: Language = 'zh'
    style: ResponseStyle = 'default'
    methodContent: Literal['registration', 'steps'] = 'registration'
    clarification: Literal['language_conflict', 'language_unsupported'] | None = None


def reply_options(message: str, locale: Language | None = None) -> ReplyOptions:
    masked = QUOTES.sub(lambda match: ' ' * len(match[0]), message)
    masked = re.sub(r'[,，]\s*(?:(?:page|segment)\s+[1-9][0-9]*|第\s*[1-9][0-9]*\s*[页段])\s*[.!?。！？]*$', '', masked, flags=re.I)
    instructions = ' '.join(match[0] for match in OUTPUT_INSTRUCTION.finditer(masked))
    languages: set[Language] = set()
    unsupported = False
    for match in re.finditer(r'\bin\s+(?:both\s+)?([A-Za-z]+(?:\s+and\s+(?!include\b)[A-Za-z]+)?)|(?:用|以)([\u4e00-\u9fff]+?)(?:简短|简要)?(?:回答|回复)', instructions, re.I):
        words = re.split(r'\s+and\s+|和|与|及|、', match[1] or match[2], flags=re.I)
        for word in words:
            if word.casefold() in ('english', '英文', '英语'):
                languages.add('en')
            elif word.casefold() in ('chinese', '中文', '汉语'):
                languages.add('zh')
            else:
                unsupported = True
    fallback = locale or ('zh' if re.search(r'[\u4e00-\u9fff]', masked) else 'en' if re.search(r'[A-Za-z]', masked) else 'zh')
    clarification = 'language_unsupported' if unsupported else 'language_conflict' if len(languages) > 1 else None
    language = next(iter(languages)) if len(languages) == 1 and not clarification else fallback
    style = 'ids_names' if re.search(r'IDs?\s+and\s+names?|只列.*(?:编号|名称)', instructions, re.I) else 'brief' if re.search(r'briefly|concisely|简短|简要', instructions, re.I) else 'default'
    content = 'steps' if re.search(r'\bsteps?\b|步骤', masked, re.I) else 'registration'
    return ReplyOptions(language, style, content, clarification)
