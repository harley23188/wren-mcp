"""Merchant row policies configured by table in a trusted MySQL profile."""

from sqlglot import exp


def merchant_columns(profile: dict) -> dict[str, str] | None:
    if "merchant_scope" not in profile:
        return None
    scope = profile["merchant_scope"]
    if not isinstance(scope, dict) or set(scope) != {"models"}:
        raise ValueError("merchant_scope must contain a models mapping.")
    models = scope["models"]
    if (
        not isinstance(models, dict)
        or not models
        or not all(
            isinstance(value, str) and value.strip() and "\0" not in value
            for pair in models.items()
            for value in pair
        )
    ):
        raise ValueError("merchant_scope.models must map table names to column names.")
    return models


def merchant_condition(column: str) -> str:
    # Preserve the legacy spelling; quote configurable names as single identifiers.
    field = (
        column
        if column == "merchant_id"
        else exp.to_identifier(column, quoted=True).sql(dialect="mysql")
    )
    return (
        f"{field} = @one_id AND CHAR_LENGTH({field}) = CHAR_LENGTH(@one_id) "
        f"AND CHAR_LENGTH(REPLACE({field}, @one_id, '')) = 0"
    )
