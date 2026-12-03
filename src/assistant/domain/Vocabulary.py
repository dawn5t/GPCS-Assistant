"""
Cross-module GPCS query vocabularies shared by planning, validation, and discovery.

Aliases here are used solely to interpret user queries and must never rewrite raw GPCS values.
"""

UNIT_ALIASES: dict[str, tuple[str, ...]] = {
    'C': ('摄氏度', '°C'),
    'h': ('小时',),
    'min': ('分钟',),
}

HOST_GROUP_ALIASES: dict[str, str] = {
    '酵母': 'yeast',
    'yeast': 'yeast',
}

HOST_GROUP_TERMS: dict[str, tuple[str, ...]] = {
    'yeast': ('Saccharomyces', 'yeast', '酵母', 'Pichia', 'Komagataella', 'Schizosaccharomyces'),
}

CONDITION_FIELD_ALIASES: dict[str, str] = {
    '培养基': 'Medium',
}
