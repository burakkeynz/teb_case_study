"""Çözümlenmiş sorgudaki kolonların CTE ve alt sorgulardan geçerek nereden geldiğini izler."""

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

_SUMS = {"sum", "total", "avg"}
AGGREGATES = {*_SUMS, "min", "max", "count"}
# İçindeki değerin işaretini koruyan işlevler. İkinci gruptakilerin yalnız ilk girdisi değerdir.
_SIGN_KEEPING = {*_SUMS, "min", "max", "coalesce", "ifnull"}
_SIGN_KEEPING_FIRST = {"round", "nullif"}
EQUALITIES = (exp.EQ, exp.Is, exp.NullSafeEQ)
_WRAPPERS = (exp.Paren, exp.Alias, exp.Cast, exp.Subquery, exp.Filter, exp.Window)

# +1: değer sonuca eklenir, -1: sonuçtan düşülür, None: belirlenemedi.
Sign = int | None


# Dallanan bir CTE zincirinde yol sayısı üstel büyür.
_MAX_LEAVES = 500

# Bir anahtar bilindiğinde hangi tablolardaki satır tek başına belli olur? customer_id bir
# müşteriyi belirler ama o müşterinin hangi siparişi olduğunu belirlemez.
TABLES_OF_KEY = {
    "category_id": {"categories"},
    "customer_id": {"customers"},
    "product_id": {"products", "categories"},
    "order_id": {"orders", "customers"},
    "order_item_id": {"order_items", "orders", "customers", "products", "categories"},
    "return_id": {
        "returns", "order_items", "orders", "customers", "products", "categories",
    },
}  # fmt: skip
KEY_OF_TABLE = {
    "categories": "category_id",
    "customers": "customer_id",
    "products": "product_id",
    "orders": "order_id",
    "order_items": "order_item_id",
    "returns": "return_id",
}


class RowLink(IntEnum):
    """Bir koşulun ölçülen satırla ilişkisi. Büyük değer daha zayıf bağdır."""

    # Koşul ölçülen satırın kendisini eler.
    OWN = 0
    # Bağ kuruluyor ama NOT veya OR yüzünden etkisi kesin değil.
    UNCLEAR = 1
    # Koşul satırı değil, ait olduğu müşteri veya ürün grubunu seçer.
    GROUP = 2


# Bir SELECT ve içindeki tablo takma adı.
_Node = tuple[int, str]


@dataclass(frozen=True, slots=True)
class Leaf:
    """Bir sonucun okunduğu tablo kolonu ve oraya kadar geçilen SELECT'ler.

    COUNT(*) için kolon adı "orders.*" biçimindedir. sources, her SELECT'te değerin hangi
    takma addan okunduğudur.
    """

    name: str
    selects: tuple[exp.Select, ...]
    sources: tuple[str, ...]

    @property
    def table(self) -> str:
        return self.name.split(".")[0]


