import os

from qgis.core import QgsMessageLog
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from . import assets
from .dock import PgStacDock

MENU = "&pgSTAC Browser"


class PgStacBrowserPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None

    def initGui(self):
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
        self.action = QAction(icon, "pgSTAC Browser", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.setToolTip("Buscar e carregar assets do pgSTAC")
        self.action.triggered.connect(self.toggle_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToDatabaseMenu(MENU, self.action)
        # Projetos salvos com camadas /vsis3/ precisam do endpoint e das
        # credenciais do MinIO já na abertura, antes de o painel ser usado.
        QTimer.singleShot(0, self._apply_gdal_options)

    @staticmethod
    def _apply_gdal_options():
        opts = assets.load_options()
        if not (opts.get("s3_endpoint") or opts.get("s3_authcfg")):
            return
        try:
            assets.apply_gdal_options(opts)
        except Exception as exc:  # noqa: BLE001
            QgsMessageLog.logMessage("MinIO: %s" % exc, "pgSTAC Browser")

    def toggle_dock(self, checked):
        if self.dock is None:
            self.dock = PgStacDock(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
            self.dock.visibilityChanged.connect(self.action.setChecked)
        self.dock.setVisible(checked)

    def unload(self):
        if self.dock is not None:
            self.dock.cleanup()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            self.iface.removePluginDatabaseMenu(MENU, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action = None
