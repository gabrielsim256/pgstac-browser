"""Painel de busca de itens/assets no pgSTAC."""

import json

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateTransform,
    QgsDataSourceUri,
    QgsDistanceArea,
    QgsMessageLog,
    QgsGeometry,
    QgsProject,
    QgsProviderRegistry,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.gui import (
    QgsAuthConfigSelect,
    QgsCollapsibleGroupBox,
    QgsMapLayerComboBox,
    QgsProviderConnectionComboBox,
    QgsRubberBand,
)
from qgis.PyQt.QtCore import QDate, QSettings, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QDesktopServices, QGuiApplication
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import assets as asset_utils
from . import pgstac_db as db
from .maptool import DrawSelectionTool, geometry_type
from .tasks import SqlTask

SETTINGS = asset_utils.SETTINGS_PREFIX
DEFAULT_HOST = "10.7.16.32"
DEFAULT_PORT = "30432"
DEFAULT_DB = "pgstac"
DEFAULT_SCHEMA = "pgstac"
DEFAULT_CONNECTION_NAME = "pgSTAC IGC"

ROLE = Qt.UserRole
LOAD_ALL_CONFIRM = 20  # acima disso, "Carregar tudo" pede confirmação
KIND_ICONS = {
    "document": "/mIconFile.svg",
    "raster": "/mIconRasterLayer.svg",
    "vector": "/mIconPolygonLayer.svg",
    "preview": "/mActionShowRasterCalculator.svg",
    "metadata": "/mIconMetadata.svg",
    "unknown": "/mIconFile.svg",
}


def _icon(name):
    return QgsApplication.getThemeIcon(name)


def _vector_layer_filter():
    try:
        return Qgis.LayerFilter.VectorLayer  # QGIS >= 3.34
    except AttributeError:
        from qgis.core import QgsMapLayerProxyModel
        return QgsMapLayerProxyModel.VectorLayer


def _area_km2(geom_wgs84):
    da = QgsDistanceArea()
    da.setSourceCrs(asset_utils.WGS84, QgsProject.instance().transformContext())
    da.setEllipsoid("EPSG:7019")  # GRS 1980 (SIRGAS 2000)
    return da.measureArea(geom_wgs84) / 1e6


