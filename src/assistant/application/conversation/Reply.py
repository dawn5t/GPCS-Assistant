"""Per-request reply preferences."""
import re
from dataclasses import dataclass
from typing import Literal

from assistant.application.agent.Request import QUOTES, OUTPUT_INSTRUCTION
from assistant.i18n.Catalog import Language, text

ResponseStyle = Literal['default', 'brief', 'ids_names']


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


class QueryError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(text('zh', code))
