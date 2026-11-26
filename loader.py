"""
Loader: ServiceNow unload XML  ->  RecordStore of raw records.

This is stage 1 of the pipeline. It knows XML, and nothing about workflows.
The builder (next step) turns these raw records into the linked domain model
in models.py.

Supported input
---------------
- A workflow exported with "Export to XML" (an <unload> with many record types)
- An update set export: <sys_update_xml> records whose <payload> holds an
  escaped <record_update> document; the payload is unwrapped automatically
- One file, several files, or a whole folder of .xml files

Unload format reminder
----------------------
    <unload unload_date="...">
      <wf_activity action="INSERT_OR_UPDATE">
        <sys_id>abc...</sys_id>
        <name>Manager approval</name>
        <workflow_version display_value="My WF">def...</workflow_version>
      </wf_activity>
    </unload>

Each child element of <unload> is one record; its tag is the table name.
Each child of a record is one field. Reference fields carry the target's
display value in a display_value attribute.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from lxml import etree

log = logging.getLogger(__name__)

# Tables the workflow converter cares about. Anything else is skipped unless
# the caller passes tables=None (keep everything).
WORKFLOW_TABLES: frozenset[str] = frozenset({
    "wf_workflow",
    "wf_workflow_version",
    "wf_activity",
    "wf_condition",
    "wf_transition",
    "wf_stage",
    "sys_variable_value",
    "wf_workflow_instance",   # runtime data; loaded so it can be reported/ignored later
    "wf_activity_definition",
})

# Hardened parser: no entity expansion, no network, but allow big exports.
_PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    huge_tree=True,
    remove_comments=True,
    strip_cdata=True,         # CDATA content becomes plain text
)

PathLike = Union[str, Path]


# --------------------------------------------------------------------------- #
# Record: one row of one table, exactly as exported
# --------------------------------------------------------------------------- #
@dataclass
class Record:
    """A raw exported row. Values stay strings; typing happens in the builder."""

    table: str
    sys_id: str
    action: str = "INSERT_OR_UPDATE"
    fields: dict[str, str] = field(default_factory=dict)
    display: dict[str, str] = field(default_factory=dict)   # field -> display_value
    source: Optional[str] = field(default=None, repr=False) # file it came from

    # ---- typed accessors -------------------------------------------------- #
    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        """Field value, with empty strings treated as missing."""
        value = self.fields.get(name)
        return value if value not in (None, "") else default

    def display_value(self, name: str) -> Optional[str]:
        """display_value attribute of a reference field (falls back to the raw value)."""
        return self.display.get(name) or self.get(name)

    def ref(self, name: str) -> Optional[str]:
        """sys_id stored in a reference field."""
        return self.get(name)

    def bool(self, name: str, default: bool = False) -> bool:
        value = self.get(name)
        return default if value is None else value.lower() in ("true", "1", "yes")

    def int(self, name: str, default: int = 0) -> int:
        value = self.get(name)
        try:
            return int(float(value)) if value is not None else default
        except ValueError:
            return default

    def __getitem__(self, name: str) -> Optional[str]:
        return self.get(name)


# --------------------------------------------------------------------------- #
# RecordStore: in-memory index  table -> sys_id -> Record
# --------------------------------------------------------------------------- #
class RecordStore:
    """Holds all loaded records and answers the lookups the builder needs."""

    def __init__(self) -> None:
        self._by_table: dict[str, dict[str, Record]] = defaultdict(dict)

    def add(self, record: Record) -> None:
        existing = self._by_table[record.table].get(record.sys_id)
        if existing is not None:
            log.debug("Duplicate %s %s: later record wins (%s)",
                      record.table, record.sys_id, record.source)
        self._by_table[record.table][record.sys_id] = record

    def remove(self, table: str, sys_id: str) -> None:
        self._by_table.get(table, {}).pop(sys_id, None)

    # ---- lookups ---------------------------------------------------------- #
    def get(self, table: str, sys_id: Optional[str]) -> Optional[Record]:
        if not sys_id:
            return None
        return self._by_table.get(table, {}).get(sys_id)

    def all(self, table: str) -> list[Record]:
        return list(self._by_table.get(table, {}).values())

    def where(self, table: str, **criteria: str) -> list[Record]:
        """Simple equality filter, e.g. store.where('wf_condition', activity=act_id)."""
        return [
            r for r in self._by_table.get(table, {}).values()
            if all(r.get(k) == v for k, v in criteria.items())
        ]

    def tables(self) -> list[str]:
        return sorted(self._by_table)

    def summary(self) -> dict[str, int]:
        return {t: len(rows) for t, rows in sorted(self._by_table.items())}

    def __len__(self) -> int:
        return sum(len(rows) for rows in self._by_table.values())

    def __iter__(self) -> Iterator[Record]:
        for rows in self._by_table.values():
            yield from rows.values()


# --------------------------------------------------------------------------- #
# XmlLoader: files -> RecordStore
# --------------------------------------------------------------------------- #
class XmlLoader:
    """Parses one or more unload XML files into a RecordStore."""

    def __init__(self, tables: Optional[Iterable[str]] = WORKFLOW_TABLES) -> None:
        # tables=None means keep every table found in the file
        self.tables: Optional[frozenset[str]] = frozenset(tables) if tables else None
        self.store = RecordStore()
        self.skipped: dict[str, int] = defaultdict(int)

    # ---- public API ------------------------------------------------------- #
    def load(self, *paths: PathLike) -> RecordStore:
        """Load files and/or folders (folders are searched recursively for *.xml)."""
        for path in map(Path, paths):
            files = sorted(path.rglob("*.xml")) if path.is_dir() else [path]
            for f in files:
                self.load_file(f)
        return self.store

    def load_file(self, path: PathLike) -> None:
        path = Path(path)
        log.info("Loading %s", path)
        root = etree.parse(str(path), _PARSER).getroot()
        self._load_root(root, source=str(path))

    def load_string(self, xml: Union[str, bytes], source: str = "<string>") -> RecordStore:
        data = xml.encode("utf-8") if isinstance(xml, str) else xml
        self._load_root(etree.fromstring(data, _PARSER), source=source)
        return self.store

    # ---- internals -------------------------------------------------------- #
    def _load_root(self, root: etree._Element, source: str) -> None:
        # <unload> holds records; a single <record_update> holds one record.
        for element in root:
            if not isinstance(element.tag, str):    # skip processing instructions etc.
                continue
            self._load_element(element, source)

    def _load_element(self, element: etree._Element, source: str) -> None:
        table = etree.QName(element).localname

        if table == "sys_update_xml":
            self._unwrap_update_xml(element, source)
            return

        if self.tables is not None and table not in self.tables:
            self.skipped[table] += 1
            return

        record = self._to_record(table, element, source)
        if record is None:
            return
        if record.action.upper() == "DELETE":
            self.store.remove(record.table, record.sys_id)
        else:
            self.store.add(record)

    @staticmethod
    def _to_record(table: str, element: etree._Element, source: str) -> Optional[Record]:
        fields: dict[str, str] = {}
        display: dict[str, str] = {}
        for child in element:
            if not isinstance(child.tag, str):
                continue
            name = etree.QName(child).localname
            fields[name] = (child.text or "").strip()
            dv = child.get("display_value")
            if dv:
                display[name] = dv

        sys_id = fields.get("sys_id")
        if not sys_id:
            log.warning("Skipping %s record without sys_id in %s", table, source)
            return None
        return Record(
            table=table,
            sys_id=sys_id,
            action=element.get("action", "INSERT_OR_UPDATE"),
            fields=fields,
            display=display,
            source=source,
        )

    def _unwrap_update_xml(self, element: etree._Element, source: str) -> None:
        """Update-set exports wrap each record as escaped XML inside <payload>."""
        payload = element.findtext("payload")
        if not payload:
            return
        try:
            inner = etree.fromstring(payload.encode("utf-8"), _PARSER)
        except etree.XMLSyntaxError as exc:
            log.warning("Bad payload in sys_update_xml (%s): %s", source, exc)
            return
        # payload root is <record_update>; its children are the actual records
        self._load_root(inner, source=f"{source}#payload")


# --------------------------------------------------------------------------- #
# Convenience
# --------------------------------------------------------------------------- #
def load_records(*paths: PathLike, tables: Optional[Iterable[str]] = WORKFLOW_TABLES) -> RecordStore:
    """One-liner: store = load_records('exports/my_workflow.xml')."""
    return XmlLoader(tables).load(*paths)


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) < 2:
        print("usage: python loader.py <file-or-folder> [...]")
        raise SystemExit(1)
    loader = XmlLoader()
    store = loader.load(*sys.argv[1:])
    for table, count in store.summary().items():
        print(f"{table:28} {count}")
    if loader.skipped:
        print("skipped:", dict(loader.skipped))
