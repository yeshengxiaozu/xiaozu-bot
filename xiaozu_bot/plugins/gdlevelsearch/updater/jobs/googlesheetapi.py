import os
import time
from collections.abc import Callable, Mapping
from threading import Semaphore
from time import monotonic
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from nonebot import logger

from xiaozu_bot.utils.http_client import (
    RetryPolicy,
    ServiceUnavailable,
    TransportMode,
)
from xiaozu_bot.utils.http_client import request as http_request

_SHEETS_EXECUTE_SEMAPHORE = Semaphore(1)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_SHEETS_TIMEOUT = 30
# The Sheets layer already waits 60s for 429s in _execute. Letting the shared
# HTTP client retry those statuses first would burn that quota window and then
# raise a generic ServiceUnavailable that _execute could not classify.
_SHEETS_HTTP_POLICY = RetryPolicy(retry_statuses=frozenset())


class _SheetsResponse(dict):
    """The handful of httplib2.Response attributes googleapiclient reads."""

    def __init__(self, status: int, reason: str, headers: dict[str, str]) -> None:
        super().__init__(headers)
        self.status = status
        self.reason = reason
        self.previous: None = None


class _SheetsHttp:
    """httplib2-compatible shim that always sends traffic through the proxy.

    httplib2 refuses to honour *any* ProxyInfo unless PySocks is installed, so
    a plain proxy setup fails with ProxiesUnavailableError and the whole
    updater job silently loses its Sheets data. Routing through http_client
    keeps one HTTP stack (and its retries) and makes the proxy requirement
    explicit instead of implicit in a third-party library.
    """

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: dict[str, str] | None = None,
        redirections: int = 5,  # noqa: ARG002 - httplib2-compatible signature
        connection_type: Any = None,  # noqa: ARG002
    ) -> tuple[_SheetsResponse, bytes]:
        content = body.encode("utf-8") if isinstance(body, str) else body
        response = http_request(
            method,
            uri,
            timeout=_SHEETS_TIMEOUT,
            headers=dict(headers or {}),
            content=content,
            mode=TransportMode.PROXY_ONLY,
            policy=_SHEETS_HTTP_POLICY,
        )
        return (
            _SheetsResponse(
                response.status_code,
                response.reason_phrase,
                dict(response.headers),
            ),
            response.content,
        )

    def close(self) -> None:
        return None


def _status_code(error: HttpError) -> int | None:
    return getattr(getattr(error, "resp", None), "status", None)


def column_to_index(column: str) -> int:
    """Convert A1 column letters (e.g. 'A', 'H', 'AA') to a 0-based index."""
    index = 0
    for ch in column.strip().upper():
        if not ("A" <= ch <= "Z"):
            raise ValueError(f"Invalid column letter: {column!r}")
        index = index * 26 + (ord(ch) - ord("A") + 1)
    if index == 0:
        raise ValueError(f"Invalid column letter: {column!r}")
    return index - 1


def index_to_column(index: int) -> str:
    """Convert a 0-based column index to A1 column letters."""
    if index < 0:
        raise ValueError(f"Column index must be non-negative: {index}")
    chars: list[str] = []
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _execute(request: Callable[[], Any], *, label: str = "Sheets request") -> Any:
    """Execute one Sheets request with global serialization and bounded retry."""
    max_tries = 5
    for attempt in range(1, max_tries + 1):
        request_started = monotonic()
        logger.debug(f"[Sheets] start: {label} (attempt {attempt}/{max_tries})")
        logger.debug(f"[Sheets] waiting for concurrency slot: {label}")
        slot_started = monotonic()
        try:
            with _SHEETS_EXECUTE_SEMAPHORE:
                waited = monotonic() - slot_started
                if waited >= 0.01:
                    logger.debug(
                        f"[Sheets] slot acquired after {waited:.3f}s: {label}"
                    )
                result = request()
            elapsed = monotonic() - request_started
            logger.debug(f"[Sheets] success in {elapsed:.3f}s: {label}")
            return result
        except HttpError as error:
            status = _status_code(error)
            if status not in _RETRYABLE_STATUS_CODES:
                logger.error(f"[Sheets] failed HTTP {status}: {label}")
                raise
            wait = 60 if status == 429 else 2**attempt
            logger.warning(
                f"[Sheets] retryable HTTP {status}; retry {attempt + 1}/"
                f"{max_tries} after {wait}s: {label}"
            )
            if attempt == max_tries:
                logger.error(f"[Sheets] exhausted retries: {label}")
                raise
            logger.info(f"[Sheets] waiting {wait}s before retry: {label}")
            time.sleep(wait)
        except (TimeoutError, ConnectionError, ServiceUnavailable) as error:
            # http_client has exhausted its transport budget; retry at this
            # layer instead of dropping the whole Sheet job.
            logger.warning(
                f"[Sheets] transient error {type(error).__name__}; retry "
                f"{attempt + 1}/{max_tries}: {label}"
            )
            if attempt == max_tries:
                logger.error(f"[Sheets] exhausted retries: {label}")
                raise
            logger.info(f"[Sheets] waiting 2s before retry: {label}")
            time.sleep(2)
    raise AssertionError("unreachable")