class QueryColumns:
    """Çözümlenmiş sorgudaki kolonların hangi tablo kolonundan geldiğini izler."""

    def __init__(self, tree: exp.Expr) -> None:
        self.tree = tree
        self._sources: dict[int, exp.Expr | Scope] = {}
        self._scopes: dict[int, Scope] = {}
        self._results: dict[tuple[str, int], Any] = {}
        self._links: dict[tuple[tuple[_Node, ...], frozenset[str]], dict[_Node, RowLink]] = {}
        for scope in traverse_scope(tree):
            self._scopes[id(scope.expression)] = scope
            for column in scope.columns:
                source = scope.sources.get(column.table)
                if source is not None:
                    self._sources.setdefault(id(column), source)

    def uses_of(self, name: str) -> list[exp.Column]:
        """name kolonunun değişmeden taşındığı bütün başvurular, CTE'lerin dışındakiler dahil."""
        return [
            column
            for column in self.tree.find_all(exp.Column)
            if name in self._trace(column, through_expressions=False, visited=set())
        ]

    def origins(self, node: exp.Expr) -> set[str]:
        """İfadenin değerini oluşturan tablo kolonları. Filtrede geçenler sayılmaz."""
        names: set[str] = set()
        visited: set[tuple[int, str]] = set()
        for column in node.find_all(exp.Column):
            if not is_in_condition(column, node):
                names |= self._trace(column, through_expressions=True, visited=visited)
        return names

    def outputs(self) -> list[exp.Expr]:
        """Sorgu sonucundaki kolonların ifadeleri."""
        return [projection for select in _selects(self.tree) for projection in select.selects]

    def output_columns(self) -> list[list[exp.Expr]]:
        """Her sonuç kolonunun ifadelerini verir. UNION'da parça başına bir ifade bulunur."""
        parts = [select.selects for select in _selects(self.tree)]
        return [list(column) for column in zip(*parts, strict=False)]

    def output_origins(self) -> list[set[str]]:
        """Sonuçtaki her kolon için origins."""
        return [self.origins(projection) for projection in self.outputs()]

    def signs_of(self, node: exp.Expr, name: str) -> set[Sign]:
        """name kolonu ifadenin değerine hangi işaretlerle giriyor?"""
        signs: set[Sign] = set()
        visited: set[tuple[int, str, Sign]] = set()
        pending: list[tuple[exp.Expr, Sign]] = [(node, 1)]
        while pending:
            part, sign = pending.pop()
            if not isinstance(part, exp.Column):
                for child, effect in self._signed_parts(part):
                    pending.append((child, sign and effect and sign * effect))
                continue
            source = self._sources.get(id(part))
            if isinstance(source, exp.Table):
                if f"{source.name}.{part.name}" == name:
                    signs.add(sign)
            elif isinstance(source, Scope) and (id(source), part.name, sign) not in visited:
                visited.add((id(source), part.name, sign))
                pending += [(item, sign) for item in _projections(source.expression, part.name)]
        return signs

    def has_row_labels(self) -> bool:
        """UNION parçalarını 'satış' ve 'iade' gibi sabitlerle ayıran bir kolon kullanılıyor mu?"""
        for column in self.tree.find_all(exp.Column):
            source = self._sources.get(id(column))
            if not isinstance(source, Scope):
                continue
            projections = list(_projections(source.expression, column.name))
            if all(isinstance(item, exp.Literal) for item in projections):
                if len({item.name for item in projections}) > 1:
                    return True
        return False

    def counts_and_sums(self) -> list[exp.Anonymous]:
        """Satır sayımına veya koşullu sayıma katılabilecek ifadeler."""
        return [
            node
            for node in self.tree.find_all(exp.Anonymous)
            if node.name.lower() in {"count", "sum", "total"}
        ]

    def sums_of(self, name: str) -> list[exp.Expr]:
        """Değeri name kolonuna dayanan toplama işlevleri."""
        return [
            node
            for node in self.tree.find_all(exp.Anonymous)
            if node.name.lower() in _SUMS and name in self.origins(node)
        ]

    def table_columns(self, node: exp.Expr, select: exp.Expr | None) -> set[str]:
        """İfadede, iç sorgular hariç, doğrudan tablodan okunan kolonlar."""
        names = set()
        for column in node.find_all(exp.Column):
            source = self._sources.get(id(column))
            if isinstance(source, exp.Table) and column.find_ancestor(exp.Select) is select:
                names.add(f"{source.name}.{column.name}")
        return names

    def projections_of(self, column: exp.Column) -> list[exp.Expr]:
        """Kolon bir CTE veya alt sorgudan geliyorsa onu üreten ifadeler."""
        source = self._sources.get(id(column))
        if not isinstance(source, Scope):
            return []
        return list(_projections(source.expression, column.name))

    def origins_along(self, column: exp.Column, path: Sequence[exp.Select]) -> set[str]:
        """origins gibidir ama UNION'da yalnız path'in geçtiği parçaları izler.

        Satış ve iade tek bir "gün" kolonunda birleşebilir. Hangisinin tarihi olduğu, tutarın
        hangi parçadan geldiğine bağlıdır.
        """
        names: set[str] = set()
        pending = [column]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if id(current) in visited:
                continue
            visited.add(id(current))
            on_path = [
                projection
                for projection in self.projections_of(current)
                if any(projection.find_ancestor(exp.Select) is select for select in path)
            ]
            if not on_path:
                names |= self.origins(current)
            for projection in on_path:
                pending += projection.find_all(exp.Column)
        return names

    def once[T](self, purpose: str, node: exp.Expr, compute: Callable[[], T | None]) -> T | None:
        """compute'u her ifade için bir kez çalıştırır.

        Dallanan bir CTE zincirinde aynı ifadeye üstel sayıda yoldan ulaşılır.
        """
        key = (purpose, id(node))
        if key not in self._results:
            self._results[key] = None  # Kendine dönen bir zincir belirsiz sayılır.
            self._results[key] = compute()
        result: T | None = self._results[key]
        return result

    def table_column(self, column: exp.Column) -> str | None:
        """Kolon doğrudan tablodan okunuyorsa "tablo.kolon" adı."""
        source = self._sources.get(id(column))
        return f"{source.name}.{column.name}" if isinstance(source, exp.Table) else None

    def output_leaves(self) -> list[Leaf] | None:
        """Her çıktı için kaynak kolonları bul. Tek eksik kaynakta kısmi kanıt kullanma."""
        leaves: list[Leaf] = []
        for output in self.outputs():
            column_leaves = self.leaves(output)
            if column_leaves is None:
                return None
            leaves.extend(column_leaves)
        return leaves

    def leaves(self, node: exp.Expr) -> list[Leaf] | None:
        """İfadenin dayandığı tablo kolonları. İzlenecek yol çok fazlaysa None."""
        leaves: list[Leaf] = []
        pending: list[tuple[exp.Expr, tuple[exp.Select, ...], tuple[str, ...]]] = [(node, (), ())]
        while pending:
            if len(leaves) + len(pending) > _MAX_LEAVES:
                return None
            part, parent_path, read_from = pending.pop()
            for item in part.find_all(exp.Column, exp.Star):
                select = item.find_ancestor(exp.Select)
                if select is None or is_in_condition(item, part):
                    continue
                path = (*parent_path, select)
                if isinstance(item, exp.Star):
                    leaves += self.counted_rows(select, path, read_from)
                    continue
                if not isinstance(item, exp.Column):
                    continue
                name = self.table_column(item)
                sources = (*read_from, item.table)
                if name is not None:
                    leaves.append(Leaf(name, path, sources))
                for projection in self.projections_of(item):
                    inner = projection.find_ancestor(exp.Select)
                    if not any(inner is visited for visited in path):  # Özyinelemeli CTE
                        pending.append((projection, path, sources))
        return leaves

    def counted_rows(
        self, select: exp.Select, path: tuple[exp.Select, ...], read_from: tuple[str, ...] = ()
    ) -> list[Leaf]:
        """COUNT(*) hangi tablonun satırlarını sayıyor?"""
        source = self.row_source(select)
        origin = select.args.get("from_")
        sources = (*read_from, origin.this.alias_or_name if origin else "")
        if isinstance(source, exp.Table):
            return [Leaf(f"{source.name}.*", path, sources)]
        if not isinstance(source, Scope):
            return [Leaf("*", path, sources)]
        leaves = []
        for inner in _selects(source.expression):
            if any(inner is visited for visited in path):
                return [Leaf("*", path, sources)]
            leaves += self.counted_rows(inner, (*path, inner), sources)
        return leaves

    def row_source(self, select: exp.Select) -> exp.Expr | Scope | None:
        """FROM'dan hemen sonra yazılan tablo, CTE veya alt sorgu."""
        origin = select.args.get("from_")
        scope = self._scopes.get(id(select))
        if origin is None or scope is None:
            return None
        return scope.sources.get(origin.this.alias_or_name)

    def sources_of(self, select: exp.Select) -> list[exp.Expr | Scope | None]:
        """FROM ve JOIN ile okunan tablolar, CTE'ler ve alt sorgular."""
        scope = self._scopes.get(id(select))
        return [scope.sources.get(name) if scope else None for name in _source_names(select)]

    def steps_of(self, value: exp.Expr) -> list[exp.Expr]:
        """İfade ve onu besleyen CTE ifadeleri."""
        steps: list[exp.Expr] = []
        pending = [value]
        while pending and len(steps) < 100:
            step = pending.pop()
            if any(step is known for known in steps):
                continue
            steps.append(step)
            for column in step.find_all(exp.Column):
                pending += self.projections_of(column)
        return steps

    def aggregates_in(self, value: exp.Expr) -> set[str]:
        """İfadenin hesabında, CTE'ler dahil, kullanılan toplama işlevleri."""
        return {
            node.name.lower()
            for step in self.steps_of(value)
            for node in step.find_all(exp.Anonymous)
            if node.name.lower() in AGGREGATES
        }

    def link_of(self, leaf: Leaf, column: exp.Column, table: str) -> RowLink | None:
        """column üzerindeki koşul, leaf'in okunduğu satırla nasıl ilişkili?

        table, column değerinin geldiği tablodur. Ayrı bir alt sorgu veya
        tanınmayan bir eşleştirme yüzünden anahtarla bağ kurulamazsa None döner.
        """
        measured = {KEY_OF_TABLE.get(leaf.table, ""), leaf.name.partition(".")[2]}
        keys = {key for key, tables in TABLES_OF_KEY.items() if table in tables}
        anchors = [(id(s), source) for s, source in zip(leaf.selects, leaf.sources, strict=True)]
        links = self._links_from(tuple(anchors), frozenset(keys | (measured & {*TABLES_OF_KEY})))
        return links.get((id(column.find_ancestor(exp.Select)), column.table))

    def _links_from(
        self, anchors: tuple[_Node, ...], row_keys: frozenset[str]
    ) -> dict[_Node, RowLink]:
        """Ölçülen satırdan anahtar eşitlikleriyle ulaşılan tablolar ve en güçlü bağları."""
        if (anchors, row_keys) in self._links:
            return self._links[anchors, row_keys]
        links: dict[_Node, RowLink] = {}
        pending: dict[RowLink, list[_Node]] = {link: [] for link in RowLink}
        pending[RowLink.OWN] += anchors
        for link in RowLink:
            while pending[link]:
                node = pending[link].pop()
                if node in links:
                    continue
                links[node] = link
                for neighbour, key, step in self._steps().get(node, []):
                    step = step if key in row_keys else RowLink.GROUP
                    pending[max(link, step)].append(neighbour)
        self._links[anchors, row_keys] = links
        return links

    def _steps(self) -> dict[_Node, list[tuple[_Node, str, RowLink]]]:
        """Takma adları birbirine bağlayan anahtar eşitlikleri, IN, EXISTS ve alt sorgular."""
        return self.once("steps", self.tree, self._find_steps) or {}

    def _find_steps(self) -> dict[_Node, list[tuple[_Node, str, RowLink]]]:
        steps: dict[_Node, list[tuple[_Node, str, RowLink]]] = {}
        for select in self.tree.find_all(exp.Select):
            pairs = [*self._matched_columns(select), *self._derived_columns(select)]
            for left, right, link in pairs:
                key = self._shared_key(left, right)
                if key is not None:
                    start, end = ((id(self._owner(side)), side.table) for side in (left, right))
                    steps.setdefault(start, []).append((end, key, link))
        return steps

    def _matched_columns(
        self, select: exp.Select
    ) -> Iterator[tuple[exp.Column, exp.Column, RowLink]]:
        """JOIN, WHERE, IN ve EXISTS ile eşleştirilen kolonlar, soldan sağa bağlarıyla."""
        holder, effect = _condition_around(select)
        pairs: list[tuple[exp.Expr, exp.Expr, RowLink | None]] = []
        if isinstance(holder, (exp.In, *EQUALITIES)):
            sides = [holder.this, holder.args.get("expression")]
            tested = next((side for side in sides if side and not side.find(exp.Select)), None)
            if tested is not None:
                pairs.append((tested.unnest(), select.selects[0].unalias(), effect))
        for equality in _row_equalities(select):
            for left, right in (
                (equality.this, equality.expression),
                (equality.expression, equality.this),
            ):
                # İlişkili alt sorgu dış satıra bağlıdır. Dış satırı ise ancak koşulda
                # kullanılıyorsa eler.
                enters = self._owner(left) is not select and self._owner(right) is select
                pairs.append((left, right, effect if enters else RowLink.OWN))
        for left, right, link in pairs:
            if link is not None and isinstance(left, exp.Column) and isinstance(right, exp.Column):
                yield left, right, link

    def _derived_columns(
        self, select: exp.Select
    ) -> Iterator[tuple[exp.Column, exp.Column, RowLink]]:
        """Eşleşmesi zorunlu CTE ve alt sorguların kolonları ve içeride okundukları yer."""
        columns = [
            column for column in select.find_all(exp.Column) if self._owner(column) is select
        ]
        required_sources = {*_required_sources(select)}
        for column in columns:
            if column.table in required_sources:
                for projection in self.projections_of(column):
                    is_plain = isinstance(self._sources[id(column)].expression, exp.Select)
                    if is_plain and isinstance(projection, exp.Column):
                        yield column, projection, RowLink.OWN

    def _shared_key(self, left: exp.Column, right: exp.Column) -> str | None:
        """İki kolon da aynı tablo anahtarını değişmeden taşıyorsa anahtarın adı."""
        names: set[str] = set()
        for side in (left, right):
            origins = self._trace(side, through_expressions=False, visited=set())
            if not origins:
                return None
            names.update(name.partition(".")[2] for name in origins)
        if len(names) != 1:
            return None
        key = names.pop()
        return key if key in TABLES_OF_KEY else None

    def _owner(self, column: exp.Expr) -> exp.Select | None:
        """Kolonun takma adının tanımlandığı SELECT. İlişkili alt sorguda dıştaki SELECT olur."""
        select = column.find_ancestor(exp.Select)
        while select is not None and isinstance(column, exp.Column):
            if column.table in _source_names(select):
                return select
            select = select.find_ancestor(exp.Select)
        return None

    def _signed_parts(self, node: exp.Expr) -> list[tuple[exp.Expr, Sign]]:
        """İfadenin parçaları ve her birinin sonuca etkisi."""
        if isinstance(node, _WRAPPERS):
            return [(node.this, 1)]
        if isinstance(node, exp.Select):
            return [(item, 1) for item in node.selects]
        if isinstance(node, (exp.Add, exp.SetOperation)):
            return [(node.this, 1), (node.expression, 1)]
        if isinstance(node, exp.Sub):
            return [(node.this, 1), (node.expression, -1)]
        if isinstance(node, exp.Neg):
            return [(node.this, -1)]
        if isinstance(node, exp.Mul):
            return [
                (node.this, self._factor_sign(node.expression)),
                (node.expression, self._factor_sign(node.this)),
            ]
        if isinstance(node, exp.Div):
            # Payda tutar veya adet olduğu için eksi yazılmadıkça pozitif kabul edilir.
            effect = -1 if self._factor_sign(node.expression) == -1 else 1
            return [(node.this, effect), (node.expression, None)]
        if isinstance(node, exp.Case):
            branches = [branch.args["true"] for branch in node.args["ifs"]]
            if node.args.get("default") is not None:
                branches.append(node.args["default"])
            return [(branch, 1) for branch in branches]
        if isinstance(node, exp.Anonymous):
            if node.name.lower() in _SIGN_KEEPING:
                return [(argument, 1) for argument in node.expressions]
            if node.name.lower() in _SIGN_KEEPING_FIRST:
                return [(argument, 1) for argument in node.expressions[:1]]
        return [(child, None) for child in node.iter_expressions()]

    def _factor_sign(self, node: exp.Expr) -> Sign:
        """Çarpanın işareti. Tablolardaki adet ve tutarlar negatif değildir."""
        signs: set[int] = set()
        visited: set[tuple[int, str, int]] = set()
        pending = [(node, 1)]
        while pending:
            part, sign = pending.pop()
            if isinstance(part, exp.Neg):
                pending.append((part.this, -sign))
            elif isinstance(part, (exp.Paren, exp.Alias, exp.Cast)):
                pending.append((part.this, sign))
            elif isinstance(part, exp.Literal) and not part.is_string:
                signs.add(sign)
            elif isinstance(part, exp.Column):
                source = self._sources.get(id(part))
                if isinstance(source, exp.Table):
                    signs.add(sign)
                elif isinstance(source, Scope):
                    if (id(source), part.name, sign) not in visited:
                        visited.add((id(source), part.name, sign))
                        items = _projections(source.expression, part.name)
                        pending += [(item, sign) for item in items]
                else:
                    return None
            elif isinstance(part, exp.Anonymous) and part.name.lower() in {"coalesce", "ifnull"}:
                pending += [(argument, sign) for argument in part.expressions]
            else:
                return None
        return signs.pop() if len(signs) == 1 else None

    def _trace(
        self, column: exp.Column, through_expressions: bool, visited: set[tuple[int, str]]
    ) -> set[str]:
        source = self._sources.get(id(column))
        if isinstance(source, exp.Table):
            return {f"{source.name}.{column.name}"}
        # Her ara kolon bir kez izlenir. Böylece özyinelemeli CTE sonlanır ve kendini tekrar
        # kullanan CTE zinciri üstel büyümez.
        step = (id(source), column.name)
        if not isinstance(source, Scope) or step in visited:
            return set()
        visited.add(step)
        names: set[str] = set()
        for projection in _projections(source.expression, column.name):
            if not through_expressions and not isinstance(projection, exp.Column):
                continue
            for part in projection.find_all(exp.Column):
                if not is_in_condition(part, projection):
                    names |= self._trace(part, through_expressions, visited)
        return names


