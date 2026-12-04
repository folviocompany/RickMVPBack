import csv
from decimal import Decimal
from io import StringIO

from app.extracta.models import DocumentResult


def generate_items_csv(documents: list[dict]) -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(["Código", "Quantidade"])
    for document in documents:
        result = DocumentResult.model_validate(document["result"])
        for order in result.orders:
            for item in order.items:
                writer.writerow([_safe_code(item.product_code_raw), _quantity(item.quantity)])
    return ("\ufeff" + output.getvalue()).encode("utf-8")


def _safe_code(value: str | None) -> str:
    code = (value or "").strip()
    if code.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + code
    return code


def _quantity(value: Decimal | None) -> str:
    if value is None:
        return ""
    formatted = format(value, "f")
    return formatted.rstrip("0").rstrip(".") if "." in formatted else formatted