class SheetAPI:
    @staticmethod
    def get_service():
        api_key = os.getenv("GOOGLE_SHEETS_API_KEY")
        if not api_key:
            # No fallback key on purpose: a shared key that silently serves
            # every deployment hides the missing configuration and gets its
            # quota drained without anyone noticing. Fail loud instead.
            raise RuntimeError(
                "GOOGLE_SHEETS_API_KEY 未配置：榜单表格抓取不可用。"
                "检查 .env 或环境变量，改完要重启 bot（启动时读一次）"
            )
        return build("sheets", "v4", developerKey=api_key, http=_SheetsHttp())

    @staticmethod
    def get_column_values(service, sheet_ID: str, sheet_name: str, column: str) -> list[str]:
        range_name = f"'{sheet_name}'!{column}:{column}"
        request = service.spreadsheets().values().get(
            spreadsheetId=sheet_ID,
            range=range_name,
        )
        result = _execute(
            request.execute,
            label=f"values.get sheet={sheet_ID!r} range={range_name!r}",
        )
        values = result.get("values", [])
        return [row[0] if row else "" for row in values]

    @staticmethod
    def get_column_values_with_note(
        service, sheet_ID: str, sheet_name: str, column: str
    ) -> list[str]:
        range_name = f"'{sheet_name}'!{column}:{column}"
        result = _execute(
            service.spreadsheets().values().get(
                spreadsheetId=sheet_ID,
                range=range_name,
            ).execute,
            label=f"values.get sheet={sheet_ID!r} range={range_name!r}",
        )
        values = result.get("values", [])
        plain_values = [row[0] if row else "" for row in values]

        # Fetch only startRow and cell notes for the target column instead of
        # querying full spreadsheet metadata and unmasked grid data.
        get_result = _execute(
            service.spreadsheets()
            .get(
                spreadsheetId=sheet_ID,
                ranges=[range_name],
                fields="sheets/data/startRow,sheets/data/rowData/values/note",
            )
            .execute,
            label=(
                f"spreadsheets.get notes sheet={sheet_ID!r} "
                f"range={range_name!r}"
            ),
        )
        notes: dict[int, str] = {}
        sheets = get_result.get("sheets", [])
        if sheets:
            grid_data = sheets[0].get("data", [])
            if grid_data:
                start_row = grid_data[0].get("startRow", 0)
                for row_idx, row in enumerate(grid_data[0].get("rowData", [])):
                    values_in_row = row.get("values", [])
                    if values_in_row and values_in_row[0].get("note"):
                        notes[start_row + row_idx + 1] = values_in_row[0]["note"]

        return [
            f"{value}[{notes[row_num]}]" if row_num in notes else value
            for row_num, value in enumerate(plain_values, start=1)
        ]

    @staticmethod
    def get_hyperlink_column(
        service, sheet_ID: str, sheet_name: str, column: str
    ) -> list[str | None]:
        range_name = f"'{sheet_name}'!{column}:{column}"
        sheet_meta = _execute(
            service.spreadsheets()
            .get(
                spreadsheetId=sheet_ID,
                ranges=[range_name],
                fields="sheets/data/rowData/values/hyperlink",
            )
            .execute,
            label=(
                f"spreadsheets.get hyperlinks sheet={sheet_ID!r} "
                f"range={range_name!r}"
            ),
        )
        rows = sheet_meta["sheets"][0]["data"][0].get("rowData", [])
        links: list[str | None] = []
        for row in rows:
            if row.get("values"):
                links.append(row["values"][0].get("hyperlink"))
            else:
                links.append(None)
        return links

    @staticmethod
    def get_hidden_rows(
        service, sheet_ID: str, sheet_name: str
    ) -> frozenset[int]:
        """Return 0-based row indices hidden by user or filter in a worksheet.

        Sheets values.get returns hidden rows as normal cells, so callers must
        consult rowMetadata to skip rows staff hid instead of deleting.
        """
        range_name = f"'{sheet_name}'!A:A"
        sheet_meta = _execute(
            service.spreadsheets()
            .get(
                spreadsheetId=sheet_ID,
                ranges=[range_name],
                fields=(
                    "sheets/data/startRow,"
                    "sheets/data/rowMetadata/hiddenByUser,"
                    "sheets/data/rowMetadata/hiddenByFilter"
                ),
            )
            .execute,
            label=(
                f"spreadsheets.get rowMetadata sheet={sheet_ID!r} "
                f"range={range_name!r}"
            ),
        )
        hidden: set[int] = set()
        sheets = sheet_meta.get("sheets", [])
        if sheets:
            grid_data = sheets[0].get("data", [])
            if grid_data:
                start_row = grid_data[0].get("startRow", 0)
                for row_idx, meta in enumerate(
                    grid_data[0].get("rowMetadata", [])
                ):
                    if meta and (
                        meta.get("hiddenByUser") or meta.get("hiddenByFilter")
                    ):
                        hidden.add(start_row + row_idx)
        return frozenset(hidden)

    @staticmethod
    def get_sheets_grid(
        service,
        sheet_ID: str,
        sheet_ranges: Mapping[str, tuple[str, str]],
        *,
        include_hyperlinks: bool = False,
        include_notes: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Fetch values, visibility, and optional links/notes in one API call.

        All worksheets in ``sheet_ranges`` are requested together via one
        ``spreadsheets.get`` call, reducing a full updater run from ~88 column
        requests to 1 request per spreadsheet (well below the 60 req/min quota).
        Results are matched by ``properties.title`` because the API returns
        ``sheets`` in tab order rather than the order of ``ranges``.
        """
        if not sheet_ranges:
            return {}
        ranges = [
            f"'{name.replace(chr(39), chr(39) * 2)}'!{start_col}:{end_col}"
            for name, (start_col, end_col) in sheet_ranges.items()
        ]
        value_fields = ["formattedValue"]
        if include_hyperlinks:
            value_fields.append("hyperlink")
        if include_notes:
            value_fields.append("note")
        fields = (
            "sheets(properties/title,"
            "data(startRow,startColumn,"
            "rowMetadata(hiddenByUser,hiddenByFilter),"
            f"rowData/values({','.join(value_fields)})))"
        )
        result = _execute(
            service.spreadsheets()
            .get(
                spreadsheetId=sheet_ID,
                ranges=ranges,
                fields=fields,
            )
            .execute,
            label=(
                f"spreadsheets.get grid sheet={sheet_ID!r} "
                f"ranges={len(ranges)}"
            ),
        )
        sheets = result["sheets"]
        by_title: dict[str, dict[str, Any]] = {}
        for sheet in sheets:
            title = sheet.get("properties", {}).get("title")
            grid_list = sheet.get("data") or []
            grid = grid_list[0] if grid_list else {}
            if title is not None:
                by_title[title] = grid

        # Single-sheet test stubs may omit properties.title when only one
        # worksheet is requested.
        if not by_title and len(sheet_ranges) == 1 and len(sheets) == 1:
            only_name = next(iter(sheet_ranges))
            grid_list = sheets[0].get("data") or []
            return {only_name: grid_list[0] if grid_list else {}}

        output: dict[str, dict[str, Any]] = {}
        for name in sheet_ranges:
            if name not in by_title:
                raise KeyError(
                    f"Worksheet {name!r} missing from Sheets API response"
                )
            output[name] = by_title[name]
        return output

    @staticmethod
    def extract_grid_columns(
        grid: Mapping[str, Any],
        columns: Mapping[str, tuple[str, str]],
    ) -> dict[str, Any]:
        """Extract named columns and ``hidden_rows`` from one GridData dict.

        ``columns`` maps logical name -> ``(col_letter, kind)`` where ``kind``
        is ``"values"``, ``"note"``, or ``"hyperlink"``. Row indices stay
        0-based in worksheet coordinates via ``startRow``, and column offsets
        are adjusted by ``startColumn``.
        """
        start_row = int(grid.get("startRow", 0) or 0)
        start_col = int(grid.get("startColumn", 0) or 0)
        row_data = grid.get("rowData") or []
        total_rows = start_row + len(row_data) if row_data else 0

        extracted: dict[str, Any] = {}
        for name, (letter, kind) in columns.items():
            offset = column_to_index(letter) - start_col
            if offset < 0:
                raise ValueError(
                    f"Column {letter!r} precedes grid startColumn {start_col}"
                )
            if kind == "hyperlink":
                col_values: list[Any] = [None] * total_rows
                for row_idx, row in enumerate(row_data):
                    cells = row.get("values") or []
                    if offset < len(cells) and cells[offset]:
                        col_values[start_row + row_idx] = cells[offset].get(
                            "hyperlink"
                        )
            elif kind == "note":
                col_values = [""] * total_rows
                for row_idx, row in enumerate(row_data):
                    cells = row.get("values") or []
                    if offset < len(cells) and cells[offset]:
                        cell = cells[offset]
                        text = cell.get("formattedValue") or ""
                        note = cell.get("note")
                        col_values[start_row + row_idx] = (
                            f"{text}[{note}]" if note else text
                        )
            else:
                col_values = [""] * total_rows
                for row_idx, row in enumerate(row_data):
                    cells = row.get("values") or []
                    if offset < len(cells) and cells[offset]:
                        col_values[start_row + row_idx] = (
                            cells[offset].get("formattedValue") or ""
                        )
            extracted[name] = col_values

        hidden: set[int] = set()
        for row_idx, meta in enumerate(grid.get("rowMetadata") or []):
            if meta and (
                meta.get("hiddenByUser") or meta.get("hiddenByFilter")
            ):
                hidden.add(start_row + row_idx)
        extracted["hidden_rows"] = frozenset(hidden)
        return extracted
