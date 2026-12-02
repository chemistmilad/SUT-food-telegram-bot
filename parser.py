"""
parser.py

Parsing of the reservation page: does next week's lunch grid contain food?

The page nests the food grid inside outer layout tables, so the helpers below
walk every table and identify the lunch (ناهار) column before inspecting the
day cells.
"""

from bs4 import BeautifulSoup


# Weekday names as they appear at the start of each day cell. The cells also
# contain the date (e.g. "شنبه 1405/09/07"), so matching is prefix-based.
WEEKDAYS = (
    "شنبه",
    "یکشنبه",
    "دوشنبه",
    "سه شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "پنج شنبه",
    "جمعه",
)

LUNCH_LABEL = "ناهار"

# Normalize Persian/Arabic variants and invisible characters so that labels
# coming from the server compare reliably.
_TEXT_TRANSLATION = str.maketrans({
    "\u064a": "\u06cc",  # Arabic yeh -> Persian yeh
    "\u0643": "\u06a9",  # Arabic kaf -> Persian kaf
    "\u200c": " ",       # zero-width non-joiner -> space
    "\u200e": "",        # left-to-right mark
    "\u200f": "",        # right-to-left mark
    "\u0640": "",        # tatweel
})


def _normalize_text(value):
    """Collapse whitespace and unify Persian/Arabic characters."""
    return " ".join(value.translate(_TEXT_TRANSLATION).split())


def _is_weekday_cell(text):
    """Return True when a day cell starts with a known weekday name."""
    normalized = _normalize_text(text)
    return any(normalized.startswith(day) for day in WEEKDAYS)


def _find_lunch_column(soup):
    """
    Locate the table and column index that hold the lunch (ناهار) cells.

    The reservation page nests the food grid inside outer layout tables, so
    every table is inspected. A header cell is accepted when its normalized
    text is exactly "ناهار" or a short label containing it (the outer layout
    tables can expose one huge text cell that must not be mistaken for the
    header).
    """
    fallback = (None, None)

    for table in soup.find_all("table"):
        for row in table.find_all("tr", recursive=False):
            cells = row.find_all(["th", "td"], recursive=False)

            for index, cell in enumerate(cells):
                label = _normalize_text(cell.get_text(" ", strip=True))

                if label == LUNCH_LABEL:
                    return table, index

                if (
                    fallback[0] is None
                    and 0 < len(label) <= 30
                    and LUNCH_LABEL in label
                ):
                    fallback = (table, index)

    return fallback


def _cell_has_food(cell):
    """
    Return True when a lunch cell represents at least one selectable food.

    Only known food structures count: a checkbox carrying foodid/foodtypeid,
    a visible userWeekReserves input, any other form control, or a non-empty
    label. Plain text is deliberately ignored, so a "no program is defined"
    message inside the cell is not mistaken for food.
    """
    for control in cell.find_all(["input", "select", "textarea", "button"]):
        if control.name == "input":
            if control.get("foodid") or control.get("foodtypeid"):
                return True

            input_type = control.get("type", "text").lower()
            name = control.get("name") or ""
            if input_type != "hidden" and "userWeekReserves" in name:
                return True
        else:
            return True

    for label in cell.find_all("label"):
        if _normalize_text(label.get_text(" ", strip=True)):
            return True

    return False


def has_lunch(html):
    """
    Return True if at least one day's lunch cell contains a food entry.
    Return False if all lunch cells are empty or the server reports that no
    food program is defined for the requested week. A "no program" message
    rendered inside a lunch cell is not treated as food.
    """
    soup = BeautifulSoup(html, "html.parser")

    error_div = soup.find(id="errorMessages")
    error_text = (
        _normalize_text(error_div.get_text(" ", strip=True))
        if error_div is not None
        else ""
    )

    target_table, lunch_index = _find_lunch_column(soup)

    if target_table is None:
        # The server renders an error page instead of the grid when the week
        # has no food program or no dining hall was selected.
        if error_text:
            return False
        raise RuntimeError("Could not find the ناهار column")

    day_count = 0

    for row in target_table.find_all("tr"):
        # Ignore rows belonging to nested food tables.
        if row.find_parent("table") is not target_table:
            continue

        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) <= lunch_index:
            continue

        day_text = _normalize_text(cells[0].get_text(" ", strip=True))
        if not _is_weekday_cell(day_text):
            continue

        day_count += 1
        if _cell_has_food(cells[lunch_index]):
            return True

    if day_count == 0:
        if error_text:
            return False
        raise RuntimeError("No weekday rows were found in the lunch table")

    return False
