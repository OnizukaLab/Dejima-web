"""SQL view definition -> relational algebra (design §7.3a).

A hand-written parser for the subset of SQLite's SELECT that algebraic IVM supports. Anything outside the
subset raises :class:`Unsupported` (with the construct named), never passes through: the caller then falls
back to another maintenance method. Expressions are kept as an AST and rendered back to SQLite SQL over the
*flat* column names of the operator they belong to, so SQLite itself evaluates them (the same functions and
NULL semantics as a full recomputation).

Operators: Scan, Select (σ), Project (π, bag), Distinct (δ), Join (⋈ / cross), LeftJoin (⟕), Aggregate (γ),
Union (⊎, UNION ALL). WITH is expanded per reference, uncorrelated scalar subqueries become a left join with a
one-row relation, equality-correlated aggregate subqueries are decorrelated into a grouped relation.

Nothing here is application specific.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field

from .mapping import _ALLOWED_FUNCS


class Unsupported(Exception):
    """The SQL uses something algebraic IVM does not handle (the message names it; it holds no data)."""


# ====================================================================== tokens
_KW_RESERVED = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "LIMIT", "OFFSET", "AS", "ON", "JOIN",
    "UNION", "INTERSECT", "EXCEPT", "WITH", "CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "NOT", "IS",
    "NULL", "IN", "BETWEEN", "CAST", "EXISTS", "DISTINCT", "ALL", "USING", "NATURAL", "COLLATE", "LIKE",
    "GLOB", "REGEXP", "MATCH", "ESCAPE", "ISNULL", "NOTNULL", "OVER", "FILTER", "WINDOW", "VALUES",
}
_TOKEN = re.compile(r"""
    (?P<ws>\s+|--[^\n]*|/\*.*?\*/)
  | (?P<str>'(?:[^']|'')*')
  | (?P<blob>[xX]'[^']*')
  | (?P<qid>"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\])
  | (?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|0[xX][0-9a-fA-F]+)
  | (?P<param>[:@$][A-Za-z_][A-Za-z0-9_]*|\?\d*)
  | (?P<id>[A-Za-z_][A-Za-z0-9_$]*)
  | (?P<op>\|\||<=|>=|<>|!=|==|<<|>>|->>|->|[-+*/%=<>(),.;&|~])
""", re.S | re.X)


@dataclass
class Tok:
    kind: str      # kw | id | num | str | param | op | eof
    text: str
    quoted: bool = False


def tokenize(sql: str) -> list[Tok]:
    out, pos = [], 0
    while pos < len(sql):
        m = _TOKEN.match(sql, pos)
        if not m:
            raise Unsupported(f"unrecognised character {sql[pos]!r}")
        pos = m.end()
        k = m.lastgroup
        t = m.group(k)
        if k == "ws":
            continue
        if k == "blob":
            raise Unsupported("blob literal")
        if k == "qid":
            q = t[0]
            body = t[1:-1]
            body = body.replace('""', '"') if q == '"' else body.replace("``", "`") if q == "`" else body
            out.append(Tok("id", body, True))
        elif k == "id":
            u = t.upper()
            out.append(Tok("kw", u) if u in _KW_RESERVED else Tok("id", t))
        elif k == "param":
            if t.startswith("?"):
                raise Unsupported("positional parameter")
            out.append(Tok("param", t[1:]))
        elif k == "op":
            if t in ("->", "->>", "&", "|", "~", "<<", ">>"):
                raise Unsupported(f"operator {t}")
            out.append(Tok("op", t))
        else:
            out.append(Tok(k, t))
    out.append(Tok("eof", ""))
    return out


# ====================================================================== expression AST
class E:
    """Expression node."""


@dataclass
class Lit(E):
    sql: str


@dataclass
class Param(E):
    name: str


@dataclass
class Col(E):
    qual: str | None
    name: str


@dataclass
class Ref(E):          # a resolved column: flat name in the operator's input, its SQLite affinity
    flat: str
    aff: str | None


@dataclass
class Func(E):
    name: str          # lower case
    args: list
    distinct: bool = False
    star: bool = False


@dataclass
class Un(E):
    op: str            # - + NOT
    e: E


@dataclass
class Bin(E):
    op: str            # OR AND = == != <> < <= > >= IS, IS NOT, + - * / % ||
    l: E
    r: E


@dataclass
class Post(E):
    op: str            # ISNULL | NOTNULL
    e: E


@dataclass
class Case(E):
    base: E | None
    whens: list
    else_: E | None


@dataclass
class Cast(E):
    e: E
    type: str


@dataclass
class InList(E):
    e: E
    items: list
    neg: bool


@dataclass
class Between(E):
    e: E
    lo: E
    hi: E
    neg: bool


@dataclass
class Like(E):
    e: E
    op: str            # LIKE | GLOB
    pat: E
    esc: E | None
    neg: bool


@dataclass
class Paren(E):
    e: E


@dataclass
class Sub(E):          # scalar subquery (replaced by a Ref when the algebra is built)
    q: "Query"
    text: str


@dataclass
class Star:
    qual: str | None


# ====================================================================== query AST
@dataclass
class TableRef:
    name: str
    alias: str


@dataclass
class SubqRef:
    q: "Query"
    alias: str


@dataclass
class JoinRef:
    left: object
    right: object
    kind: str          # inner | left | cross
    on: E | None


@dataclass
class SelectBlock:
    distinct: bool
    items: list        # [(E | Star, alias | None, written column name | None)]
    from_: object
    where: E | None
    group_by: list
    having: E | None


@dataclass
class Query:
    ctes: dict          # lower name -> Query (in order)
    blocks: list        # SelectBlock, joined by UNION ALL
    limit: bool = False


# ====================================================================== parser
_AGGS = {"count", "sum", "avg", "total", "dsum", "dmax", "dmin", "min", "max"}
_NONDETERMINISTIC = {"random", "randomblob", "changes", "last_insert_rowid", "total_changes"}


class Parser:
    def __init__(self, sql: str):
        self.sql = sql
        self.t = tokenize(sql)
        self.i = 0

    # -- helpers
    def peek(self, k=0) -> Tok:
        return self.t[min(self.i + k, len(self.t) - 1)]

    def next(self) -> Tok:
        tok = self.t[self.i]
        self.i += 1
        return tok

    def at(self, *kws) -> bool:
        tok = self.peek()
        return tok.kind == "kw" and tok.text in kws

    def at_op(self, *ops) -> bool:
        tok = self.peek()
        return tok.kind == "op" and tok.text in ops

    def at_word(self, *words) -> bool:  # a non-reserved keyword used as such (LEFT, INNER, ...)
        tok = self.peek()
        return tok.kind == "id" and not tok.quoted and tok.text.upper() in words

    def eat(self, *kws) -> bool:
        if self.at(*kws):
            self.i += 1
            return True
        return False

    def eat_op(self, op) -> bool:
        if self.at_op(op):
            self.i += 1
            return True
        return False

    def expect(self, kw):
        if not self.eat(kw):
            raise Unsupported(f"expected {kw} near {self.peek().text!r}")

    def expect_op(self, op):
        if not self.eat_op(op):
            raise Unsupported(f"expected {op!r} near {self.peek().text!r}")

    def ident(self) -> str:
        tok = self.next()
        if tok.kind != "id":
            raise Unsupported(f"expected an identifier near {tok.text!r}")
        return tok.text

    # -- statements
    def parse(self) -> Query:
        q = self.query()
        self.eat_op(";")
        if self.peek().kind != "eof":
            raise Unsupported(f"unexpected {self.peek().text!r} after the statement")
        return q

    def query(self) -> Query:
        ctes = {}
        if self.eat("WITH"):
            if self.at_word("RECURSIVE"):
                raise Unsupported("WITH RECURSIVE")
            while True:
                name = self.ident()
                if self.at_op("("):
                    raise Unsupported("CTE column list")
                self.expect("AS")
                if self.at_word("MATERIALIZED") or (self.at("NOT")):
                    raise Unsupported("CTE materialization hint")
                self.expect_op("(")
                ctes[name.lower()] = self.query()
                self.expect_op(")")
                if not self.eat_op(","):
                    break
        blocks = [self.block()]
        while self.at("UNION", "INTERSECT", "EXCEPT"):
            op = self.next().text
            if op != "UNION" or not self.eat("ALL"):
                raise Unsupported(f"{op} (only UNION ALL)")
            blocks.append(self.block())
        limit = False
        if self.eat("ORDER"):
            self.expect("BY")
            while True:
                self.expr()
                if self.at("COLLATE"):
                    raise Unsupported("COLLATE")
                if self.at_word("ASC", "DESC"):
                    self.next()
                if self.at_word("NULLS"):
                    self.next()
                    self.next()
                if not self.eat_op(","):
                    break
        if self.at("LIMIT", "OFFSET"):
            raise Unsupported("LIMIT / OFFSET")
        return Query(ctes, blocks, limit)

    def block(self) -> SelectBlock:
        if self.at("VALUES"):
            raise Unsupported("VALUES")
        if self.eat_op("("):  # parenthesised compound member is not SQLite syntax anyway
            raise Unsupported("parenthesised SELECT in a compound")
        self.expect("SELECT")
        distinct = False
        if self.eat("DISTINCT"):
            distinct = True
        else:
            self.eat("ALL")
        items = []
        while True:
            if self.at_op("*"):
                self.next()
                items.append((Star(None), None, None))
            elif self.peek().kind == "id" and self.peek(1).kind == "op" and self.peek(1).text == "." \
                    and self.peek(2).kind == "op" and self.peek(2).text == "*":
                q = self.ident()
                self.next()
                self.next()
                items.append((Star(q), None, None))
            else:
                e = self.expr()
                alias = None
                if self.eat("AS"):
                    alias = self.ident()
                elif self.peek().kind == "id" and not self.at_word("FROM"):
                    alias = self.ident()
                written = e.name if isinstance(e, Col) else None
                items.append((e, alias, written))
            if not self.eat_op(","):
                break
        from_ = None
        if self.eat("FROM"):
            from_ = self.from_list()
        where = self.expr() if self.eat("WHERE") else None
        group_by = []
        having = None
        if self.eat("GROUP"):
            self.expect("BY")
            while True:
                group_by.append(self.expr())
                if not self.eat_op(","):
                    break
            if self.eat("HAVING"):
                having = self.expr()
        elif self.at("HAVING"):
            self.next()
            having = self.expr()
        if self.at("WINDOW"):
            raise Unsupported("WINDOW clause")
        return SelectBlock(distinct, items, from_, where, group_by, having)

    def from_list(self):
        left = self.table_ref()
        while True:
            if self.eat_op(","):
                left = JoinRef(left, self.table_ref(), "cross", None)
                continue
            kind = None
            if self.at("NATURAL"):
                raise Unsupported("NATURAL JOIN")
            if self.at("JOIN"):
                self.next()
                kind = "inner"
            elif self.at_word("INNER") and self.peek(1).kind == "kw" and self.peek(1).text == "JOIN":
                self.next()
                self.next()
                kind = "inner"
            elif self.at_word("CROSS") and self.peek(1).kind == "kw" and self.peek(1).text == "JOIN":
                self.next()
                self.next()
                kind = "cross"
            elif self.at_word("LEFT"):
                self.next()
                if self.at_word("OUTER"):
                    self.next()
                self.expect("JOIN")
                kind = "left"
            elif self.at_word("RIGHT", "FULL"):
                raise Unsupported(f"{self.peek().text.upper()} OUTER JOIN")
            if kind is None:
                return left
            right = self.table_ref()
            on = None
            if self.eat("ON"):
                on = self.expr()
            elif self.at("USING"):
                raise Unsupported("JOIN ... USING")
            elif kind == "left":
                raise Unsupported("LEFT JOIN without ON")
            left = JoinRef(left, right, "cross" if (kind == "inner" and on is None) else kind, on)

    def table_ref(self):
        if self.eat_op("("):
            if not self.at("SELECT", "WITH"):
                raise Unsupported("parenthesised join")
            q = self.query()
            self.expect_op(")")
            alias = self._alias()
            if alias is None:
                raise Unsupported("a derived table without an alias")
            return SubqRef(q, alias)
        name = self.ident()
        if self.at_op("."):
            raise Unsupported("schema-qualified table")
        if self.at_op("("):
            raise Unsupported("table-valued function")
        alias = self._alias() or name
        if self.at_word("INDEXED"):
            raise Unsupported("INDEXED BY")
        return TableRef(name, alias)

    def _alias(self):
        if self.eat("AS"):
            return self.ident()
        if self.peek().kind == "id" and not self.at_word("LEFT", "RIGHT", "FULL", "INNER", "CROSS", "OUTER"):
            return self.ident()
        return None

    # -- expressions (SQLite precedence)
    def expr(self) -> E:
        return self.or_()

    def or_(self):
        e = self.and_()
        while self.eat("OR"):
            e = Bin("OR", e, self.and_())
        return e

    def and_(self):
        e = self.not_()
        while self.eat("AND"):
            e = Bin("AND", e, self.not_())
        return e

    def not_(self):
        if self.eat("NOT"):
            return Un("NOT", self.not_())
        return self.equality()

    def equality(self):
        e = self.relational()
        while True:
            if self.at_op("=", "==", "!=", "<>"):
                op = self.next().text
                e = Bin(op, e, self.relational())
            elif self.at("IS"):
                self.next()
                neg = self.eat("NOT")
                if self.eat("DISTINCT"):
                    self.expect("FROM")
                    e = Bin("IS" if neg else "IS NOT", e, self.relational())
                else:
                    e = Bin("IS NOT" if neg else "IS", e, self.relational())
            elif self.at("ISNULL", "NOTNULL"):
                e = Post(self.next().text, e)
            elif self.at("NOT") and self.peek(1).kind == "kw" and self.peek(1).text == "NULL":
                self.next()
                self.next()
                e = Post("NOTNULL", e)
            elif self.at("IN") or (self.at("NOT") and self.peek(1).kind == "kw" and self.peek(1).text == "IN"):
                neg = self.eat("NOT")
                self.expect("IN")
                self.expect_op("(")
                if self.at("SELECT", "WITH"):
                    raise Unsupported("IN (subquery)")
                items = []
                if not self.at_op(")"):
                    while True:
                        items.append(self.expr())
                        if not self.eat_op(","):
                            break
                self.expect_op(")")
                e = InList(e, items, neg)
            elif self.at("BETWEEN") or (self.at("NOT") and self.peek(1).kind == "kw" and self.peek(1).text == "BETWEEN"):
                neg = self.eat("NOT")
                self.expect("BETWEEN")
                lo = self.relational()
                self.expect("AND")
                e = Between(e, lo, self.relational(), neg)
            elif self.at("LIKE", "GLOB") or (self.at("NOT") and self.peek(1).kind == "kw"
                                              and self.peek(1).text in ("LIKE", "GLOB")):
                neg = self.eat("NOT")
                op = self.next().text
                pat = self.relational()
                esc = self.relational() if self.eat("ESCAPE") else None
                e = Like(e, op, pat, esc, neg)
            elif self.at("REGEXP", "MATCH") or (self.at("NOT") and self.peek(1).kind == "kw"
                                                 and self.peek(1).text in ("REGEXP", "MATCH")):
                raise Unsupported("REGEXP / MATCH operator")
            else:
                return e

    def relational(self):
        e = self.additive()
        while self.at_op("<", "<=", ">", ">="):
            op = self.next().text
            e = Bin(op, e, self.additive())
        return e

    def additive(self):
        e = self.multiplicative()
        while self.at_op("+", "-"):
            op = self.next().text
            e = Bin(op, e, self.multiplicative())
        return e

    def multiplicative(self):
        e = self.concat()
        while self.at_op("*", "/", "%"):
            op = self.next().text
            e = Bin(op, e, self.concat())
        return e

    def concat(self):
        e = self.unary()
        while self.at_op("||"):
            self.next()
            e = Bin("||", e, self.unary())
        if self.at("COLLATE"):
            raise Unsupported("COLLATE")
        return e

    def unary(self):
        if self.at_op("-", "+"):
            op = self.next().text
            return Un(op, self.unary())
        return self.primary()

    def primary(self) -> E:
        tok = self.peek()
        if tok.kind == "num":
            self.next()
            return Lit(tok.text)
        if tok.kind == "str":
            self.next()
            return Lit(tok.text)
        if tok.kind == "param":
            self.next()
            return Param(tok.text)
        if tok.kind == "kw":
            if tok.text == "NULL":
                self.next()
                return Lit("NULL")
            if tok.text == "CASE":
                return self.case()
            if tok.text == "CAST":
                self.next()
                self.expect_op("(")
                e = self.expr()
                self.expect("AS")
                words = []
                while self.peek().kind == "id":
                    words.append(self.next().text)
                if self.eat_op("("):  # e.g. VARCHAR(10)
                    while not self.at_op(")"):
                        self.next()
                    self.next()
                self.expect_op(")")
                return Cast(e, " ".join(words).upper())
            if tok.text == "EXISTS" or (tok.text == "NOT" and self.peek(1).text == "EXISTS"):
                raise Unsupported("EXISTS (subquery)")
            raise Unsupported(f"unexpected keyword {tok.text}")
        if tok.kind == "op" and tok.text == "(":
            self.next()
            if self.at("SELECT", "WITH"):
                start = self.i
                q = self.query()
                text = " ".join(t.text for t in self.t[start:self.i])
                self.expect_op(")")
                return Sub(q, text)
            e = self.expr()
            if self.at_op(","):
                raise Unsupported("row value")
            self.expect_op(")")
            return Paren(e)
        if tok.kind == "id":
            if not tok.quoted and tok.text.upper() in ("TRUE", "FALSE"):
                self.next()
                return Lit("1" if tok.text.upper() == "TRUE" else "0")
            if not tok.quoted and tok.text.upper() in ("CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"):
                raise Unsupported(f"{tok.text.upper()} (not deterministic)")
            self.next()
            if self.at_op("(") and not tok.quoted:
                return self.call(tok.text)
            if self.at_op("."):
                self.next()
                name = self.ident()
                return Col(tok.text, name)
            return Col(None, tok.text)
        raise Unsupported(f"unexpected {tok.text!r}")

    def call(self, name: str) -> E:
        lname = name.lower()
        self.expect_op("(")
        if lname in _NONDETERMINISTIC:
            raise Unsupported(f"{lname}() (not deterministic)")
        if lname not in _ALLOWED_FUNCS:
            raise Unsupported(f"function {lname}()")
        distinct = star = False
        args = []
        if self.at_op("*"):
            self.next()
            star = True
        elif not self.at_op(")"):
            distinct = self.eat("DISTINCT")
            while True:
                args.append(self.expr())
                if not self.eat_op(","):
                    break
            if self.at("ORDER"):
                raise Unsupported("ORDER BY inside an aggregate")
        self.expect_op(")")
        if self.at("FILTER"):
            raise Unsupported("aggregate FILTER")
        if self.at("OVER"):
            raise Unsupported("window function")
        if lname in ("row_number", "rank", "dense_rank"):
            raise Unsupported("window function")
        if lname in ("group_concat", "string_agg"):
            raise Unsupported(f"{lname}() (its result depends on row order)")
        if lname in ("date", "time", "datetime", "julianday", "strftime", "unixepoch"):
            raise Unsupported(f"{lname}()")
        return Func(lname, args, distinct, star)

    def case(self):
        self.expect("CASE")
        base = None if self.at("WHEN") else self.expr()
        whens = []
        while self.eat("WHEN"):
            c = self.expr()
            self.expect("THEN")
            whens.append((c, self.expr()))
        else_ = self.expr() if self.eat("ELSE") else None
        self.expect("END")
        if not whens:
            raise Unsupported("CASE without WHEN")
        return Case(base, whens, else_)


def is_aggregate(f: Func) -> bool:
    if f.name in ("min", "max"):
        return f.star or len(f.args) == 1
    return f.name in _AGGS


# ====================================================================== rendering
def render(e: E) -> str:
    """SQLite SQL for a resolved expression (column references are Ref)."""
    if isinstance(e, Lit):
        return e.sql
    if isinstance(e, Param):
        return f":{e.name}"
    if isinstance(e, Ref):
        q = '"' + e.flat.replace('"', '""') + '"'
        return q if e.aff else f"(+{q})"  # no affinity: as a CTE column computed by an expression
    if isinstance(e, Col):
        raise Unsupported("internal: unresolved column")
    if isinstance(e, Func):
        if e.star:
            return f"{e.name}(*)"
        return f"{e.name}({'DISTINCT ' if e.distinct else ''}{', '.join(render(a) for a in e.args)})"
    if isinstance(e, Un):
        return f"(NOT {render(e.e)})" if e.op == "NOT" else f"({e.op}{render(e.e)})"
    if isinstance(e, Bin):
        return f"({render(e.l)} {e.op} {render(e.r)})"
    if isinstance(e, Post):
        return f"({render(e.e)} {e.op})"
    if isinstance(e, Case):
        s = "CASE" + (f" {render(e.base)}" if e.base is not None else "")
        for c, v in e.whens:
            s += f" WHEN {render(c)} THEN {render(v)}"
        if e.else_ is not None:
            s += f" ELSE {render(e.else_)}"
        return s + " END"
    if isinstance(e, Cast):
        return f"CAST({render(e.e)} AS {e.type})"
    if isinstance(e, InList):
        return f"({render(e.e)} {'NOT ' if e.neg else ''}IN ({', '.join(render(i) for i in e.items)}))"
    if isinstance(e, Between):
        return f"({render(e.e)} {'NOT ' if e.neg else ''}BETWEEN {render(e.lo)} AND {render(e.hi)})"
    if isinstance(e, Like):
        s = f"({render(e.e)} {'NOT ' if e.neg else ''}{e.op} {render(e.pat)}"
        return s + (f" ESCAPE {render(e.esc)})" if e.esc is not None else ")")
    if isinstance(e, Paren):
        return f"({render(e.e)})"
    if isinstance(e, Sub):
        raise Unsupported("internal: subquery left in an expression")
    raise Unsupported(f"internal: {type(e).__name__}")


def render_renamed(e: E, rename: dict[str, str]) -> str:
    """render() with parameters renamed (old and new values of one parameter bound in the same statement)."""
    return render(walk(e, lambda x: Param(rename[x.name]) if isinstance(x, Param) and x.name in rename else None))


def params_of(e: E) -> set[str]:
    return {x.name for x in nodes(e) if isinstance(x, Param)}


def affinity(e: E) -> str | None:
    """SQLite affinity of an expression: a bare column keeps its column's; CAST has its type's; else none."""
    while isinstance(e, Paren):
        e = e.e
    if isinstance(e, Ref):
        return e.aff
    if isinstance(e, Cast):
        return type_affinity(e.type)
    return None


def type_affinity(t: str) -> str | None:
    t = t.upper()
    if "INT" in t:
        return "INTEGER"
    if any(x in t for x in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if "BLOB" in t or not t:
        return None
    if any(x in t for x in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def walk(e, fn):
    """Rebuild an expression bottom-up: fn(node) returns a replacement or None (keep, recurse)."""
    r = fn(e)
    if r is not None:
        return r
    if isinstance(e, Func):
        return Func(e.name, [walk(a, fn) for a in e.args], e.distinct, e.star)
    if isinstance(e, Un):
        return Un(e.op, walk(e.e, fn))
    if isinstance(e, Bin):
        return Bin(e.op, walk(e.l, fn), walk(e.r, fn))
    if isinstance(e, Post):
        return Post(e.op, walk(e.e, fn))
    if isinstance(e, Case):
        return Case(None if e.base is None else walk(e.base, fn), [(walk(c, fn), walk(v, fn)) for c, v in e.whens],
                    None if e.else_ is None else walk(e.else_, fn))
    if isinstance(e, Cast):
        return Cast(walk(e.e, fn), e.type)
    if isinstance(e, InList):
        return InList(walk(e.e, fn), [walk(i, fn) for i in e.items], e.neg)
    if isinstance(e, Between):
        return Between(walk(e.e, fn), walk(e.lo, fn), walk(e.hi, fn), e.neg)
    if isinstance(e, Like):
        return Like(walk(e.e, fn), e.op, walk(e.pat, fn), None if e.esc is None else walk(e.esc, fn), e.neg)
    if isinstance(e, Paren):
        return Paren(walk(e.e, fn))
    return e


def nodes(e):
    out = []

    def fn(x):
        out.append(x)
        return None
    walk(e, fn)
    return out


# ====================================================================== algebra


@dataclass
class Node:
    cols: list = field(default_factory=list)     # flat output column names
    aff: dict = field(default_factory=dict)      # flat name -> affinity | None

    @property
    def children(self) -> list:
        return []

    def label(self) -> str:
        return type(self).__name__


@dataclass
class Scan(Node):
    table: str = ""
    src_cols: list = field(default_factory=list)  # the input table's columns, in cols order


@dataclass
class Select(Node):
    child: Node = None
    pred: str = ""
    pexpr: object = None                          # the resolved predicate (for rendering it with renamed parameters)

    @property
    def children(self):
        return [self.child]


@dataclass
class Project(Node):
    child: Node = None
    exprs: list = field(default_factory=list)     # SQL per output column

    @property
    def children(self):
        return [self.child]


@dataclass
class Distinct(Node):
    child: Node = None

    @property
    def children(self):
        return [self.child]


@dataclass
class Join(Node):
    left: Node = None
    right: Node = None
    kind: str = "inner"                           # inner | left
    cond: str | None = None
    scalar: bool = False                          # right side is a scalar subquery (at most one row)

    @property
    def children(self):
        return [self.left, self.right]


@dataclass
class Aggregate(Node):
    child: Node = None
    groups: list = field(default_factory=list)    # SQL of the group expressions (outputs cols[:len(groups)])
    aggs: list = field(default_factory=list)      # SQL of the aggregate expressions

    @property
    def children(self):
        return [self.child]


@dataclass
class Union(Node):
    parts: list = field(default_factory=list)

    @property
    def children(self):
        return list(self.parts)


def describe(n: Node, depth=0) -> str:
    extra = {Scan: lambda x: x.table, Select: lambda x: x.pred, Join: lambda x: f"{x.kind} {x.cond or ''}",
             Aggregate: lambda x: f"by {x.groups} {x.aggs}", Project: lambda x: ", ".join(x.exprs)}
    s = "  " * depth + n.label() + " " + (extra.get(type(n), lambda x: "")(n)) + "\n"
    for c in n.children:
        s += describe(c, depth + 1)
    return s


class _Scope:
    """Columns visible in a SELECT block: [(alias lower, name lower, written name, flat, affinity)]."""

    def __init__(self, entries, outer=None):
        self.entries = entries
        self.outer = outer
        self.outer_used = []

    def lookup(self, qual, name):
        q = qual.lower() if qual else None
        n = name.lower()
        hits = [e for e in self.entries if e[1] == n and (q is None or e[0] == q)]
        if len(hits) > 1:
            raise Unsupported("ambiguous column name")
        if hits:
            return Ref(hits[0][3], hits[0][4])
        if q is not None and not any(e[0] == q for e in self.entries) and self.outer is None:
            raise Unsupported("unknown table qualifier")
        return None


class Builder:
    """Builds the operator tree of one SQL statement over input tables {name: {col: affinity}}."""

    def __init__(self, inputs: dict[str, dict[str, str | None]]):
        self.inputs = {k.lower(): (k, v) for k, v in inputs.items()}
        self.params: set[str] = set()
        self._ids = itertools.count(1)  # per statement: the same SQL always yields the same operator tree

    def build(self, sql: str) -> tuple[Node, list[str]]:
        q = Parser(sql).parse()
        node, names = self.query(q, {}, None)
        if len({n.lower() for n in names}) != len(names):
            raise Unsupported("duplicate output column names")
        return node, names

    # -- queries
    def query(self, q: Query, ctes: dict, outer) -> tuple[Node, list[str]]:
        env = dict(ctes)
        for name, cq in q.ctes.items():
            env[name] = (cq, dict(env))  # a CTE sees the CTEs before it
        parts = [self.block(b, env, outer) for b in q.blocks]
        node, names = parts[0]
        if len(parts) > 1:
            if any(len(p[1]) != len(names) for p in parts):
                raise Unsupported("UNION ALL members with different numbers of columns")
            node = Union(cols=list(node.cols), aff={c: None for c in node.cols}, parts=[p[0] for p in parts])
            # positional: every part's rows are read in its own column order
        return node, names

    def relation(self, ref, env, outer) -> tuple[Node, list]:
        """A FROM item -> (node, scope entries)."""
        if isinstance(ref, TableRef):
            lname = ref.name.lower()
            alias = ref.alias.lower()
            uid = next(self._ids)
            if lname in env:
                cq, cenv = env[lname]
                node, names = self.query(cq, cenv, None)
                return self._rename(node, names, alias, uid)
            if lname not in self.inputs:
                raise Unsupported(f"unknown table {ref.name}")
            tname, cols = self.inputs[lname]
            flat = [f"{alias}#{uid}.{c}" for c in cols]
            node = Scan(cols=flat, aff={f: a for f, a in zip(flat, cols.values())}, table=tname, src_cols=list(cols))
            return node, [(alias, c.lower(), c, f, a) for f, (c, a) in zip(flat, cols.items())]
        if isinstance(ref, SubqRef):
            node, names = self.query(ref.q, env, None)
            return self._rename(node, names, ref.alias.lower(), next(self._ids))
        if isinstance(ref, JoinRef):
            ln, le = self.relation(ref.left, env, outer)
            rn, re_ = self.relation(ref.right, env, outer)
            entries = le + re_
            cond = None
            if ref.on is not None:
                scope = _Scope(entries, None)
                on = self.resolve(ref.on, scope, env, allow_sub=False)
                cond = render(on)
            node = Join(cols=ln.cols + rn.cols, aff={**ln.aff, **rn.aff}, left=ln, right=rn,
                        kind="left" if ref.kind == "left" else "inner", cond=cond)
            return node, entries
        raise Unsupported("internal: FROM item")

    @staticmethod
    def _rename(node, names, alias, uid):
        flat = [f"{alias}#{uid}.{n}" for n in names]
        exprs = [render(Ref(c, node.aff.get(c))) for c in node.cols]
        p = Project(cols=flat, aff={f: node.aff.get(c) for f, c in zip(flat, node.cols)}, child=node, exprs=exprs)
        return p, [(alias, n.lower(), n, f, p.aff[f]) for n, f in zip(names, flat)]

    # -- one SELECT block
    def block(self, b: SelectBlock, env, outer, scalar=False) -> tuple[Node, list[str]]:
        if b.from_ is None:
            raise Unsupported("SELECT without FROM")
        node, entries = self.relation(b.from_, env, outer)
        scope = _Scope(entries, outer)
        aggregated = bool(b.group_by) or b.having is not None or any(
            not isinstance(it, Star) and any(isinstance(x, Func) and is_aggregate(x) for x in nodes(it))
            for it, _, _ in b.items)
        subs = []  # (Sub, replacement) collected while resolving WHERE / select list

        def sub_hook(sub: Sub, where: str):
            if aggregated and where != "where":
                raise Unsupported("a scalar subquery in the select list or HAVING of a grouped query")
            return self._subquery(sub, scope, env, subs)

        where = self.resolve(b.where, scope, env, sub_hook=sub_hook, place="where") if b.where is not None else None
        items = []
        for it, alias, written in b.items:
            if isinstance(it, Star):
                q = it.qual.lower() if it.qual else None
                chosen = [e for e in entries if q is None or e[0] == q]
                if not chosen:
                    raise Unsupported("unknown table in t.*")
                items += [(Ref(e[3], e[4]), e[2]) for e in chosen]
            else:
                items.append((self.resolve(it, scope, env, sub_hook=sub_hook, place="select"), alias or written))
        for sub_node, cond in subs:  # left join every subquery relation before the selection
            node = Join(cols=node.cols + sub_node.cols, aff={**node.aff, **sub_node.aff}, left=node, right=sub_node,
                        kind="left", cond=cond, scalar=cond is None)
        if where is not None:
            node = Select(cols=list(node.cols), aff=dict(node.aff), child=node, pred=render(where), pexpr=where)
        if aggregated:
            node, items = self._aggregate(node, b, items, scope, env)
        names = [n for _, n in items]
        if not scalar and any(n is None for n in names):
            raise Unsupported("an output expression without an alias (its column name is SQLite's choice)")
        flat = [f"__o{next(self._ids)}" for _ in items]
        node = Project(cols=flat, aff={f: affinity(e) for f, (e, _) in zip(flat, items)}, child=node,
                       exprs=[render(e) for e, _ in items])
        if b.distinct:
            node = Distinct(cols=list(node.cols), aff=dict(node.aff), child=node)
        return node, names

    def _aggregate(self, node, b, items, scope, env):
        groups = [self.resolve(g, scope, env) for g in b.group_by]
        having = self.resolve(b.having, scope, env) if b.having is not None else None
        gkeys = [render(g) for g in groups]
        aggs: list[str] = []
        gflat = [f"__g{next(self._ids)}" for _ in groups]
        aflat: list[str] = []

        def lift(e):
            """Replace aggregates and group expressions by references to γ's outputs."""
            def fn(x):
                if isinstance(x, Func) and is_aggregate(x):
                    for a in nodes(x)[1:]:
                        if isinstance(a, Func) and is_aggregate(a):
                            raise Unsupported("nested aggregate")
                    s = render(x)
                    if s not in aggs:
                        aggs.append(s)
                        aflat.append(f"__a{next(self._ids)}")
                    return Ref(aflat[aggs.index(s)], None)
                if not isinstance(x, (Lit, Param)):
                    s = render(x)
                    if s in gkeys:
                        g = gkeys.index(s)
                        return Ref(gflat[g], affinity(groups[g]))
                if isinstance(x, Ref):
                    raise Unsupported("a column that is neither grouped nor aggregated (SQLite picks an arbitrary row)")
                return None
            return walk(e, fn)

        new_items = [(lift(e), n) for e, n in items]
        new_having = lift(having) if having is not None else None
        gnode = Aggregate(cols=gflat + aflat, aff={**{f: affinity(g) for f, g in zip(gflat, groups)},
                                                   **{f: None for f in aflat}},
                          child=node, groups=gkeys, aggs=aggs)
        out = gnode
        if new_having is not None:
            out = Select(cols=list(out.cols), aff=dict(out.aff), child=out, pred=render(new_having), pexpr=new_having)
        return out, new_items

    # -- scalar subqueries
    def _subquery(self, sub: Sub, scope: _Scope, env, subs: list) -> E:
        q = sub.q
        if len(q.blocks) != 1:
            raise Unsupported("a scalar subquery with UNION ALL")
        b = q.blocks[0]
        if len([1 for it, _, _ in b.items]) != 1 or isinstance(b.items[0][0], Star):
            raise Unsupported("a scalar subquery must select exactly one expression")
        inner_env = dict(env)
        for name, cq in q.ctes.items():
            inner_env[name] = (cq, dict(inner_env))
        if b.from_ is None:
            raise Unsupported("a scalar subquery without FROM")
        inode, ientries = self.relation(b.from_, inner_env, None)
        iscope = _Scope(ientries, scope)
        # split the WHERE into inner conjuncts and correlation equalities inner = outer
        conj = []

        def split(e):
            if isinstance(e, Bin) and e.op == "AND":
                split(e.l)
                split(e.r)
            else:
                conj.append(e)
        if b.where is not None:
            split(b.where)
        local, corr = [], []
        for c in conj:
            sides = self._side(c, iscope)
            if sides == "inner":
                local.append(c)
            elif isinstance(c, Bin) and c.op in ("=", "==") and {self._side(c.l, iscope), self._side(c.r, iscope)} <= {"inner", "outer", "const"} \
                    and {self._side(c.l, iscope), self._side(c.r, iscope)} >= {"inner", "outer"}:
                il, ol = (c.l, c.r) if self._side(c.l, iscope) == "inner" else (c.r, c.l)
                corr.append((il, ol))
            else:
                raise Unsupported("a correlated subquery whose correlation is not an equality with an outer column")
        if corr and (b.group_by or b.having is not None or b.distinct):
            raise Unsupported("a correlated subquery with GROUP BY / HAVING / DISTINCT")
        item = b.items[0][0]
        if self._side(item, iscope) == "outer":
            raise Unsupported("a subquery selecting an outer column")
        if corr and not any(isinstance(x, Func) and is_aggregate(x) for x in nodes(item)):
            raise Unsupported("a correlated subquery that does not aggregate (more than one row possible)")
        if corr:
            iscope0 = _Scope(ientries, None)
            node = inode
            if local:
                w = local[0]
                for c in local[1:]:
                    w = Bin("AND", w, c)
                wr = self.resolve(w, iscope0, env)
                node = Select(cols=list(node.cols), aff=dict(node.aff), child=node, pred=render(wr), pexpr=wr)
            item_r = self.resolve(item, iscope0, env)
            grouped = SelectBlock(False, [], None, None, [il for il, _ in corr], None)
            agg_node, agg_items = self._aggregate(node, grouped, [(item_r, "__v")], iscope0, env)
            # γ outputs the group keys first: project keys, the value and a "matched" marker
            gref = [Ref(c, agg_node.aff.get(c)) for c in agg_node.cols[:len(corr)]]
            kflat = [f"__k{next(self._ids)}" for _ in corr]
            vflat, hflat = f"__v{next(self._ids)}", f"__h{next(self._ids)}"
            pnode = Project(cols=kflat + [vflat, hflat],
                            aff={**{k: affinity(g) for k, g in zip(kflat, gref)}, vflat: None, hflat: None},
                            child=agg_node, exprs=[render(g) for g in gref] + [render(agg_items[0][0]), "1"])
            outer_exprs = [self.resolve(ol, scope, env) for _, ol in corr]
            cond = " AND ".join(f"({render(o)} = {render(Ref(k, pnode.aff[k]))})" for o, k in zip(outer_exprs, kflat))
            subs.append((pnode, cond))
            # no inner row for this outer row: the aggregate over no rows (COUNT -> 0, the "COUNT bug")
            return Case(None, [(Post("ISNULL", Ref(hflat, None)), _empty_value(item_r))], Ref(vflat, None))
        # uncorrelated: the relation of the subquery, at most one row, joined with ON 1
        node, names = self.block(b, inner_env, None, scalar=True)
        vflat = f"__s{next(self._ids)}"
        pnode = Project(cols=[vflat], aff={vflat: node.aff.get(node.cols[0])}, child=node,
                        exprs=[render(Ref(node.cols[0], node.aff.get(node.cols[0])))])
        subs.append((pnode, None))
        return Ref(vflat, pnode.aff[vflat])

    def _side(self, e, iscope: _Scope) -> str:
        """inner | outer | const | mixed: which scope the columns of e come from."""
        kinds = set()
        for x in nodes(e):
            if isinstance(x, Sub):
                raise Unsupported("a nested subquery inside a subquery")
            if isinstance(x, Col):
                if iscope.lookup(x.qual, x.name) is not None:
                    kinds.add("inner")
                elif iscope.outer is not None and iscope.outer.lookup(x.qual, x.name) is not None:
                    kinds.add("outer")
                else:
                    raise Unsupported("unknown column")
        if not kinds:
            return "const"
        return kinds.pop() if len(kinds) == 1 else "mixed"

    # -- names
    def resolve(self, e, scope: _Scope, env, sub_hook=None, place="", allow_sub=True):
        def fn(x):
            if isinstance(x, Col):
                r = scope.lookup(x.qual, x.name)
                if r is None:
                    if scope.outer is not None and scope.outer.lookup(x.qual, x.name) is not None:
                        raise Unsupported("a correlated reference outside a subquery's WHERE equality")
                    raise Unsupported("unknown column")
                return r
            if isinstance(x, Param):
                self.params.add(x.name)
                return x
            if isinstance(x, Sub):
                if sub_hook is None or not allow_sub:
                    raise Unsupported("a scalar subquery here (only in WHERE and in the select list)")
                return sub_hook(x, place)
            return None
        return walk(e, fn)


def _empty_value(item: E) -> E:
    """The value of an aggregate-only expression over no rows: COUNT -> 0, total() -> 0.0, others NULL."""
    def fn(x):
        if isinstance(x, Func) and is_aggregate(x):
            return Lit("0") if x.name == "count" else Lit("0.0") if x.name == "total" else Lit("NULL")
        if isinstance(x, Ref):
            raise Unsupported("a correlated subquery selecting a non-aggregated column")
        return None
    return walk(item, fn)


def compile_sql(sql: str, inputs: dict[str, dict[str, str | None]]) -> tuple[Node, list[str], set[str]]:
    """(root operator, output column names, parameters used). Raises Unsupported."""
    b = Builder(inputs)
    node, names = b.build(sql)
    return node, names, b.params
