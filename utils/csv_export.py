"""Spreadsheet-safe CSV output for operational reports."""
import csv


def spreadsheet_safe(value):
    if isinstance(value, str) and (
        value.startswith(('\t', '\r', '\n'))
        or value.lstrip().startswith(('=', '+', '-', '@'))
    ):
        return "'" + value
    return value


class SpreadsheetDictWriter(csv.DictWriter):
    def writerow(self, rowdict):
        return super().writerow({
            field: spreadsheet_safe(value) for field, value in rowdict.items()
        })
