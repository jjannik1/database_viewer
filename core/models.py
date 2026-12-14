"""Core schema model shared by every adapter, the diagram and the query builder."""
from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class Column:
    name: str
    data_type: str = ""
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    default: str | None = None
    indexed: bool = False

    @property
    def pk_label(self) -> str:
        return "PK" if self.primary_key else ""


@dataclass
class Index:
    name: str
    columns: list[str] = field(default_factory=list)
    unique: bool = False


@dataclass
class ForeignKey:
    name: str
    from_table: str
    from_columns: list[str]
    to_table: str
    to_columns: list[str]
    on_delete: str = ""
    on_update: str = ""


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    table_type: str = "TABLE"  # TABLE | VIEW
    comment: str = ""

    def column(self, name: str) -> Column | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    @property
    def pk_columns(self) -> list[Column]:
        return [c for c in self.columns if c.primary_key]

    @property
    def fk_column_names(self) -> set[str]:
        s: set[str] = set()
        for fk in self.foreign_keys:
            s.update(fk.from_columns)
        return s

    def is_unique_column(self, col: str) -> bool:
        c = self.column(col)
        if c and (c.primary_key or c.unique):
            return True
        return any(ix.unique and ix.columns == [col] for ix in self.indexes)


@dataclass
class Relationship:
    """A column-pair relationship. kind: confirmed|inferred|virtual."""
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    kind: str = "confirmed"
    confidence: float = 1.0
    cardinality: str = "one-to-many"  # one-to-one | one-to-many | many-to-many
    name: str = ""
    note: str = ""

    @property
    def id(self) -> str:
        return f"{self.from_table}.{self.from_column}->{self.to_table}.{self.to_column}:{self.kind}"

    def reverse_key(self) -> tuple:
        return (self.to_table, self.to_column, self.from_table, self.from_column)


@dataclass
class Schema:
    database_name: str
    dialect: str = "sqlite"
    tables: list[Table] = field(default_factory=list)
    relationships: list[Relationship] = field(default_factory=list)
    source: str = ""  # path or connection label
    procedures: list[str] = field(default_factory=list)  # where the adapter reports them (§7)

    def table(self, name: str) -> Table | None:
        for t in self.tables:
            if t.name == name:
                return t
        return None

    def relationships_for(self, table: str) -> list[Relationship]:
        return [r for r in self.relationships
                if r.from_table == table or r.to_table == table]

    def all_column_names(self) -> list[str]:
        out = []
        for t in self.tables:
            out.extend(c.name for c in t.columns)
        return out
