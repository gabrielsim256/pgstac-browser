"""Consultas ao pgSTAC direto no PostgreSQL (sem STAC API).

Este módulo não importa nada do QGIS: recebe uma função ``execute(sql)``
que devolve uma lista de linhas (listas de valores). Assim ele pode ser
usado tanto com a conexão do QGIS quanto com psycopg nos testes.

Observação sobre o pgSTAC (>= 0.6): a coluna ``items.content`` é guardada
"desidratada" — tudo o que é igual ao ``base_item`` da coleção (por
exemplo ``type``, ``roles`` e ``title`` dos assets definidos em
``item_assets``) é removido, e ``id``, ``collection``, ``geometry`` e
``type`` ficam em colunas próprias. Aqui o item é reidratado em Python,
o que funciona em qualquer versão do pgSTAC e não depende do search_path.
"""

import copy
import json
import math
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

# Marcador usado pelo pgSTAC para "esta chave existe no base_item mas
# não deve ser herdada pelo item" (mesmo valor do pypgstac).
DO_NOT_MERGE_MARKER = "𒍟※"

Execute = Callable[[str], List[list]]


# ---------------------------------------------------------------------------
# Montagem segura de SQL
# ---------------------------------------------------------------------------
# A API de conexões do QGIS (executeSql) não aceita parâmetros, então os
# valores são escritos como literais. Usamos strings E'' com barras e aspas
# duplicadas: o resultado é seguro com standard_conforming_strings ligado
# ou desligado.

def quote_literal(value: str) -> str:
    value = str(value)
    if "\x00" in value:
        raise ValueError("Texto contém caractere nulo.")
    return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def quote_ident(name: str) -> str:
    name = str(name)
    if not name or "\x00" in name:
        raise ValueError("Nome de schema/tabela inválido.")
    return '"' + name.replace('"', '""') + '"'


def sql_number(value) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Número inválido: %r" % (value,))
    return repr(number)


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------------------------------------------------------------------------
# Modelo
# ---------------------------------------------------------------------------

@dataclass
class SearchParams:
    collections: Sequence[str] = ()
    bbox: Optional[Sequence[float]] = None      # xmin, ymin, xmax, ymax (EPSG:4326)
    intersects_wkt: str = ""                    # polígono/ponto/linha em WKT (EPSG:4326)
    datetime_start: Optional[str] = None        # ISO 8601, ex. 2024-01-01T00:00:00Z
    datetime_end: Optional[str] = None
    id_contains: str = ""
    max_cloud_cover: Optional[float] = None
    limit: int = 100
    offset: int = 0


@dataclass
class StacAsset:
    key: str
    href: str
    media_type: str = ""
    roles: List[str] = field(default_factory=list)
    title: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class StacItem:
    id: str
    collection: str
    datetime: str
    end_datetime: str
    wkt: str
    data: dict  # item STAC completo (reidratado)

    @property
    def assets(self) -> List[StacAsset]:
        result = []
        for key, asset in (self.data.get("assets") or {}).items():
            if not isinstance(asset, dict) or not asset.get("href"):
                continue
            roles = asset.get("roles") or []
            result.append(StacAsset(
                key=key,
                href=str(asset.get("href")),
                media_type=str(asset.get("type") or ""),
                roles=[str(r) for r in roles] if isinstance(roles, list) else [str(roles)],
                title=str(asset.get("title") or ""),
                raw=asset,
            ))
        return result

    @property
    def properties(self) -> dict:
        return self.data.get("properties") or {}

    @property
    def cloud_cover(self) -> Optional[float]:
        value = self.properties.get("eo:cloud_cover")
        return float(value) if isinstance(value, (int, float)) else None

    @property
    def bbox(self) -> Optional[List[float]]:
        bbox = self.data.get("bbox")
        if isinstance(bbox, list) and len(bbox) >= 4:
            if len(bbox) == 6:  # bbox 3D
                return [bbox[0], bbox[1], bbox[3], bbox[4]]
            return [float(v) for v in bbox[:4]]
        return None


@dataclass
class Collection:
    id: str
    title: str = ""


@dataclass
class CatalogInfo:
    collections: List[Collection]
    has_base_item: bool
    pgstac_version: str = ""


# ---------------------------------------------------------------------------
# Hidratação (porta da lógica do pypgstac.hydration)
# ---------------------------------------------------------------------------

def _strip_markers(obj):
    if isinstance(obj, dict):
        for key in [k for k, v in obj.items() if v == DO_NOT_MERGE_MARKER]:
            del obj[key]
        for value in obj.values():
            _strip_markers(value)
    elif isinstance(obj, list):
        for value in obj:
            _strip_markers(value)


def hydrate(base_item: Optional[dict], item: dict) -> dict:
    """Mescla o base_item da coleção no item desidratado."""
    item = copy.deepcopy(item)
    if not base_item:
        _strip_markers(item)
        return item

    def merge(base: dict, target: dict):
        for key, base_value in base.items():
            if key in target:
                value = target[key]
                if value == DO_NOT_MERGE_MARKER:
                    del target[key]
                elif isinstance(base_value, dict) and isinstance(value, dict):
                    merge(base_value, value)
                elif (isinstance(base_value, list) and isinstance(value, list)
                      and len(base_value) == len(value)):
                    for b, v in zip(base_value, value):
                        if isinstance(b, dict) and isinstance(v, dict):
                            merge(b, v)
            else:
                target[key] = copy.deepcopy(base_value)

    merge(base_item, item)
    _strip_markers(item)
    return item


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------

