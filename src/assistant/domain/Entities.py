"""Core GPCS entity kinds and public field inventories."""

from typing import Literal

EntityKind = Literal['part', 'experiment', 'method', 'context', 'calibration']
ENTITY_KINDS: tuple[EntityKind, ...] = ('part', 'experiment', 'method', 'context', 'calibration')

TargetKind = Literal['part', 'experiment', 'method', 'context', 'calibration', 'sample']
TARGET_KINDS: tuple[TargetKind, ...] = ('part', 'experiment', 'method', 'context', 'calibration', 'sample')

BASE_OBJECT_FIELDS: tuple[str, ...] = ('ID', 'name')

PUBLIC_OBJECT_FIELDS: dict[EntityKind, tuple[str, ...]] = {
    'part': (
        'relationships',
        'originals',
        'sequenceLength',
        'sequence',
        'features',
        'regions',
        'note',
        'properties',
        'references',
        'startSite',
        'sourceFiles',
        'functionality',
        'strengthSummary',
        'strengthDisplayDefault',
        'insertStart',
        'insertStop',
        'featureCoordinateSystem',
    ),
    'context': (
        'relationships',
        'host',
        'type',
        'unit',
        'references',
    ),
    'experiment': (
        'author',
        'date',
        'references',
        'records',
        'globalEnvironment',
        'methodID',
    ),
    'calibration': (
        'date',
        'author',
        'partIDs',
        'contextIDs',
        'experimentIDs',
    ),
    'method': (
        'author',
        'date',
        'references',
        'operations',
    ),
}


def public_fields_for(kind: str) -> tuple[str, ...]:
    """Return the allowed public object_details field names for an entity kind."""
    return (*BASE_OBJECT_FIELDS, *PUBLIC_OBJECT_FIELDS.get(kind, ()))