class JsonDialog(QDialog):
    def __init__(self, title, data, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(700, 600)
        layout = QVBoxLayout(self)
        text = QPlainTextEdit(json.dumps(data, indent=2, ensure_ascii=False))
        text.setReadOnly(True)
        text.setLineWrapMode(QPlainTextEdit.NoWrap)
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class PgStacDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("pgSTAC Browser", parent)
        self.setObjectName("PgStacBrowserDock")
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.catalog = None          # db.CatalogInfo
        self.items = []              # list[db.StacItem]
        self.last_params = None
        self.task = None
        self.rubber_band = None      # item selecionado (amarelo)
        self.results_band = None     # contornos dos resultados (verde)
        self.area_band = None        # área de busca desenhada (laranja)
        self.area_geom = None        # QgsGeometry em EPSG:4326
        self.draw_tool = None
        self.previous_tool = None
        self.mask_layer = None
        self._mask_timer = QTimer(self)
        self._mask_timer.setSingleShot(True)
        self._mask_timer.setInterval(400)
        self._mask_timer.timeout.connect(lambda: self._apply_mask(search=True))
        self._build_ui()
        self._restore_settings()
        self.canvas.mapToolSet.connect(self._map_tool_changed)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(6, 6, 6, 6)

        # Conexão --------------------------------------------------------
        self.conn_box = conn_box = QgsCollapsibleGroupBox("Conexão")
        conn_box.setObjectName("pgstacConnBox")
        conn_form = QFormLayout(conn_box)
        row = QHBoxLayout()
        self.connection_combo = QgsProviderConnectionComboBox("postgres")
        row.addWidget(self.connection_combo, 1)
        new_conn = QToolButton()
        new_conn.setIcon(_icon("/mActionAdd.svg"))
        new_conn.setToolTip("Criar a conexão padrão (%s:%s, banco %s)"
                            % (DEFAULT_HOST, DEFAULT_PORT, DEFAULT_DB))
        new_conn.clicked.connect(self.create_default_connection)
        row.addWidget(new_conn)
        conn_form.addRow("Conexão PostgreSQL", row)

        row = QHBoxLayout()
        self.schema_edit = QLineEdit(DEFAULT_SCHEMA)
        row.addWidget(self.schema_edit, 1)
        self.connect_button = QPushButton("Conectar")
        self.connect_button.clicked.connect(self.load_catalog)
        row.addWidget(self.connect_button)
        conn_form.addRow("Schema", row)
        layout.addWidget(conn_box)

        # Área de busca --------------------------------------------------
        area_box = QgsCollapsibleGroupBox("Área de busca")
        area_box.setObjectName("pgstacAreaBox")
        area_layout = QVBoxLayout(area_box)
        row = QHBoxLayout()
        self.draw_button = QPushButton(_icon("/mActionAddPolygon.svg"), "Desenhar no mapa")
        self.draw_button.setCheckable(True)
        self.draw_button.setToolTip(
            "Clique no mapa para adicionar vértices.\n"
            "Clique direito, duplo clique ou Enter: aplicar.\n"
            "Backspace: desfazer ponto.  Esc: cancelar.\n"
            "Um único clique seguido de clique direito busca por ponto.")
        self.draw_button.toggled.connect(self._toggle_draw)
        self.clear_area_button = QPushButton(_icon("/mActionDeleteSelected.svg"), "")
        self.clear_area_button.setToolTip("Limpar a área desenhada")
        self.clear_area_button.clicked.connect(self.clear_area)
        row.addWidget(self.draw_button, 1)
        row.addWidget(self.clear_area_button)
        area_layout.addLayout(row)

        form_area = QFormLayout()
        row = QHBoxLayout()
        self.mask_combo = QgsMapLayerComboBox()
        self.mask_combo.setFilters(_vector_layer_filter())
        self.mask_combo.setAllowEmptyLayer(True)
        self.mask_combo.setLayer(None)
        self.mask_combo.setToolTip("Camada vetorial usada como máscara da busca\n"
                                   "(ex.: limites de subprefeituras ou de um projeto)")
        self.mask_combo.layerChanged.connect(self._mask_layer_changed)
        self.mask_selected_check = QCheckBox("Só selecionadas")
        self.mask_selected_check.setToolTip(
            "Usa apenas as feições selecionadas da camada de máscara.\n"
            "Com a busca automática ligada, mudar a seleção refaz a busca.")
        self.mask_selected_check.toggled.connect(self._mask_options_changed)
        row.addWidget(self.mask_combo, 1)
        row.addWidget(self.mask_selected_check)
        form_area.addRow("Máscara", row)

        self.spatial_combo = QComboBox()
        self.spatial_combo.addItem("Área desenhada", "drawn")
        self.spatial_combo.addItem("Camada de máscara", "mask")
        self.spatial_combo.addItem("Extensão atual do mapa", "extent")
        self.spatial_combo.addItem("Sem filtro espacial", "none")
        self.spatial_combo.setCurrentIndex(self.spatial_combo.findData("extent"))
        self.spatial_combo.currentIndexChanged.connect(self._spatial_mode_changed)
        form_area.addRow("Filtro", self.spatial_combo)
        area_layout.addLayout(form_area)
        self.area_label = QLabel("Nenhuma área definida.")
        self.area_label.setStyleSheet("color: gray")
        self.area_label.setWordWrap(True)
        area_layout.addWidget(self.area_label)
        self.auto_search_check = QCheckBox("Buscar automaticamente ao definir a área")
        self.auto_search_check.setChecked(True)
        area_layout.addWidget(self.auto_search_check)
        self.show_results_check = QCheckBox("Mostrar contornos dos resultados no mapa")
        self.show_results_check.setChecked(True)
        self.show_results_check.toggled.connect(self._draw_results)
        area_layout.addWidget(self.show_results_check)
        layout.addWidget(area_box)

        # Filtros --------------------------------------------------------
        filter_box = QgsCollapsibleGroupBox("Filtros")
        filter_box.setObjectName("pgstacFilterBox")
        form = QFormLayout(filter_box)

        self.collection_list = QListWidget()
        self.collection_list.setMaximumHeight(110)
        self.collection_list.setToolTip("Nenhuma marcada = todas as coleções")
        form.addRow("Coleções", self.collection_list)

        self.date_check = QCheckBox("Período")
        self.date_start = QDateEdit(QDate.currentDate().addYears(-1))
        self.date_end = QDateEdit(QDate.currentDate())
        for w in (self.date_start, self.date_end):
            w.setCalendarPopup(True)
            w.setDisplayFormat("dd/MM/yyyy")
            w.setEnabled(False)
        self.date_check.toggled.connect(self.date_start.setEnabled)
        self.date_check.toggled.connect(self.date_end.setEnabled)
        row = QHBoxLayout()
        row.addWidget(self.date_start)
        row.addWidget(QLabel("a"))
        row.addWidget(self.date_end)
        form.addRow(self.date_check, row)

        self.cloud_check = QCheckBox("Nuvens ≤")
        self.cloud_spin = QDoubleSpinBox()
        self.cloud_spin.setRange(0, 100)
        self.cloud_spin.setValue(20)
        self.cloud_spin.setSuffix(" %")
        self.cloud_spin.setEnabled(False)
        self.cloud_check.toggled.connect(self.cloud_spin.setEnabled)
        form.addRow(self.cloud_check, self.cloud_spin)

        self.id_edit = QLineEdit()
        self.id_edit.setPlaceholderText("parte do id do item")
        form.addRow("ID contém", self.id_edit)

        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(1, 5000)
        self.limit_spin.setValue(100)
        form.addRow("Itens por página", self.limit_spin)
        layout.addWidget(filter_box)

        row = QHBoxLayout()
        self.search_button = QPushButton(_icon("/search.svg"), "Buscar")
        self.search_button.clicked.connect(lambda: self.search(append=False))
        self.more_button = QPushButton("Mais resultados")
        self.more_button.setEnabled(False)
        self.more_button.clicked.connect(lambda: self.search(append=True))
        row.addWidget(self.search_button, 1)
        row.addWidget(self.more_button)
        layout.addLayout(row)

        # Resultados -----------------------------------------------------
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Item / asset", "Data", "Coleção / tipo"])
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.itemDoubleClicked.connect(self._double_clicked)
        self.tree.currentItemChanged.connect(self._highlight_current)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.setMinimumHeight(240)
        layout.addWidget(self.tree, 1)

        row = QHBoxLayout()
        self.load_button = QPushButton(_icon("/mActionAddLayer.svg"), "Carregar")
        self.load_button.setToolTip("Carrega os assets selecionados (num item: todos os "
                                    "assets raster/vetoriais)")
        self.load_button.clicked.connect(self.load_selected)
        self.load_all_button = QPushButton(_icon("/mActionAddRasterLayer.svg"), "Carregar tudo")
        self.load_all_button.setToolTip("Carrega os assets de todos os itens da lista")
        self.load_all_button.clicked.connect(self.load_all)
        self.footprint_button = QPushButton("Footprints")
        self.footprint_button.setToolTip("Cria uma camada com os contornos dos resultados")
        self.footprint_button.clicked.connect(self.add_footprints)
        self.zoom_button = QPushButton(_icon("/mActionZoomToSelected.svg"), "")
        self.zoom_button.setToolTip("Zoom nos itens selecionados; sem seleção, nas imagens carregadas no mapa")
        self.zoom_button.clicked.connect(self.zoom_to_current)
        self.json_button = QPushButton("JSON")
        self.json_button.setToolTip("Ver o item STAC completo")
        self.json_button.clicked.connect(self.show_json)
        for b in (self.load_button, self.load_all_button):
            row.addWidget(b)
        layout.addLayout(row)
        row = QHBoxLayout()
        for b in (self.footprint_button, self.zoom_button, self.json_button):
            row.addWidget(b)
        layout.addLayout(row)

        # MinIO / S3 -----------------------------------------------------
        self.s3_box = QgsCollapsibleGroupBox("Acesso ao MinIO")
        self.s3_box.setObjectName("pgstacMinioBox")
        self.s3_box.setCollapsed(True)
        s3_form = QFormLayout(self.s3_box)
        self.s3_endpoint = QLineEdit()
        self.s3_endpoint.setPlaceholderText(asset_utils.DEFAULT_S3_ENDPOINT)
        self.s3_endpoint.setToolTip(
            "Endereço da API S3 do MinIO (não o console /browser). Se começar com\n"
            "http:// ou https://, o HTTPS é definido por ele. URLs http dos assets\n"
            "que apontem para este endereço também passam a ser lidas com assinatura.")
        self.s3_https = QCheckBox("HTTPS")
        self.s3_virtual = QCheckBox("Virtual hosting (bucket.endpoint)")
        self.s3_nosign = QCheckBox("Bucket público (sem credenciais)")
        self.s3_auth = QgsAuthConfigSelect(self)
        # Escolher uma credencial desliga o acesso anônimo (senão ela seria ignorada).
        self.s3_auth.selectedConfigIdChanged.connect(
            lambda cfg_id: cfg_id and self.s3_nosign.setChecked(False))
        s3_form.addRow("Endpoint", self.s3_endpoint)
        s3_form.addRow(self.s3_https)
        s3_form.addRow(self.s3_virtual)
        s3_form.addRow(self.s3_nosign)
        s3_form.addRow(self.s3_auth)
        hint = QLabel("Os buckets do IGC são de leitura pública: não precisa de credencial. "
                      "Para buckets privados, desmarque “Bucket público” e escolha uma "
                      "autenticação do tipo <b>Básica</b> (usuário = access key, "
                      "senha = secret key).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        s3_form.addRow(hint)
        layout.addWidget(self.s3_box)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(root)
        self.setWidget(scroll)

    # ------------------------------------------------------------ settings
    def _restore_settings(self):
        s = QSettings()
        name = s.value(SETTINGS + "connection", "", type=str)
        if name:
            self.connection_combo.setConnection(name)
        self.schema_edit.setText(s.value(SETTINGS + "schema", DEFAULT_SCHEMA, type=str))
        self.limit_spin.setValue(s.value(SETTINGS + "limit", 100, type=int))
        opts = asset_utils.load_options()
        self.s3_endpoint.setText(opts["s3_endpoint"])
        self.s3_https.setChecked(opts["s3_https"])
        self.s3_virtual.setChecked(opts["s3_virtual_hosting"])
        self.s3_nosign.setChecked(opts["s3_no_sign"])
        self.s3_auth.setConfigId(opts["s3_authcfg"])
        if self.connection_combo.currentConnection() == "":
            self._set_status("Nenhuma conexão PostgreSQL salva. Clique em + para criar a "
                             "conexão padrão (%s:%s)." % (DEFAULT_HOST, DEFAULT_PORT))

    def _save_settings(self):
        s = QSettings()
        s.setValue(SETTINGS + "connection", self.connection_combo.currentConnection())
        s.setValue(SETTINGS + "schema", self.schema_edit.text().strip())
        s.setValue(SETTINGS + "limit", self.limit_spin.value())
        asset_utils.save_options(self._load_options())

    def _load_options(self):
        return {
            "s3_endpoint": self.s3_endpoint.text().strip() or asset_utils.DEFAULT_S3_ENDPOINT,
            "s3_https": self.s3_https.isChecked(),
            "s3_virtual_hosting": self.s3_virtual.isChecked(),
            "s3_no_sign": self.s3_nosign.isChecked(),
            "s3_authcfg": self.s3_auth.configId(),
        }

    # ------------------------------------------------------------ conexão
    def _metadata(self):
        return QgsProviderRegistry.instance().providerMetadata("postgres")

    def _connection(self):
        name = self.connection_combo.currentConnection()
        if not name:
            raise RuntimeError("Escolha (ou crie) uma conexão PostgreSQL.")
        return self._metadata().findConnection(name, False)

    def create_default_connection(self):
        user, ok = QInputDialog.getText(
            self, "Nova conexão pgSTAC",
            "Usuário do banco %s em %s:%s\n(a senha será pedida pelo QGIS ao conectar;\n"
            "para salvá-la com segurança, edite a conexão no Navegador e use uma\n"
            "configuração de autenticação)" % (DEFAULT_DB, DEFAULT_HOST, DEFAULT_PORT))
        if not ok:
            return
        uri = QgsDataSourceUri()
        uri.setConnection(DEFAULT_HOST, DEFAULT_PORT, DEFAULT_DB, user.strip(), "")
        md = self._metadata()
        conn = md.createConnection(uri.uri(False), {"saveUsername": True, "savePassword": False})
        name = DEFAULT_CONNECTION_NAME
        md.saveConnection(conn, name)
        self.connection_combo.setConnection(name)
        self._set_status("Conexão “%s” criada." % name)

    def load_catalog(self):
        """Lista as coleções. Roda na thread principal para que o QGIS possa
        pedir usuário/senha, se a conexão não tiver credenciais salvas."""
        schema = self.schema_edit.text().strip() or DEFAULT_SCHEMA
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            conn = self._connection()
            self.catalog = db.load_catalog(conn.executeSql, schema)
        except Exception as exc:  # noqa: BLE001
            self.catalog = None
            self._error("Falha ao conectar: %s" % exc)
            return
        finally:
            QGuiApplication.restoreOverrideCursor()

        self._save_settings()
        self.collection_list.clear()
        for col in self.catalog.collections:
            label = col.id if not col.title or col.title == col.id else "%s — %s" % (col.id, col.title)
            it = QListWidgetItem(label)
            it.setData(ROLE, col.id)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            self.collection_list.addItem(it)
        self.conn_box.setCollapsed(True)
        version = (" (pgSTAC %s)" % self.catalog.pgstac_version) if self.catalog.pgstac_version else ""
        self._set_status("%d coleção(ões) encontrada(s)%s." % (len(self.catalog.collections), version))

    # --------------------------------------------------------------- busca
    def _checked_collections(self):
        out = []
        for i in range(self.collection_list.count()):
            it = self.collection_list.item(i)
            if it.checkState() == Qt.Checked:
                out.append(it.data(ROLE))
        return out

    def _canvas_bbox_wgs84(self):
        extent = self.canvas.extent()
        src = self.canvas.mapSettings().destinationCrs()
        xform = QgsCoordinateTransform(src, asset_utils.WGS84, QgsProject.instance())
        rect = xform.transformBoundingBox(extent)
        return [max(rect.xMinimum(), -180.0), max(rect.yMinimum(), -90.0),
                min(rect.xMaximum(), 180.0), min(rect.yMaximum(), 90.0)]

    def _build_params(self, append):
        if append and self.last_params is not None:
            params = self.last_params
            params.offset = len(self.items)
            return params
        params = db.SearchParams(
            collections=self._checked_collections(),
            id_contains=self.id_edit.text(),
            limit=self.limit_spin.value(),
        )
        spatial = self.spatial_combo.currentData()
        if spatial == "drawn":
            if self.area_geom is None or self.area_geom.isEmpty():
                raise ValueError("Desenhe uma área no mapa ou troque o filtro espacial.")
            self._show_area(self.area_geom, self._describe(self.area_geom))
            params.intersects_wkt = self.area_geom.asWkt(8)
        elif spatial == "mask":
            geom, description = self._mask_geometry()  # lida na hora: segue a seleção atual
            self._show_area(geom, description)
            params.intersects_wkt = geom.asWkt(8)
        elif spatial == "extent":
            params.bbox = self._canvas_bbox_wgs84()
        if self.date_check.isChecked():
            start, end = self.date_start.date(), self.date_end.date()
            if start > end:
                start, end = end, start
            params.datetime_start = start.toString("yyyy-MM-dd") + "T00:00:00Z"
            params.datetime_end = end.toString("yyyy-MM-dd") + "T23:59:59.999Z"
        if self.cloud_check.isChecked():
            params.max_cloud_cover = self.cloud_spin.value()
        return params

    def search(self, append=False):
        if self.task is not None:
            self.task.cancel()
            self.task = None
        if self.catalog is None:
            self.load_catalog()
            if self.catalog is None:
                return
        try:
            conn = self._connection()
        except Exception as exc:  # noqa: BLE001
            self._error(str(exc))
            return
        self._save_settings()
        try:
            params = self._build_params(append)
        except ValueError as exc:
            self._error(str(exc))
            return
        self.last_params = params
        schema = self.schema_edit.text().strip() or DEFAULT_SCHEMA
        has_base = self.catalog.has_base_item

        def work(execute):
            return db.search(execute, schema, params, has_base)

        task = None

        def done(ok, result, error):
            if self.task is not task:  # busca antiga, já substituída/cancelada
                return
            self.task = None
            self.search_button.setEnabled(True)
            if not ok:
                self._error("Erro na busca: %s" % error)
                return
            self._show_results(result, append)

        self.search_button.setEnabled(False)
        self._set_status("Buscando…")
        task = SqlTask("Busca no pgSTAC", conn, work, done)
        self.task = task
        QgsApplication.taskManager().addTask(task)

    def _show_results(self, items, append):
        if not append:
            self.items = []
            self.tree.clear()
            self._clear_highlight()
        start = len(self.items)
        self.items.extend(items)
        for idx, item in enumerate(items, start):
            node = QTreeWidgetItem([item.id, item.datetime[:10], item.collection])
            node.setData(0, ROLE, ("item", idx))
            node.setIcon(0, _icon("/mIconFolder.svg"))
            tip = "Data: %s" % item.datetime
            if item.cloud_cover is not None:
                tip += "\nNuvens: %.1f %%" % item.cloud_cover
            node.setToolTip(0, tip)
            for a_idx, asset in enumerate(item.assets):
                kind = asset_utils.asset_kind(asset)
                child = QTreeWidgetItem([
                    asset.key + (" — %s" % asset.title if asset.title else ""),
                    ", ".join(asset.roles),
                    asset.media_type.split(";")[0] or kind,
                ])
                child.setData(0, ROLE, ("asset", idx, a_idx))
                child.setIcon(0, _icon(KIND_ICONS.get(kind, KIND_ICONS["unknown"])))
                child.setToolTip(0, asset.href)
                node.addChild(child)
            self.tree.addTopLevelItem(node)
        self.tree.resizeColumnToContents(1)
        self._draw_results()
        full_page = self.last_params is not None and len(items) >= self.last_params.limit
        self.more_button.setEnabled(full_page)
        self._set_status("%d item(ns) carregado(s)%s." % (
            len(self.items), " — há mais resultados" if full_page else ""))

    # ------------------------------------------------------- área de busca
    def _make_band(self, geom_name, stroke, fill, width=2, dashed=False):
        band = QgsRubberBand(self.canvas, geometry_type(geom_name))
        band.setStrokeColor(stroke)
        band.setFillColor(fill)
        band.setWidth(width)
        if dashed:
            band.setLineStyle(Qt.DashLine)
        return band

    def _toggle_draw(self, checked):
        if checked:
            if self.draw_tool is None:
                self.draw_tool = DrawSelectionTool(self.canvas)
                self.draw_tool.finished.connect(self._draw_finished)
                self.draw_tool.canceled.connect(self._draw_canceled)
                self.draw_tool.changed.connect(self._draw_progress)
            current = self.canvas.mapTool()
            if current is not self.draw_tool:
                self.previous_tool = current
            self.canvas.setMapTool(self.draw_tool)
            self.canvas.setFocus()
            self._set_status("Clique no mapa para adicionar vértices; clique direito, duplo "
                             "clique ou Enter aplica. Backspace desfaz, Esc cancela.")
        else:
            self._restore_map_tool()

    def _map_tool_changed(self, new_tool, _old_tool=None):
        if new_tool is not self.draw_tool and self.draw_button.isChecked():
            self.draw_button.blockSignals(True)
            self.draw_button.setChecked(False)
            self.draw_button.blockSignals(False)

    def _restore_map_tool(self):
        if self.draw_tool is not None and self.canvas.mapTool() is self.draw_tool:
            if self.previous_tool is not None:
                self.canvas.setMapTool(self.previous_tool)
            else:
                self.canvas.unsetMapTool(self.draw_tool)
        self.previous_tool = None
        if self.draw_button.isChecked():
            self.draw_button.blockSignals(True)
            self.draw_button.setChecked(False)
            self.draw_button.blockSignals(False)

    def _draw_progress(self, count):
        if count:
            self._set_status("%d ponto(s). Clique direito, duplo clique ou Enter para aplicar."
                             % count)

    def _draw_canceled(self):
        self._restore_map_tool()
        self._set_status("Desenho cancelado.")

    def _draw_finished(self, geom_canvas):
        self._restore_map_tool()
        self.set_area(geom_canvas, self.canvas.mapSettings().destinationCrs())

    @staticmethod
    def _to_wgs84(geometry, crs):
        geom = QgsGeometry(geometry)
        if crs != asset_utils.WGS84:
            geom.transform(QgsCoordinateTransform(crs, asset_utils.WGS84, QgsProject.instance()))
        if not geom.isEmpty() and not geom.isGeosValid():
            geom = geom.makeValid()
        return geom

    def _show_area(self, geom, description):
        """Desenha a área de busca (laranja tracejado) e atualiza o texto."""
        if self.area_band is None:
            self.area_band = self._make_band("Polygon", QColor(230, 120, 0, 230),
                                             QColor(230, 120, 0, 30), dashed=True)
        if geom.type() == geometry_type("Point"):
            self.area_band.reset(geometry_type("Point"))
            self.area_band.setIcon(QgsRubberBand.ICON_CROSS)
            self.area_band.setIconSize(14)
        else:
            self.area_band.reset(geometry_type(
                "Line" if geom.type() == geometry_type("Line") else "Polygon"))
        self.area_band.setToGeometry(geom, asset_utils.WGS84)
        self.area_label.setText(description)
        self.area_label.setStyleSheet("")

    def set_area(self, geometry, crs, description=None):
        """Define a área desenhada (geometria em qualquer SRC)."""
        geom = self._to_wgs84(geometry, crs)
        if geom.isEmpty():
            self._error("Área inválida.")
            return
        self.area_geom = geom
        self._show_area(geom, description or self._describe(geom))
        self._set_mode("drawn")
        if self.auto_search_check.isChecked():
            self.search(append=False)

    @staticmethod
    def _describe(geom):
        if geom.type() == geometry_type("Point"):
            if geom.isMultipart():
                return "%d pontos" % len(geom.asGeometryCollection())
            p = geom.asPoint()
            return "Ponto em %.5f, %.5f" % (p.y(), p.x())
        if geom.type() == geometry_type("Line"):
            return "Linha desenhada"
        area_km2 = _area_km2(geom)
        return "Polígono desenhado (%s km²)" % ("%.2f" % area_km2 if area_km2 < 100 else "%.0f" % area_km2)

    def _set_mode(self, mode):
        self.spatial_combo.blockSignals(True)
        self.spatial_combo.setCurrentIndex(self.spatial_combo.findData(mode))
        self.spatial_combo.blockSignals(False)

    # -------------------------------------------------------- máscara
    def _mask_geometry(self):
        """União das feições da camada de máscara (todas ou só as selecionadas),
        em EPSG:4326. Levanta ValueError com uma mensagem para o usuário."""
        layer = self.mask_combo.currentLayer()
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            raise ValueError("Escolha a camada de máscara.")
        only_selected = self.mask_selected_check.isChecked()
        if only_selected:
            if layer.selectedFeatureCount() == 0:
                raise ValueError("Nenhuma feição selecionada em “%s”." % layer.name())
            features = layer.getSelectedFeatures()
        else:
            features = layer.getFeatures()
        geoms = [f.geometry() for f in features if f.hasGeometry() and not f.geometry().isEmpty()]
        if not geoms:
            raise ValueError("A camada “%s” não tem geometrias para usar como máscara." % layer.name())
        union = QgsGeometry.unaryUnion(geoms)
        # Limites muito detalhados geram SQL enorme sem mudar o resultado:
        # simplifica ~5 m (no SRC da camada).
        if union.constGet().nCoordinates() > 5000:
            simplified = union.simplify(0.00005 if layer.crs().isGeographic() else 5.0)
            if not simplified.isEmpty():
                union = simplified
        geom = self._to_wgs84(union, layer.crs())
        if geom.isEmpty():
            raise ValueError("Não foi possível montar a máscara a partir de “%s”." % layer.name())
        description = "%d feição(ões) %sde “%s”" % (
            len(geoms), "selecionada(s) " if only_selected else "", layer.name())
        if geom.type() == geometry_type("Polygon"):
            description += " (%.0f km²)" % _area_km2(geom) if _area_km2(geom) >= 1 \
                else " (%.2f km²)" % _area_km2(geom)
        return geom, description

    def _mask_layer_changed(self, layer):
        if self.mask_layer is not None:
            try:
                self.mask_layer.selectionChanged.disconnect(self._mask_selection_changed)
            except (TypeError, RuntimeError):
                pass
        had_layer = self.mask_layer is not None
        self.mask_layer = layer if isinstance(layer, QgsVectorLayer) else None
        if self.mask_layer is None and had_layer and self.spatial_combo.currentData() == "mask":
            if self.area_band is not None:
                self.area_band.reset()
            self.area_label.setText("Escolha a camada de máscara.")
            self.area_label.setStyleSheet("color: gray")
            self.clear_results()
        if self.mask_layer is not None:
            self.mask_layer.selectionChanged.connect(self._mask_selection_changed)
            self.mask_selected_check.setChecked(self.mask_layer.selectedFeatureCount() > 0)
            self._set_mode("mask")
            self._mask_options_changed()

    def _mask_selection_changed(self, *_):
        if self.mask_selected_check.isChecked() and self.spatial_combo.currentData() == "mask":
            self._mask_timer.start()  # espera a seleção "assentar" antes de buscar

    def _mask_options_changed(self, *_):
        if self.mask_layer is None:
            return
        self._set_mode("mask")
        self._apply_mask(search=self.auto_search_check.isChecked())

    def _apply_mask(self, search=True):
        try:
            geom, description = self._mask_geometry()
        except ValueError as exc:
            if self.area_band is not None:
                self.area_band.reset()
            self.area_label.setText(str(exc))
            self.area_label.setStyleSheet("color: gray")
            # Sem máscara válida (ex.: seleção removida), os resultados antigos
            # não correspondem mais a nada: limpa a lista e os contornos.
            if search and self.spatial_combo.currentData() == "mask":
                self.clear_results(str(exc))
            return
        self._show_area(geom, description)
        if search and self.auto_search_check.isChecked():
            self.search(append=False)

    def _spatial_mode_changed(self, *_):
        mode = self.spatial_combo.currentData()
        if mode == "drawn" and self.area_geom is not None:
            self._show_area(self.area_geom, self._describe(self.area_geom))
        elif mode == "mask":
            self._apply_mask(search=False)
        else:
            if self.area_band is not None:
                self.area_band.reset()
            self.area_label.setText({"extent": "Busca na extensão atual do mapa.",
                                     "none": "Sem filtro espacial.",
                                     "drawn": "Nenhuma área desenhada."}[mode])
            self.area_label.setStyleSheet("color: gray")

    def clear_area(self):
        self.area_geom = None
        if self.spatial_combo.currentData() == "drawn":
            self.spatial_combo.setCurrentIndex(self.spatial_combo.findData("extent"))
        elif self.spatial_combo.currentData() != "mask":
            self._spatial_mode_changed()

    def _draw_results(self, *_):
        if self.results_band is None:
            self.results_band = self._make_band("Polygon", QColor(30, 160, 60, 220),
                                                QColor(30, 160, 60, 35), width=1)
        self.results_band.reset(geometry_type("Polygon"))
        if not self.show_results_check.isChecked():
            return
        for item in self.items:
            geom = QgsGeometry.fromWkt(item.wkt)
            if not geom.isNull():
                self.results_band.addGeometry(geom, asset_utils.WGS84, False)
        self.results_band.updatePosition()
        self.results_band.update()

    def clear_results(self, message=""):
        if self.task is not None:
            self.task.cancel()
            self.task = None
            self.search_button.setEnabled(True)
        self.items = []
        self.last_params = None
        self.tree.clear()
        self.more_button.setEnabled(False)
        self._clear_highlight()
        if self.results_band is not None:
            self.results_band.reset(geometry_type("Polygon"))
        if message:
            self._set_status(message)

    # ------------------------------------------------------------- seleção
    def _node_ref(self, node):
        if node is None:
            return None, None
        ref = node.data(0, ROLE)
        if not ref:
            return None, None
        item = self.items[ref[1]]
        asset = item.assets[ref[2]] if ref[0] == "asset" else None
        return item, asset

    def _current_item(self):
        item, _ = self._node_ref(self.tree.currentItem())
        if item is None:
            self._set_status("Selecione um item na lista.")
        return item

    def _highlight_current(self, current, _previous=None):
        item, _ = self._node_ref(current)
        if item is None:
            return
        if self.rubber_band is None:
            self.rubber_band = self._make_band("Polygon", QColor(255, 200, 0, 255),
                                               QColor(255, 200, 0, 50), width=3)
        self.rubber_band.setToGeometry(QgsGeometry.fromWkt(item.wkt), asset_utils.WGS84)

    def _clear_highlight(self):
        if self.rubber_band is not None:
            self.rubber_band.reset()

    # -------------------------------------------------------------- ações
    @staticmethod
    def _loadable(item):
        return [(item, a) for a in item.assets if asset_utils.asset_kind(a) in ("raster", "vector")]

    def load_selected(self):
        targets = []
        for node in self.tree.selectedItems():
            item, asset = self._node_ref(node)
            if item is None:
                continue
            if asset is not None:
                targets.append((item, asset))
            else:
                targets.extend(self._loadable(item))
        if not targets:
            self._set_status("Selecione itens ou assets para carregar.")
            return
        self._load_targets(targets)

    def load_all(self):
        """Carrega os assets raster/vetoriais de todos os itens da lista."""
        targets = [t for item in self.items for t in self._loadable(item)]
        if not targets:
            self._set_status("Não há assets para carregar. Faça uma busca primeiro.")
            return
        more = self.more_button.isEnabled()
        if len(targets) > LOAD_ALL_CONFIRM or more:
            text = "Carregar %d asset(s) de %d item(ns)?" % (len(targets), len(self.items))
            if more:
                text += ("\n\nHá mais resultados que ainda não foram trazidos (botão "
                         "“Mais resultados”); só os itens já listados serão carregados.")
            if not self._confirm(text):
                return
        self._load_targets(targets)

    def _confirm(self, text):
        answer = QMessageBox.question(self, "pgSTAC Browser", text,
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        return answer == QMessageBox.Yes

    def _load_targets(self, targets):
        self._save_settings()
        opts = self._load_options()
        loaded, skipped, failed = 0, 0, []
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for item, asset in targets:
                if asset_utils.find_loaded_layer(asset_utils.asset_source(asset, opts)):
                    skipped += 1  # já está no projeto
                    continue
                try:
                    ok, msg = asset_utils.load_asset(item, asset, opts)
                except Exception as exc:  # noqa: BLE001 — ex.: senha mestra recusada
                    self._error(str(exc))
                    return
                if ok:
                    loaded += 1
                else:
                    failed.append(msg)
                QgsApplication.processEvents()  # mantém o QGIS respondendo em cargas grandes
        finally:
            QGuiApplication.restoreOverrideCursor()
        summary = "%d camada(s) carregada(s)" % loaded
        if skipped:
            summary += "; %d já estava(m) no projeto" % skipped
        if failed:
            for msg in failed:
                QgsMessageLog.logMessage(msg, "pgSTAC Browser", Qgis.Warning)
            self._error("%s; %d falha(s). %s%s" % (
                summary, len(failed), failed[0],
                " (demais no Painel de mensagens de log)" if len(failed) > 1 else ""))
        else:
            self._set_status(summary + ".")

    def _double_clicked(self, node, _column):
        item, asset = self._node_ref(node)
        if asset is None:
            return
        if asset_utils.asset_kind(asset) in ("preview", "metadata", "document"):
            self.open_external(asset)
            return
        self.load_selected()

    def open_external(self, asset):
        """Abre PDF, planilha, miniatura etc. no programa padrão do sistema."""
        url = asset_utils.external_url(asset.href)
        if url is None:
            self._error("Não dá para abrir %s fora do QGIS: o arquivo está no MinIO (s3://) "
                        "e não tem um link http. O href foi copiado." % asset.key)
            QGuiApplication.clipboard().setText(asset.href)
            return
        if not QDesktopServices.openUrl(url):
            self._error("O sistema não conseguiu abrir %s." % asset.href)

    def add_footprints(self):
        if not self.items:
            self._set_status("Faça uma busca primeiro.")
            return
        layer = asset_utils.footprints_layer(self.items)
        QgsProject.instance().addMapLayer(layer)
        self._set_status("Camada de footprints com %d feição(ões) adicionada." % layer.featureCount())

    def _item_layers(self, item, opts):
        """Camadas do projeto que vieram dos assets deste item."""
        layers = []
        for asset in item.assets:
            layer = asset_utils.find_loaded_layer(asset_utils.asset_source(asset, opts))
            if layer is not None:
                layers.append(layer)
        return layers

    def zoom_to_current(self):
        """Zoom nos itens selecionados na lista; sem seleção, nas imagens desta
        lista que estão no mapa (ex.: depois de “Carregar tudo”)."""
        opts = self._load_options()
        selected, seen = [], set()
        for node in self.tree.selectedItems() or ([self.tree.currentItem()]
                                                   if self.tree.currentItem() else []):
            item, _ = self._node_ref(node)
            if item is not None and item.id not in seen:
                seen.add(item.id)
                selected.append(item)
        if selected:
            targets, what = selected, "%d item(ns) selecionado(s)"
        else:
            targets = [item for item in self.items if self._item_layers(item, opts)]
            what = "%d item(ns) carregado(s) no mapa"
            if not targets:
                targets, what = self.items, "%d item(ns) da lista (nenhum carregado no mapa)"
        if not targets:
            self._set_status("Faça uma busca primeiro.")
            return

        dest = self.canvas.mapSettings().destinationCrs()
        project = QgsProject.instance()
        bbox = QgsRectangle()
        for item in targets:
            layers = self._item_layers(item, opts)
            if layers:  # extensão real das imagens no mapa
                for layer in layers:
                    ext = layer.extent()
                    if dest.isValid() and layer.crs().isValid() and layer.crs() != dest:
                        ext = QgsCoordinateTransform(layer.crs(), dest, project).transformBoundingBox(ext)
                    bbox.combineExtentWith(ext)
            else:  # contorno do item no catálogo
                geom = QgsGeometry.fromWkt(item.wkt)
                if geom.isNull():
                    continue
                ext = geom.boundingBox()
                if dest.isValid() and dest != asset_utils.WGS84:
                    ext = QgsCoordinateTransform(asset_utils.WGS84, dest, project).transformBoundingBox(ext)
                bbox.combineExtentWith(ext)
        if bbox.isNull():
            return
        if bbox.width() == 0 or bbox.height() == 0:  # ponto
            bbox.grow(0.001 if dest.isGeographic() else 100)
        else:
            bbox.scale(1.1)
        self.canvas.setExtent(bbox)
        self.canvas.refresh()
        self._set_status("Zoom em " + what % len(targets) + ".")

    def show_json(self):
        node = self.tree.currentItem()
        item, asset = self._node_ref(node)
        if item is None:
            self._set_status("Selecione um item na lista.")
            return
        JsonDialog(item.id, item.data, self).exec_()

    def copy_href(self):
        hrefs = []
        for node in self.tree.selectedItems():
            _, asset = self._node_ref(node)
            if asset is not None:
                hrefs.append(asset.href)
        if hrefs:
            QGuiApplication.clipboard().setText("\n".join(hrefs))
            self._set_status("%d href(s) copiado(s)." % len(hrefs))

    def _context_menu(self, pos):
        node = self.tree.itemAt(pos)
        item, asset = self._node_ref(node)
        if item is None:
            return
        menu = QMenu(self)
        menu.addAction(_icon("/mActionAddLayer.svg"), "Carregar", self.load_selected)
        if asset is not None:
            menu.addAction("Copiar href", self.copy_href)
            if asset_utils.external_url(asset.href) is not None:
                menu.addAction("Abrir no programa padrão", lambda: self.open_external(asset))
        menu.addAction(_icon("/mActionZoomToSelected.svg"), "Zoom no(s) item(ns)", self.zoom_to_current)
        menu.addAction("Ver JSON do item", self.show_json)
        menu.exec_(self.tree.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------ mensagens
    def _set_status(self, text):
        self.status.setStyleSheet("")
        self.status.setText(text)

    def _error(self, text):
        self.status.setStyleSheet("color: #b00020")
        self.status.setText(text)
        self.iface.messageBar().pushMessage("pgSTAC Browser", text, Qgis.Warning, 8)

    # --------------------------------------------------------------- limpeza
    def cleanup(self):
        if self.task is not None:
            self.task.cancel()
            self.task = None
        try:
            self.canvas.mapToolSet.disconnect(self._map_tool_changed)
        except TypeError:
            pass
        self._mask_timer.stop()
        self._mask_layer_changed(None)
        self._restore_map_tool()
        if self.draw_tool is not None:
            self.draw_tool.remove_bands()
            self.draw_tool = None
        for attr in ("rubber_band", "results_band", "area_band"):
            band = getattr(self, attr)
            if band is not None:
                self.canvas.scene().removeItem(band)
                setattr(self, attr, None)

    def closeEvent(self, event):
        self._restore_map_tool()
        for band in (self.rubber_band, self.results_band, self.area_band):
            if band is not None:
                band.reset()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        # Ao reabrir o painel, redesenha a área e os resultados.
        if self.area_geom is not None and self.area_band is not None:
            self.area_band.setToGeometry(self.area_geom, asset_utils.WGS84)
        if self.items:
            self._draw_results()