def catalog_info_sql(schema: str) -> str:
    return (
        "SELECT "
        "(SELECT count(*) FROM information_schema.columns "
        " WHERE table_schema = {s} AND table_name = 'collections' "
        " AND column_name = 'base_item')::text"
    ).format(s=quote_literal(schema))


def collections_sql(schema: str) -> str:
    return (
        "SELECT id, COALESCE(content->>'title', '') "
        "FROM {s}.collections ORDER BY id"
    ).format(s=quote_ident(schema))


def version_sql(schema: str) -> str:
    return "SELECT {s}.get_version()".format(s=quote_ident(schema))


def load_catalog(execute: Execute, schema: str) -> CatalogInfo:
    has_base_item = int(str(execute(catalog_info_sql(schema))[0][0])) > 0
    rows = execute(collections_sql(schema))
    collections = [Collection(id=str(r[0]), title=str(r[1] or "")) for r in rows]
    version = ""
    try:
        version = str(execute(version_sql(schema))[0][0])
    except Exception:  # get_version() não existe em versões muito antigas
        pass
    return CatalogInfo(collections, has_base_item, version)


def search_sql(schema: str, params: SearchParams, has_base_item: bool = True) -> str:
    s = quote_ident(schema)
    where = []

    collections = [c for c in params.collections if c]
    if collections:
        where.append("i.collection IN (%s)" % ", ".join(quote_literal(c) for c in collections))

    if params.bbox:
        xmin, ymin, xmax, ymax = [sql_number(v) for v in params.bbox]
        where.append(
            "ST_Intersects(i.geometry, ST_MakeEnvelope(%s, %s, %s, %s, 4326))"
            % (xmin, ymin, xmax, ymax))

    if params.intersects_wkt.strip():
        # O índice GiST de items.geometry é usado pelo ST_Intersects.
        where.append("ST_Intersects(i.geometry, ST_GeomFromText(%s, 4326))"
                     % quote_literal(params.intersects_wkt.strip()))

    # Interseção de intervalos: o item [datetime, end_datetime] toca a janela.
    if params.datetime_start:
        where.append("i.end_datetime >= %s::timestamptz" % quote_literal(params.datetime_start))
    if params.datetime_end:
        where.append("i.datetime <= %s::timestamptz" % quote_literal(params.datetime_end))

    if params.id_contains.strip():
        pattern = "%" + escape_like(params.id_contains.strip()) + "%"
        where.append("i.id ILIKE %s" % quote_literal(pattern))

    if params.max_cloud_cover is not None:
        cloud = "i.content->'properties'->'eo:cloud_cover'"
        where.append(
            "CASE WHEN jsonb_typeof({c}) = 'number' "
            "THEN ({c})::text::float8 <= {v} ELSE false END".format(
                c=cloud, v=sql_number(params.max_cloud_cover)))

    base_item = "COALESCE(c.base_item::text, '')" if has_base_item else "''"
    limit = max(1, int(params.limit))
    offset = max(0, int(params.offset))

    return (
        "SELECT i.id, i.collection, i.datetime::text, i.end_datetime::text, "
        "ST_AsText(i.geometry), COALESCE(ST_AsGeoJSON(i.geometry), ''), "
        "i.content::text, {base_item} "
        "FROM {s}.items i JOIN {s}.collections c ON c.id = i.collection"
        "{where} "
        "ORDER BY i.datetime DESC, i.id "
        "LIMIT {limit} OFFSET {offset}"
    ).format(
        base_item=base_item, s=s,
        where=(" WHERE " + " AND ".join(where)) if where else "",
        limit=limit, offset=offset)


def row_to_item(row: list) -> StacItem:
    item_id, collection, dt, end_dt, wkt, geojson, content, base_item = [
        "" if v is None else str(v) for v in row[:8]]
    content_obj = json.loads(content) if content else {}
    base_obj = json.loads(base_item) if base_item else None
    data = hydrate(base_obj, content_obj)
    data["type"] = "Feature"
    data["id"] = item_id
    data["collection"] = collection
    if geojson:
        data["geometry"] = json.loads(geojson)
    # Ordem de chaves parecida com a de um item STAC "normal".
    ordered = {k: data[k] for k in ("type", "stac_version", "stac_extensions", "id",
                                    "collection", "geometry", "bbox", "properties")
               if k in data}
    ordered.update({k: v for k, v in data.items() if k not in ordered})
    return StacItem(item_id, collection, dt, end_dt, wkt, ordered)


def search(execute: Execute, schema: str, params: SearchParams,
           has_base_item: bool = True) -> List[StacItem]:
    rows = execute(search_sql(schema, params, has_base_item))
    return [row_to_item(r) for r in rows]
