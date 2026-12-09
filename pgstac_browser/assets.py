"""Transforma assets STAC em camadas do QGIS.

O pgSTAC guarda só o catálogo (metadados). Os arquivos (COGs) ficam no
MinIO; o QGIS os lê pelo GDAL, via ``/vsis3/`` (S3, com ou sem credenciais)
ou ``/vsicurl/`` (HTTP comum).
"""

from typing import List, Optional, Tuple
from urllib.parse import urlsplit

from qgis.core import (
    QgsApplication,
    QgsAuthMethodConfig,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QSettings, Qt, QUrl, QVariant

from .pgstac_db import StacAsset, StacItem

SETTINGS_PREFIX = "pgstac_browser/"
DEFAULT_S3_ENDPOINT = "http://s3.igc.local"

RASTER_HINTS = ("image/tiff", "geotiff", "image/jp2", "netcdf", "x-hdf", "image/vnd.stac.geotiff",
                "application/x-zarr")
RASTER_EXT = (".tif", ".tiff", ".jp2", ".vrt", ".img", ".nc", ".hdf", ".h5", ".dem")
VECTOR_HINTS = ("geo+json", "geojson", "flatgeobuf", "geopackage", "x-parquet", "vnd.apache.parquet",
                "x-shapefile", "kml")
VECTOR_EXT = (".geojson", ".json", ".fgb", ".gpkg", ".parquet", ".geoparquet", ".shp", ".kml")
DOCUMENT_HINTS = ("application/pdf", "spreadsheet", "ms-excel", "text/csv", "wordprocessing",
                  "msword", "opendocument", "presentation")
DOCUMENT_EXT = (".pdf", ".xlsx", ".xls", ".csv", ".ods", ".docx", ".doc", ".odt", ".pptx")
PREVIEW_HINTS = ("image/png", "image/jpeg", "image/jpg", "image/webp")
PREVIEW_ROLES = ("thumbnail", "overview", "preview")
METADATA_ROLES = ("metadata",)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")


def asset_kind(asset: StacAsset) -> str:
    """'raster', 'vector', 'document', 'preview', 'metadata' ou 'unknown'."""
    media = asset.media_type.lower()
    path = asset.href.lower().split("?")[0]
    roles = [r.lower() for r in asset.roles]
    if any(h in media for h in DOCUMENT_HINTS) or (not media and path.endswith(DOCUMENT_EXT)):
        return "document"
    if any(h in media for h in VECTOR_HINTS) or (not media and path.endswith(VECTOR_EXT)):
        return "vector"
    if any(h in media for h in RASTER_HINTS) or (not media and path.endswith(RASTER_EXT)):
        return "raster"
    if any(r in roles for r in PREVIEW_ROLES) or any(h in media for h in PREVIEW_HINTS):
        return "preview"
    if any(r in roles for r in METADATA_ROLES) or "xml" in media or "text/" in media:
        return "metadata"
    return "unknown"


# ---------------------------------------------------------------------------
# Configurações (gravadas no perfil do QGIS)
# ---------------------------------------------------------------------------

DEFAULTS = {
    "s3_endpoint": (DEFAULT_S3_ENDPOINT, str),
    "s3_https": (False, bool),
    "s3_virtual_hosting": (False, bool),
    "s3_no_sign": (True, bool),   # os buckets do IGC permitem leitura anônima
    "s3_authcfg": ("", str),
}


def load_options() -> dict:
    s = QSettings()
    opts = {k: s.value(SETTINGS_PREFIX + k, d, type=t) for k, (d, t) in DEFAULTS.items()}
    opts["s3_endpoint"] = (opts["s3_endpoint"] or "").strip() or DEFAULT_S3_ENDPOINT
    return opts


def save_options(opts: dict):
    s = QSettings()
    for key in DEFAULTS:
        if key in opts:
            s.setValue(SETTINGS_PREFIX + key, opts[key])


def _endpoint_host(endpoint: str) -> str:
    endpoint = (endpoint or "").strip().rstrip("/")
    if "://" in endpoint:
        endpoint = urlsplit(endpoint).netloc
    return endpoint.lower()


def _endpoint_https(opts: dict) -> bool:
    endpoint = (opts.get("s3_endpoint") or "").strip().lower()
    if endpoint.startswith("http://"):
        return False
    if endpoint.startswith("https://"):
        return True
    return bool(opts.get("s3_https"))


# ---------------------------------------------------------------------------
# Caminhos GDAL e credenciais do MinIO
# ---------------------------------------------------------------------------

def gdal_path(href: str, s3_endpoint: str = "") -> str:
    """Converte o href do asset num caminho que o GDAL abre.

    URLs http(s) que apontam para o endpoint S3 configurado (o MinIO) viram
    ``/vsis3/bucket/chave``: assim a leitura é assinada com as credenciais e
    funciona também em buckets privados.
    """
    href = href.strip()
    lower = href.lower()
    if lower.startswith("/vsi"):
        return href
    if lower.startswith(("http://", "https://")):
        host = _endpoint_host(s3_endpoint)
        parts = urlsplit(href)
        if host and parts.netloc.lower() == host and parts.path.strip("/"):
            return "/vsis3/" + parts.path.lstrip("/")
        return "/vsicurl/" + href
    if lower.startswith("s3://"):
        return "/vsis3/" + href[5:]
    if lower.startswith("gs://"):
        return "/vsigs/" + href[5:]
    if lower.startswith("az://"):
        return "/vsiaz/" + href[5:]
    if lower.startswith("file://"):
        path = href[7:]
        if len(path) > 2 and path[0] == "/" and path[2] == ":":  # file:///C:/...
            path = path[1:]
        return path
    return href


def external_url(href: str):
    """URL para abrir um asset fora do QGIS (PDF, planilha, miniatura...).
    Devolve None para s3://, que só o GDAL sabe ler."""
    href = href.strip()
    lower = href.lower()
    if lower.startswith(("http://", "https://", "file://")):
        return QUrl(href)
    if lower.startswith(("s3://", "gs://", "az://", "/vsi")):
        return None
    return QUrl.fromLocalFile(href)  # caminho local ou de rede (UNC)


def _credentials(authcfg: str) -> Tuple[str, str]:
    """Lê access key / secret key de uma configuração de autenticação
    (tipo Básica) do QGIS. As chaves ficam no banco cifrado do QGIS."""
    if not authcfg:
        return "", ""
    cfg = QgsAuthMethodConfig()
    if not QgsApplication.authManager().loadAuthenticationConfig(authcfg, cfg, True):
        raise RuntimeError("Não foi possível ler a configuração de autenticação %s." % authcfg)
    # Espaços colados junto com a chave invalidam a assinatura.
    return cfg.config("username", "").strip(), cfg.config("password", "").strip()


_applied_signature = None


def apply_gdal_options(opts: Optional[dict] = None):
    """Aplica endpoint e credenciais do MinIO no GDAL (vale para a sessão)."""
    global _applied_signature
    from osgeo import gdal

    opts = opts or load_options()
    endpoint = _endpoint_host(opts.get("s3_endpoint", ""))
    key, secret = _credentials(opts.get("s3_authcfg", ""))
    signature = (endpoint, _endpoint_https(opts), bool(opts.get("s3_virtual_hosting")),
                 bool(opts.get("s3_no_sign")), key, hash(secret))
    if signature == _applied_signature:
        return

    # None remove a opção (o GDAL volta a usar as variáveis de ambiente, se houver):
    # assim, apagar o endpoint ou a credencial no painel tem efeito imediato.
    gdal.SetConfigOption("AWS_S3_ENDPOINT", endpoint or None)
    gdal.SetConfigOption("AWS_HTTPS", ("YES" if _endpoint_https(opts) else "NO") if endpoint else None)
    gdal.SetConfigOption("AWS_VIRTUAL_HOSTING",
                         ("TRUE" if opts.get("s3_virtual_hosting") else "FALSE") if endpoint else None)
    # MinIO aceita qualquer região; evita o GDAL tentar descobrir uma.
    if endpoint and not gdal.GetConfigOption("AWS_REGION"):
        gdal.SetConfigOption("AWS_REGION", "us-east-1")
    gdal.SetConfigOption("AWS_ACCESS_KEY_ID", key if (key and secret) else None)
    gdal.SetConfigOption("AWS_SECRET_ACCESS_KEY", secret if (key and secret) else None)
    gdal.SetConfigOption("AWS_NO_SIGN_REQUEST", "YES" if opts.get("s3_no_sign") else None)
    # Evita listar o "diretório" remoto inteiro ao abrir cada COG.
    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    # Credenciais mudaram: descarta respostas em cache (ex.: 403 anteriores).
    try:
        gdal.VSICurlClearCache()
    except AttributeError:
        pass
    _applied_signature = signature


# ---------------------------------------------------------------------------
# Camadas
# ---------------------------------------------------------------------------

def layer_name(item: StacItem, asset: StacAsset) -> str:
    """Nome da própria imagem: o nome do arquivo sem extensão
    (ex.: SF-23-Y-C-VI-2-NE-E_webp)."""
    filename = asset.href.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return stem or "%s — %s" % (item.id, asset.key)


def group_name(item: StacItem, path: str) -> str:
    """Grupo da camada no painel: '<coleção> MinIO' (ex.: 'ortofotos-23-24 MinIO')."""
    return item.collection + (" MinIO" if path.startswith("/vsis3/") else "")


def asset_source(asset: StacAsset, opts: dict) -> str:
    return gdal_path(asset.href, opts.get("s3_endpoint", ""))


def find_loaded_layer(source: str):
    for layer in QgsProject.instance().mapLayers().values():
        if layer.source() == source:
            return layer
    return None


def _add_to_group(layer, name: str):
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    group = root.findGroup(name) or root.insertGroup(0, name)
    project.addMapLayer(layer, False)
    group.addLayer(layer)


def load_asset(item: StacItem, asset: StacAsset, opts: Optional[dict] = None) -> Tuple[bool, str]:
    """Adiciona o asset ao projeto, com o SRC gravado no próprio arquivo.
    Devolve (ok, mensagem)."""
    opts = opts or load_options()
    apply_gdal_options(opts)
    path = asset_source(asset, opts)
    name = layer_name(item, asset)
    kind = asset_kind(asset)
    order = ("vector", "raster") if kind == "vector" else ("raster", "vector")
    for attempt in order:
        if attempt == "raster":
            layer = QgsRasterLayer(path, name, "gdal")
        else:
            layer = QgsVectorLayer(path, name, "ogr")
        if layer.isValid():
            _add_to_group(layer, group_name(item, path))
            return True, name
    return False, "Não foi possível abrir %s (%s). %s" % (name, path, diagnose(path, opts))


def _s3_error_code(path: str) -> str:
    """Repete a leitura com o log de depuração do GDAL ligado para obter o
    código de erro do S3 (<Code>...</Code>), que a mensagem normal omite."""
    import re
    from osgeo import gdal

    logs = []
    keys = ("CPL_DEBUG", "CPL_VSIL_CURL_USE_HEAD", "GDAL_DISABLE_READDIR_ON_OPEN")
    previous = {k: gdal.GetConfigOption(k) for k in keys}
    gdal.SetConfigOption("CPL_DEBUG", "ON")
    # HEAD não traz corpo; com GET o MinIO devolve o XML com o código do erro.
    # Com READDIR desligado o GDAL não registra esse XML, então religa aqui.
    gdal.SetConfigOption("CPL_VSIL_CURL_USE_HEAD", "NO")
    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", None)
    gdal.PushErrorHandler(lambda _cls, _num, msg: logs.append(msg))
    try:
        gdal.VSICurlClearCache()  # força uma requisição nova (o 403 fica em cache)
        handle = gdal.VSIFOpenL(path, "rb")
        if handle:
            gdal.VSIFReadL(1, 16, handle)
            gdal.VSIFCloseL(handle)
    finally:
        gdal.PopErrorHandler()
        for key, value in previous.items():
            gdal.SetConfigOption(key, value)
    codes = re.findall(r"<Code>(.*?)</Code>", "\n".join(logs))
    return codes[0] if codes else ""


def diagnose(path: str, opts: dict) -> str:
    """Explica por que o GDAL não abriu o arquivo, a partir da resposta HTTP."""
    from osgeo import gdal

    if not path.startswith("/vsi"):
        return gdal.GetLastErrorMsg() or "O arquivo não existe ou não pôde ser lido."
    try:
        gdal.VSICurlPartialClearCache(path)
    except AttributeError:
        pass
    gdal.ErrorReset()
    stat = gdal.VSIStatL(path)
    msg = gdal.GetLastErrorMsg()
    if stat is not None:
        detail = msg or "formato não reconhecido"
        if "webp" in detail.lower():
            return ("O arquivo existe, mas este QGIS não lê GeoTIFF com compressão WEBP "
                    "(%s). Atualize o QGIS." % detail)
        return "O arquivo existe no MinIO, mas o GDAL não conseguiu abri-lo: %s" % detail

    code = None
    for token in msg.replace(":", " ").split():
        if token.isdigit() and len(token) == 3:
            code = int(token)
    is_s3 = path.startswith("/vsis3/")
    if code == 403:
        if is_s3 and not opts.get("s3_authcfg") and not opts.get("s3_no_sign"):
            return ("Acesso negado pelo MinIO (403): nenhuma credencial foi escolhida no grupo "
                    "Acesso ao MinIO.")
        s3_code = _s3_error_code(path) if is_s3 else ""
        key = gdal.GetConfigOption("AWS_ACCESS_KEY_ID") or ""
        secret = gdal.GetConfigOption("AWS_SECRET_ACCESS_KEY") or ""
        if s3_code == "InvalidAccessKeyId":
            return ("Acesso negado (InvalidAccessKeyId): o MinIO não conhece essa access key. "
                    "Confira o campo Usuário da autenticação: ele deve ter a access key "
                    "(a que o MinIO gera tem 20 caracteres; a sua tem %d)." % len(key))
        if s3_code == "SignatureDoesNotMatch":
            return ("Acesso negado (SignatureDoesNotMatch): a secret key não confere com a "
                    "access key. Confira o campo Senha da autenticação (a secret gerada pelo "
                    "MinIO tem 40 caracteres; a sua tem %d). A secret só aparece quando a chave "
                    "é criada; se não tiver mais, crie outra chave." % len(secret))
        if s3_code == "AccessDenied":
            return ("Acesso negado (AccessDenied): a chave é válida, mas não tem permissão de "
                    "leitura nesse bucket. No console do MinIO, confira a política da access key "
                    "(opção que restringe a chave além da política do usuário) ou peça acesso "
                    "ao bucket.")
        return ("Acesso negado pelo MinIO (403%s): confira access key, secret key e a "
                "permissão da chave no bucket." % (", " + s3_code if s3_code else ""))
    if not msg or code == 404 or "NoSuchKey" in msg or "NoSuchBucket" in msg:
        # O GDAL trata 404 como "arquivo inexistente" e não registra mensagem.
        return "O MinIO respondeu que o arquivo ou o bucket não existe (404)."
    if code == 301 or "PermanentRedirect" in msg:
        return "O MinIO pediu outro endereço (301): desmarque Virtual hosting e confira o endpoint."
    if is_s3 and not _endpoint_host(opts.get("s3_endpoint", "")):
        return "Preencha o endpoint S3 no grupo Acesso ao MinIO (ex.: http://s3.igc.local)."
    if code in (None, 0) or "resolve" in msg.lower() or "connect" in msg.lower():
        return ("Não houve resposta do endpoint %s. Confira o endereço e se o HTTPS está "
                "marcado à toa. Detalhe do GDAL: %s"
                % (opts.get("s3_endpoint", ""), msg or "sem mensagem"))
    return "Erro HTTP %s. Detalhe do GDAL: %s" % (code, msg)


FOOTPRINT_FIELDS = [
    ("id", QVariant.String),
    ("collection", QVariant.String),
    ("datetime", QVariant.String),
    ("end_datetime", QVariant.String),
    ("cloud_cover", QVariant.Double),
    ("assets", QVariant.String),
]


def footprints_layer(items: List[StacItem], name: str = "pgSTAC — footprints") -> QgsVectorLayer:
    layer = QgsVectorLayer("MultiPolygon?crs=EPSG:4326", name, "memory")
    provider = layer.dataProvider()
    provider.addAttributes([QgsField(n, t) for n, t in FOOTPRINT_FIELDS])
    layer.updateFields()

    features = []
    for item in items:
        geom = QgsGeometry.fromWkt(item.wkt)
        if geom.isNull():
            continue
        geom.convertToMultiType()
        feat = QgsFeature(layer.fields())
        feat.setGeometry(geom)
        feat.setAttributes([
            item.id, item.collection, item.datetime, item.end_datetime,
            item.cloud_cover, ", ".join(a.key for a in item.assets),
        ])
        features.append(feat)
    provider.addFeatures(features)
    layer.updateExtents()

    symbol = layer.renderer().symbol()
    symbol.symbolLayer(0).setBrushStyle(Qt.NoBrush)  # só contorno
    symbol.symbolLayer(0).setStrokeWidth(0.5)
    return layer
