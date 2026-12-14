from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any

from pymongo.database import Database
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, False_, Null, True_, UnaryExpression
from sqlalchemy.sql import operators

logger = logging.getLogger("fintax.mongo_orm")


def _to_mongo_val(val: Any) -> Any:
    if isinstance(val, True_):
        return True
    if isinstance(val, False_):
        return False
    if isinstance(val, Null):
        return None
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, dict):
        return {str(k): _to_mongo_val(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_to_mongo_val(v) for v in val]
    return val


def _from_mongo_val(col: Any, val: Any) -> Any:
    if val is None:
        return None
    type_name = type(col.type).__name__.upper()
    if "UUID" in type_name and isinstance(val, str):
        try:
            return uuid.UUID(val)
        except Exception:
            return val
    if "DATETIME" in type_name:
        if isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                return val
        if isinstance(val, datetime) and val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
    return val


def _apply_defaults(model_cls: type, obj: Any) -> None:
    mapper = sa_inspect(model_cls)
    for col in mapper.columns:
        cur = getattr(obj, col.key, None)
        if cur is None and col.default is not None:
            arg = col.default.arg
            if callable(arg):
                try:
                    val = arg()
                except TypeError:
                    val = arg(None)
            else:
                val = arg
            setattr(obj, col.key, val)
        elif cur is None and col.server_default is not None:
            type_name = type(col.type).__name__.upper()
            if "DATETIME" in type_name:
                setattr(obj, col.key, datetime.now(timezone.utc))


def _serialize_instance(obj: Any) -> dict[str, Any]:
    mapper = sa_inspect(type(obj))
    doc: dict[str, Any] = {}
    for col in mapper.columns:
        doc[col.key] = _to_mongo_val(getattr(obj, col.key, None))
    pk_key = mapper.primary_key[0].key
    pk_val = doc.get(pk_key)
    if pk_val is not None:
        doc["_id"] = str(pk_val)
    return doc


def _hydrate_instance(model_cls: type, doc: dict[str, Any]) -> Any:
    mapper = sa_inspect(model_cls)
    obj = model_cls()
    for col in mapper.columns:
        if col.key in doc:
            setattr(obj, col.key, _from_mongo_val(col, doc[col.key]))
        else:
            setattr(obj, col.key, None)
    return obj


def _col_name_from_expr(expr: Any) -> str | None:
    if hasattr(expr, "key") and isinstance(expr.key, str):
        return expr.key
    if hasattr(expr, "name") and isinstance(expr.name, str):
        return expr.name
    return None


def _like_to_regex(pattern: str, case_insensitive: bool = False) -> dict[str, Any]:
    escaped = re.escape(pattern).replace(r"\%", ".*").replace(r"\_", ".")
    opts = "i" if case_insensitive else ""
    res: dict[str, Any] = {"$regex": f"^{escaped}$"}
    if opts:
        res["$options"] = opts
    return res


def _expr_to_mongo_filter(expr: Any) -> dict[str, Any]:
    if expr is None:
        return {}
    if isinstance(expr, BooleanClauseList):
        sub = [_expr_to_mongo_filter(c) for c in expr.clauses]
        sub = [s for s in sub if s]
        if not sub:
            return {}
        if len(sub) == 1:
            return sub[0]
        if expr.operator is operators.or_:
            return {"$or": sub}
        return {"$and": sub}

    if isinstance(expr, BinaryExpression):
        left_col = _col_name_from_expr(expr.left)
        right_val = getattr(expr.right, "value", expr.right)
        if hasattr(expr.right, "effective_value"):
            right_val = expr.right.effective_value
        right_val = _to_mongo_val(right_val)

        if not left_col:
            return {}

        op = expr.operator
        if op is operators.eq or op is operators.is_:
            return {left_col: right_val}
        if op is operators.ne or op is operators.is_not:
            return {left_col: {"$ne": right_val}}
        if op is operators.gt:
            return {left_col: {"$gt": right_val}}
        if op is operators.ge:
            return {left_col: {"$gte": right_val}}
        if op is operators.lt:
            return {left_col: {"$lt": right_val}}
        if op is operators.le:
            return {left_col: {"$lte": right_val}}
        if op is operators.in_op:
            vals = [_to_mongo_val(v) for v in (right_val or [])]
            return {left_col: {"$in": vals}}
        if op is operators.not_in_op:
            vals = [_to_mongo_val(v) for v in (right_val or [])]
            return {left_col: {"$nin": vals}}
        if op is operators.ilike_op:
            return {left_col: _like_to_regex(str(right_val or ""), case_insensitive=True)}
        if op is operators.like_op:
            return {left_col: _like_to_regex(str(right_val or ""), case_insensitive=False)}
        if op is operators.contains_op:
            return {left_col: {"$regex": re.escape(str(right_val or ""))}}
        if op is operators.icontains_op:
            return {left_col: {"$regex": re.escape(str(right_val or "")), "$options": "i"}}

    # Fallback for custom/unary expressions (e.g. ~Model.col or ~Model.col.in_(...))
    if isinstance(expr, UnaryExpression) and expr.operator is operators.inv:
        if isinstance(expr.element, BinaryExpression) and expr.element.operator is operators.in_op:
            left_col = _col_name_from_expr(expr.element.left)
            right_val = getattr(expr.element.right, "value", expr.element.right)
            if hasattr(expr.element.right, "effective_value"):
                right_val = expr.element.right.effective_value
            if left_col:
                return {left_col: {"$nin": [_to_mongo_val(v) for v in (right_val or [])]}}
        col_name = _col_name_from_expr(expr.element)
        if col_name:
            return {col_name: {"$ne": True}}

    return {}


class MongoQuery:
    def __init__(self, session: "MongoSession", *entities: Any):
        self.session = session
        self.entities = entities
        first = entities[0]
        self.model_cls = first.class_ if hasattr(first, "class_") else first
        self.col_attrs = [
            e for e in entities if not hasattr(e, "__tablename__") and hasattr(e, "key")
        ]
        if self.col_attrs and hasattr(self.col_attrs[0], "class_"):
            self.model_cls = self.col_attrs[0].class_
        self._filters: list[dict[str, Any]] = []
        self._order_by: list[tuple[str, int]] = []
        self._limit: int | None = None
        self._offset: int | None = None
        self._distinct: bool = False
        self._joins: list[tuple[type, Any]] = []

    def _collection(self):
        return self.session._mongo_db[self.model_cls.__tablename__]

    def filter(self, *criteria: Any) -> "MongoQuery":
        for crit in criteria:
            if crit is True or crit is None:
                continue
            if crit is False:
                self._filters.append({"_id": "__never__"})
                continue
            f = _expr_to_mongo_filter(crit)
            if f:
                self._filters.append(f)
        return self

    def filter_by(self, **kwargs: Any) -> "MongoQuery":
        for k, v in kwargs.items():
            self._filters.append({k: _to_mongo_val(v)})
        return self

    def join(self, target: Any, onclause: Any = None, *args: Any, **kwargs: Any) -> "MongoQuery":
        target_cls = target.class_ if hasattr(target, "class_") else target
        self._joins.append((target_cls, onclause))
        return self

    def order_by(self, *clauses: Any) -> "MongoQuery":
        for cl in clauses:
            if isinstance(cl, UnaryExpression):
                col_name = _col_name_from_expr(cl.element)
                if col_name:
                    direction = -1 if cl.operator is operators.desc_op else 1
                    self._order_by.append((col_name, direction))
            else:
                col_name = _col_name_from_expr(cl)
                if col_name:
                    self._order_by.append((col_name, 1))
        return self

    def limit(self, value: int) -> "MongoQuery":
        self._limit = int(value)
        return self

    def offset(self, value: int) -> "MongoQuery":
        self._offset = int(value)
        return self

    def distinct(self) -> "MongoQuery":
        self._distinct = True
        return self

    def _combined_filter(self) -> dict[str, Any]:
        if not self._filters:
            return {}
        if len(self._filters) == 1:
            return self._filters[0]
        return {"$and": self._filters}

    def _apply_joins_filter(self, base_docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self._joins:
            return base_docs
        # Support MoneyTransaction.join(MoneyStatement, ...) filtering
        for target_cls, onclause in self._joins:
            if self.model_cls.__tablename__ == "money_transactions" and target_cls.__tablename__ == "money_statements":
                stmt_filters: list[dict[str, Any]] = []
                if isinstance(onclause, BooleanClauseList):
                    for cl in onclause.clauses:
                        if isinstance(cl, BinaryExpression) and hasattr(cl.left, "class_") and cl.left.class_ is target_cls:
                            stmt_filters.append(_expr_to_mongo_filter(cl))
                elif isinstance(onclause, BinaryExpression) and hasattr(onclause.left, "class_") and onclause.left.class_ is target_cls:
                    stmt_filters.append(_expr_to_mongo_filter(onclause))
                stmt_query = {"$and": stmt_filters} if len(stmt_filters) > 1 else (stmt_filters[0] if stmt_filters else {})
                matching_stmt_ids = {
                    str(d.get("id"))
                    for d in self.session._mongo_db["money_statements"].find(stmt_query, {"id": 1})
                }
                base_docs = [d for d in base_docs if str(d.get("statement_id")) in matching_stmt_ids]
        return base_docs

    def all(self) -> list[Any]:
        self.session.flush()
        cursor = self._collection().find(self._combined_filter())
        if self._order_by:
            cursor = cursor.sort(self._order_by)
        if self._offset and not self._joins:
            cursor = cursor.skip(self._offset)
        if self._limit and not self._joins:
            cursor = cursor.limit(self._limit)
        docs = list(cursor)
        if self._joins:
            docs = self._apply_joins_filter(docs)
            if self._offset:
                docs = docs[self._offset:]
            if self._limit:
                docs = docs[:self._limit]

        if self.col_attrs:
            rows = [
                tuple(_from_mongo_val(col, d.get(col.key)) for col in self.col_attrs)
                for d in docs
            ]
            if self._distinct:
                seen: list[Any] = []
                for r in rows:
                    if r not in seen:
                        seen.append(r)
                rows = seen
            return rows

        results = []
        for d in docs:
            obj = _hydrate_instance(self.model_cls, d)
            self.session._track(obj)
            results.append(obj)
        return results

    def first(self) -> Any:
        rows = self.limit(1).all()
        return rows[0] if rows else None

    def count(self) -> int:
        self.session.flush()
        if self._joins:
            return len(self.all())
        return int(self._collection().count_documents(self._combined_filter()))

    def delete(self, synchronize_session: Any = False) -> int:
        res = self._collection().delete_many(self._combined_filter())
        return int(res.deleted_count)

    def update(self, values: dict[str, Any], synchronize_session: Any = False) -> int:
        clean_vals = {}
        for k, v in values.items():
            col_name = _col_name_from_expr(k) if not isinstance(k, str) else k
            if col_name:
                clean_vals[col_name] = _to_mongo_val(v)
        if not clean_vals:
            return 0
        res = self._collection().update_many(self._combined_filter(), {"$set": clean_vals})
        return int(res.modified_count)


class MongoSession:
    """SQLAlchemy-compatible Session backed directly by MongoDB collections."""

    def __init__(self, mongo_db: Database):
        self._mongo_db = mongo_db
        self._new: list[Any] = []
        self._deleted: list[Any] = []
        self._tracked: dict[tuple[str, str], tuple[Any, dict[str, Any]]] = {}

    def _track(self, obj: Any) -> None:
        mapper = sa_inspect(type(obj))
        pk_key = mapper.primary_key[0].key
        pk_val = getattr(obj, pk_key, None)
        if pk_val is None:
            return
        key = (type(obj).__tablename__, str(pk_val))
        self._tracked[key] = (obj, _serialize_instance(obj))

    def query(self, *entities: Any) -> MongoQuery:
        return MongoQuery(self, *entities)

    def get(self, model_cls: type, pk_val: Any) -> Any:
        self.flush()
        mapper = sa_inspect(model_cls)
        pk_key = mapper.primary_key[0].key
        str_pk = str(_to_mongo_val(pk_val))
        # Check newly added unflushed objects first
        for obj in self._new:
            if isinstance(obj, model_cls) and str(getattr(obj, pk_key, "")) == str_pk:
                return obj
        doc = self._mongo_db[model_cls.__tablename__].find_one({"$or": [{"_id": str_pk}, {pk_key: str_pk}]})
        if not doc:
            return None
        obj = _hydrate_instance(model_cls, doc)
        self._track(obj)
        return obj

    def add(self, obj: Any) -> None:
        _apply_defaults(type(obj), obj)
        if obj not in self._new:
            self._new.append(obj)

    def add_all(self, objs: list[Any]) -> None:
        for obj in objs:
            self.add(obj)

    def delete(self, obj: Any) -> None:
        if obj in self._new:
            self._new.remove(obj)
        if obj not in self._deleted:
            self._deleted.append(obj)

    def flush(self) -> None:
        for obj in list(self._new):
            _apply_defaults(type(obj), obj)
            doc = _serialize_instance(obj)
            pk_val = doc.get("_id")
            if pk_val is None:
                continue
            self._mongo_db[type(obj).__tablename__].replace_one({"_id": pk_val}, doc, upsert=True)
            self._track(obj)
        self._new.clear()

        for (tbl, pk_val), (obj, snapshot) in list(self._tracked.items()):
            if obj in self._deleted:
                continue
            current = _serialize_instance(obj)
            if current != snapshot:
                self._mongo_db[tbl].replace_one({"_id": pk_val}, current, upsert=True)
                self._tracked[(tbl, pk_val)] = (obj, current)

        for obj in list(self._deleted):
            mapper = sa_inspect(type(obj))
            pk_key = mapper.primary_key[0].key
            pk_val = getattr(obj, pk_key, None)
            if pk_val is not None:
                str_pk = str(_to_mongo_val(pk_val))
                self._mongo_db[type(obj).__tablename__].delete_one({"$or": [{"_id": str_pk}, {pk_key: str_pk}]})
                self._tracked.pop((type(obj).__tablename__, str_pk), None)
        self._deleted.clear()

    def commit(self) -> None:
        self.flush()

    def rollback(self) -> None:
        self._new.clear()
        self._deleted.clear()

    def refresh(self, obj: Any) -> None:
        mapper = sa_inspect(type(obj))
        pk_key = mapper.primary_key[0].key
        pk_val = getattr(obj, pk_key, None)
        if pk_val is None:
            return
        str_pk = str(_to_mongo_val(pk_val))
        doc = self._mongo_db[type(obj).__tablename__].find_one({"$or": [{"_id": str_pk}, {pk_key: str_pk}]})
        if doc:
            for col in mapper.columns:
                if col.key in doc:
                    setattr(obj, col.key, _from_mongo_val(col, doc[col.key]))
            self._track(obj)

    def close(self) -> None:
        self._new.clear()
        self._deleted.clear()
        self._tracked.clear()

    def __enter__(self) -> "MongoSession":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type:
            self.rollback()
        self.close()
