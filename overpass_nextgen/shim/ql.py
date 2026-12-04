"""Overpass QL: a real tokenizer and parser.

The previous implementation pattern-matched a handful of query shapes with
regexes. That is adequate for two known consumers and useless for anything
else: every construct it had never seen was rejected, including constructs the
deployed consumers would eventually need (``out meta``, id selectors, recursion,
named sets, regex filters, ``out geom``).

This is a parser for the language rather than for a list of examples. It builds
an AST; ``evaluate`` decides what the data model can answer. Constructs that are
syntactically valid but unanswerable here -- ``area``, history selectors
``[date:]``, the ``foreach``/``if``/``make`` programming statements -- are
recognised and rejected by name, because answering them with an empty result
would look like a true answer.

Grammar implemented (Overpass QL 0.7.6x, the query/set subset):

    program    := settings? statement+
    settings   := ('[' setting ']')*
    setting    := 'out' ':' format | 'timeout' ':' N | 'maxsize' ':' N
                | 'bbox' ':' bbox | 'date' ':' STR | 'diff' ':' STR
    statement  := select | union | recurse | out
    select     := kind filter* ('->' NAME)?
    kind       := 'node' | 'way' | 'rel' | 'relation'
                | 'nwr' | 'nw' | 'wr' | 'nr'
    filter     := '[' tag ']' | '(' spatial_or_id ')' | '[' 'bbox' ':' bbox ']'
    tag        := STR ('=' STR | '!=' STR | '~' STR | '!~' STR)?
                | '!' STR
                | '~' STR '~' STR
    union      := '(' statement* ')' ('->' NAME)?
    recurse    := ('<' | '>' | '<<' | '>>') ('->' NAME)?
    out        := 'out' ('ids'|'skel'|'body'|'tags'|'meta'|'count'|'center'|'geom')*
                  ('qt')? N?
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


class QueryError(ValueError):
    """The query cannot be answered. Never answer these with an empty result."""


# --- tokens --------------------------------------------------------------

@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    pos: int


_PUNCT = (
    ("<<", "LTLT"), (">>", "GTGT"), ("->", "ARROW"), ("!~", "NOTTILDE"),
    ("!=", "NEQ"), ("[", "LBRACKET"), ("]", "RBRACKET"), ("(", "LPAREN"),
    (")", "RPAREN"), (";", "SEMI"), (",", "COMMA"), (":", "COLON"),
    ("=", "EQ"), ("~", "TILDE"), ("<", "LT"), (">", "GT"), (".", "DOT"),
    ("!", "BANG"), ("{", "LBRACE"), ("}", "RBRACE"),
)

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise QueryError("unterminated comment")
            i = j + 2
            continue
        if ch == '"':
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1]); j += 2; continue
                if c == '"':
                    break
                buf.append(c); j += 1
            if j >= n:
                raise QueryError(f"unterminated string at {i}")
            tokens.append(Token("STRING", "".join(buf), i))
            i = j + 1
            continue
        matched = False
        for literal, name in _PUNCT:
            if text.startswith(literal, i):
                tokens.append(Token(name, literal, i))
                i += len(literal)
                matched = True
                break
        if matched:
            continue
        m = _NUMBER.match(text, i)
        if m:
            tokens.append(Token("NUMBER", m.group(0), i))
            i = m.end()
            continue
        m = _NAME.match(text, i)
        if m:
            tokens.append(Token("NAME", m.group(0), i))
            i = m.end()
            continue
        raise QueryError(f"unexpected character {ch!r} at {i}")
    return tokens


# --- AST -----------------------------------------------------------------

@dataclass(frozen=True)
class TagFilter:
    key: str | None          # None means "any key" (key-regex form)
    op: str                  # 'eq','neq','regex','notregex','exists','missing'
    value: str | None = None


@dataclass(frozen=True)
class Select:
    kinds: tuple[str, ...]
    tags: tuple[TagFilter, ...] = ()
    bbox: tuple[float, float, float, float] | None = None
    ids: tuple[int, ...] = ()
    around: tuple[float, float, float] | None = None      # (radius_m, lat, lon) or (radius, nan, nan)
    poly: tuple[tuple[float, float], ...] = ()
    into: str | None = None


@dataclass(frozen=True)
class Union:
    branches: tuple["Statement", ...]
    into: str | None = None


@dataclass(frozen=True)
class Recurse:
    direction: str            # 'down','up','down_all','up_all'
    into: str | None = None


@dataclass(frozen=True)
class SetRef:
    name: str
    into: str | None = None


@dataclass(frozen=True)
class Out:
    modes: tuple[str, ...] = ("body",)
    limit: int | None = None
    order: str | None = None  # 'qt' or None


Statement = Select | Union | Recurse | Out | SetRef


@dataclass(frozen=True)
class Program:
    out_format: str = "xml"
    timeout: int | None = None
    maxsize: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    statements: tuple[Statement, ...] = field(default_factory=tuple)


# --- parser --------------------------------------------------------------

KIND_GROUPS = {
    "node": ("node",),
    "way": ("way",),
    "rel": ("relation",),
    "relation": ("relation",),
    "nwr": ("node", "way", "relation"),
    "nw": ("node", "way"),
    "wr": ("way", "relation"),
    "nr": ("node", "relation"),
}

OUT_MODES = ("ids", "skel", "body", "tags", "meta", "count", "center", "geom")
OUT_FORMATS = ("json", "xml", "csv")

# Syntactically valid Overpass QL that this data model cannot answer. Named
# rather than ignored: an empty answer would be indistinguishable from a true
# one, which is the failure mode this whole module exists to avoid.
UNANSWERABLE = {
    "area": "area selectors (no area objects are stored)",
    "is_in": "is_in queries (no area objects are stored)",
    "foreach": "foreach loops",
    "if": "if conditionals",
    "make": "make statements",
    "convert": "convert statements",
    "lrs": "lrs (linear reference system) statements",
    "timeline": "timeline queries (no history is stored)",
    "retro": "retro statements (no history is stored)",
    "compare": "compare statements",
    "local": "local statements",
    "eval": "eval statements",
}


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.i = 0
        self._pending_bbox = None

    # -- token helpers
    def peek(self) -> Token | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def kind(self) -> str | None:
        t = self.peek()
        return t.kind if t else None

    def value(self) -> str | None:
        t = self.peek()
        return t.value if t else None

    def scalar(self) -> str:
        """A tag key or value: quoted, or a bare identifier/number as Overpass allows."""
        t = self.peek()
        if t is None:
            raise QueryError("unexpected end of query")
        if t.kind in ("STRING", "NAME", "NUMBER"):
            self.i += 1
            return t.value
        raise QueryError(f"expected a tag key or value at {t.pos}, found {t.value!r}")

    def take(self, kind: str | None = None) -> Token:
        t = self.peek()
        if t is None:
            raise QueryError("unexpected end of query")
        if kind is not None and t.kind != kind:
            raise QueryError(f"expected {kind} at {t.pos}, found {t.value!r}")
        self.i += 1
        return t

    def accept(self, kind: str) -> Token | None:
        if self.kind() == kind:
            return self.take()
        return None

    def at_name(self, *names: str) -> bool:
        t = self.peek()
        return t is not None and t.kind == "NAME" and t.value.lower() in names

    # -- settings
    def settings(self) -> dict:
        out = {"out_format": "xml", "timeout": None, "maxsize": None, "bbox": None}
        while self.kind() == "LBRACKET":
            self.take()
            name = self.take("NAME").value.lower()
            if name == "out":
                self.take("COLON")
                fmt = self.take("NAME").value.lower()
                if fmt not in OUT_FORMATS:
                    raise QueryError(f"unsupported output format [out:{fmt}]")
                out["out_format"] = fmt
                if fmt == "csv":
                    # [out:csv(::id,::type,name;true)] -- the field list matters
                    raise QueryError("unsupported construct: [out:csv] field lists")
            elif name in ("timeout", "maxsize"):
                self.take("COLON")
                out[name] = int(float(self.take("NUMBER").value))
            elif name == "bbox":
                self.take("COLON")
                out["bbox"] = self._number_list(4)
            elif name in ("date", "diff", "adiff"):
                raise QueryError(
                    f"unsupported construct: [{name}:] (this database stores current "
                    f"state only, so a historical query has no answer to give)")
            else:
                raise QueryError(f"unsupported setting [{name}:]")
            self.take("RBRACKET")
        return out

    def _number_list(self, count: int | None = None) -> tuple[float, ...]:
        values = [float(self.take("NUMBER").value)]
        while self.accept("COMMA"):
            values.append(float(self.take("NUMBER").value))
        if count is not None and len(values) != count:
            raise QueryError(f"expected {count} numbers, got {len(values)}")
        return tuple(values)

    # -- statements
    def program(self) -> Program:
        settings = self.settings()
        statements = self.statements(top_level=True)
        if not statements:
            raise QueryError("no statements")
        return Program(statements=tuple(statements), **settings)

    def statements(self, top_level: bool = False) -> list[Statement]:
        out: list[Statement] = []
        while True:
            while self.accept("SEMI"):
                pass
            if self.peek() is None:
                break
            if not top_level and self.kind() == "RPAREN":
                break
            out.append(self.statement())
            self.accept("SEMI")
        return out

    def statement(self) -> Statement:
        t = self.peek()
        if t is None:
            raise QueryError("unexpected end of query")
        if t.kind == "LPAREN":
            return self.union()
        if t.kind in ("LT", "GT", "LTLT", "GTGT"):
            return self.recurse()
        if t.kind == "DOT":
            return self.set_ref()
        if t.kind == "NAME":
            name = t.value.lower()
            if name in UNANSWERABLE:
                raise QueryError(f"unsupported construct: {UNANSWERABLE[name]}")
            if name == "out":
                return self.out()
            if name in KIND_GROUPS:
                return self.select()
        raise QueryError(f"unsupported statement starting at {t.value!r}")

    def into(self) -> str | None:
        """``->.name`` names the result set. The dot is part of the syntax."""
        if self.accept("ARROW"):
            self.accept("DOT")
            return self.take("NAME").value
        return None

    def union(self) -> Union:
        self.take("LPAREN")
        branches = self.statements()
        self.take("RPAREN")
        return Union(branches=tuple(branches), into=self.into())

    def set_ref(self) -> Statement:
        self.take("DOT")
        name = self.take("NAME").value
        return SetRef(name=name, into=self.into())

    def recurse(self) -> Recurse:
        token = self.take()
        direction = {"LT": "up", "GT": "down", "LTLT": "up_all", "GTGT": "down_all"}[token.kind]
        return Recurse(direction=direction, into=self.into())

    def select(self) -> Select:
        kinds = KIND_GROUPS[self.take("NAME").value.lower()]
        tags: list[TagFilter] = []
        bbox = None
        ids: tuple[int, ...] = ()
        around = None
        poly: tuple[tuple[float, float], ...] = ()
        while True:
            if self.kind() == "LBRACKET":
                tag = self.tag_filter()
                if tag is None:
                    if bbox is not None:
                        raise QueryError("two bounding boxes on one selector")
                    bbox = self._pending_bbox
                else:
                    tags.append(tag)
            elif self.kind() == "LPAREN":
                got_bbox, got_ids, got_around, got_poly = self.spatial_or_id()
                if got_bbox is not None:
                    bbox = got_bbox
                elif got_ids:
                    ids = got_ids
                elif got_around is not None:
                    around = got_around
                elif got_poly:
                    poly = got_poly
            elif self.kind() == "DOT":
                # .input_set -- read from a named set instead of the database
                self.take()
                self.take("NAME")
                raise QueryError("unsupported construct: input sets on selectors (.name)")
            else:
                break
        return Select(kinds=kinds, tags=tuple(tags), bbox=bbox, ids=ids,
                      around=around, poly=poly, into=self.into())

    def tag_filter(self) -> TagFilter | None:
        """Parse one [..] filter. Returns None when it is a [bbox:..] filter."""
        self.take("LBRACKET")
        if self.at_name("bbox"):
            self.take("NAME")
            self.take("COLON")
            self._pending_bbox = self._number_list(4)
            self.take("RBRACKET")
            return None
        if self.kind() == "BANG":
            self.take()
            key = self.scalar()
            self.take("RBRACKET")
            return TagFilter(key=key, op="missing")
        if self.kind() == "TILDE":
            self.take()
            key_re = self.scalar()
            self.take("TILDE")
            value_re = self.scalar()
            self.take("RBRACKET")
            return TagFilter(key=key_re, op="keyregex", value=value_re)
        key = self.scalar()
        op = "exists"
        value = None
        if self.kind() == "EQ":
            self.take(); op = "eq"; value = self.scalar()
        elif self.kind() == "NEQ":
            self.take(); op = "neq"; value = self.scalar()
        elif self.kind() == "TILDE":
            self.take(); op = "regex"; value = self.scalar()
        elif self.kind() == "NOTTILDE":
            self.take(); op = "notregex"; value = self.scalar()
        self.take("RBRACKET")
        return TagFilter(key=key, op=op, value=value)

    def spatial_or_id(self):
        self.take("LPAREN")
        # (around:...) / (poly:"...")
        if self.at_name("around") or self.at_name("poly") or self.at_name("area"):
            name = self.take("NAME").value.lower()
            if name in UNANSWERABLE:
                raise QueryError(f"unsupported construct: {UNANSWERABLE[name]}")
            self.take("COLON")
            if name == "around":
                radius = float(self.take("NUMBER").value)
                lat = lon = float("nan")
                if self.accept("COMMA"):
                    lat = float(self.take("NUMBER").value)
                    self.take("COMMA")
                    lon = float(self.take("NUMBER").value)
                self.take("RPAREN")
                return None, (), (radius, lat, lon), ()
            text = self.take("STRING").value
            self.take("RPAREN")
            nums = [float(x) for x in text.replace(",", " ").split()]
            if len(nums) < 6 or len(nums) % 2:
                raise QueryError(f"(poly:) needs an even number of coordinates, got {len(nums)}")
            return None, (), None, tuple(zip(nums[0::2], nums[1::2]))
        values = self._number_list()
        self.take("RPAREN")
        if len(values) == 4:
            return values, (), None, ()
        if not all(float(v).is_integer() for v in values):
            raise QueryError(f"not a bbox (4 values) or an id list: {values}")
        return None, tuple(int(v) for v in values), None, ()

    def out(self) -> Out:
        self.take()                      # 'out'
        modes: list[str] = []
        order = None
        limit = None
        while True:
            if self.kind() == "NUMBER":
                limit = int(float(self.take().value))
                continue
            if not self.at_name(*OUT_MODES, "qt"):
                break
            word = self.take().value.lower()
            if word == "qt":
                order = "qt"
            else:
                modes.append(word)
        if not modes:
            modes = ["body"]
        if "count" in modes and len(modes) > 1:
            raise QueryError("out count cannot be combined with other modes")
        return Out(modes=tuple(modes), limit=limit, order=order)


def parse(text: str) -> Program:
    if not isinstance(text, str) or not text.strip():
        raise QueryError("empty query")
    return _Parser(tokenize(text)).program()
