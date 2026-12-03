"""Project known public nested fields without copying server-private extensions."""
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from assistant.contracts.Failure import Failure


class PublicData(BaseModel):
    model_config = ConfigDict(strict=True)


class Distribution(PublicData):
    values: list[JsonValue]
    densities: list[int]


class Measure(PublicData):
    name: str | None = None
    value: JsonValue = None
    unit: str | None = None
    distribution: Distribution | None = None


class Record(PublicData):
    ID: str | None = None
    name: str | None = None
    measure: Measure | None = None
    value: JsonValue = None
    unit: str | None = None
    sampleID: str | None = None
    contextID: int | str | None = None
    partIDs: list[int | str] | None = None
    environment: list[Measure] | None = None
    methodID: int | str | None = None


class SourceFile(PublicData):
    format: str | None = None
    sha256: str | None = None
    uploadID: str | None = None


class Property(PublicData):
    measure: Measure | None = None
    environment: list[Measure] | None = None
    referenceID: int | None = None
    calibrationID: int | None = None
    measurementID: str | None = None
    measurementIdentityScope: str | None = None
    displayEligible: bool | None = None


def public_field(name: str, value: JsonValue) -> JsonValue:
    if value is None:
        return None
    try:
        schema = {'records': Record, 'sourceFiles': SourceFile, 'globalEnvironment': Measure}.get(name)
        if schema:
            if not isinstance(value, list):
                raise ValueError()
            return [schema.model_validate(item).model_dump(exclude_unset=True) for item in value]
        if name == 'properties':
            if not isinstance(value, dict) or any(not isinstance(rows, list) for rows in value.values()):
                raise ValueError()
            return {key: [Property.model_validate(row).model_dump(exclude_unset=True) for row in rows]
                    for key, rows in value.items()}
        # Feature qualifiers/raw-format metadata are documented public extension fields.
        return value
    except (ValidationError, ValueError):
        raise Failure(502, 'upstream_invalid', 'Public field structure failed validation.') from None
