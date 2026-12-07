from datetime import datetime
import csv
import io


def export_csv(records: list[dict[str, object]]) -> str:
    """Export records with name and date fields to CSV."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["name", "date"])
    for record in records:
        raw_date = str(record.get("date") or "")
        # Bug: fails to handle blank dates before parsing.
        formatted_date = datetime.strptime(raw_date, "%Y-%m-%d").strftime("%Y/%m/%d")
        writer.writerow([record["name"], formatted_date])
    return output.getvalue()