def _selects(query: exp.Expr) -> Iterator[exp.Select]:
    """Sorgunun kendisi veya UNION ile birleşen parçaları."""
    query = query.unnest()
    if isinstance(query, exp.SetOperation):
        yield from _selects(query.left)
        yield from _selects(query.right)
    elif isinstance(query, exp.Select):
        yield query


def conditions_of(select: exp.Select) -> list[exp.Expr]:
    """WHERE ve iç JOIN koşulları. Dış JOIN koşulu satır elemez, dahil edilmez."""
    conditions = []
    where = select.args.get("where")
    if where is not None:
        conditions.append(where.this)
    for join in select.args.get("joins") or []:
        if not join.side and join.args.get("on") is not None:
            conditions.append(join.args["on"])
    return conditions


def condition_parts(select: exp.Select) -> list[exp.Expr]:
    """Satırın hepsini birden sağlaması gereken koşullar."""
    parts: list[exp.Expr] = []
    pending = conditions_of(select)
    while pending:
        condition = pending.pop(0).unnest()
        if isinstance(condition, exp.And):
            pending[:0] = [condition.this, condition.expression]
        else:
            parts.append(condition)
    return parts


def _row_equalities(select: exp.Select) -> list[exp.Expr]:
    """Satırları eşleştiren eşitlikler. Dış JOIN de eşleştirir, yalnız satır elemez."""
    outer = [join.args.get("on") for join in select.args.get("joins") or [] if join.side]
    parts = [part for on in outer if on is not None for part in on.flatten()]
    parts += condition_parts(select)
    return [part.unnest() for part in parts if isinstance(part.unnest(), EQUALITIES)]


def _condition_around(select: exp.Select) -> tuple[exp.Expr | None, RowLink | None]:
    """Alt sorguyu kullanan IN, EXISTS veya eşitlik ve bunun dıştaki satıra etkisi.

    Etki None ise alt sorgu FROM, CTE veya hesap içindedir ve dıştaki satırları elemez.
    """
    holder = select.parent
    while isinstance(holder, (exp.Subquery, exp.Paren)):
        holder = holder.parent
    outer = select.find_ancestor(exp.Select)
    if not isinstance(outer, exp.Select) or not is_in_condition(select, outer):
        return holder, None
    is_required = any(part is holder for part in condition_parts(outer))
    return holder, RowLink.OWN if is_required else RowLink.UNCLEAR


def _source_names(select: exp.Select) -> list[str]:
    origin = select.args.get("from_")
    items = ([origin] if origin else []) + (select.args.get("joins") or [])
    return [item.this.alias_or_name for item in items]


def _required_sources(select: exp.Select) -> list[str]:
    """Satırları eşleşmek zorunda olan kaynakların adları."""
    joins = select.args.get("joins") or []
    names = [join.this.alias_or_name for join in joins if not join.side]
    origin = select.args.get("from_")
    if origin is not None and all(join.side in {"", "LEFT"} for join in joins):
        names.append(origin.this.alias_or_name)
    return names


def _projections(query: exp.Expr, name: str) -> Iterator[exp.Expr]:
    selects = list(_selects(query))
    if not selects or name not in selects[0].named_selects:
        return
    # UNION'da adı ilk parça verir, diğerleri sırayla eşleşir.
    position = selects[0].named_selects.index(name)
    for select in selects:
        if position < len(select.selects):
            yield select.selects[position].unalias()


def is_in_condition(column: exp.Expr, top: exp.Expr) -> bool:
    """Kolon top içinde bir WHERE, HAVING veya ON koşulunda mı geçiyor?"""
    child = column
    while child is not top and child.parent is not None:
        node = child.parent
        if isinstance(node, (exp.Where, exp.Having)):
            return True
        # JOIN (SELECT ...) içindeki hesap koşul değildir, yalnız ON koşuldur.
        if isinstance(node, exp.Join) and child is not node.this:
            return True
        child = node
    return False
