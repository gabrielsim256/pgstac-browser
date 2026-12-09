"""Ferramenta de mapa para desenhar a área de busca (polígono ou ponto).

Clique esquerdo: adiciona vértice.  Clique direito, duplo clique ou Enter:
aplica.  Backspace: desfaz o último ponto.  Esc: cancela.
Com 1 vértice a busca é por ponto; com 2, por linha; com 3 ou mais, polígono.
"""

from qgis.core import Qgis, QgsGeometry, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor


def geometry_type(name):
    """Compatível com QGIS < 3.30 (QgsWkbTypes) e >= 3.30 (Qgis.GeometryType)."""
    try:
        return getattr(Qgis.GeometryType, name)
    except AttributeError:
        from qgis.core import QgsWkbTypes
        return getattr(QgsWkbTypes, name + "Geometry")


class DrawSelectionTool(QgsMapTool):
    # Geometria no SRC do mapa.
    finished = pyqtSignal(QgsGeometry)
    canceled = pyqtSignal()
    changed = pyqtSignal(int)  # número de vértices

    def __init__(self, canvas):
        super().__init__(canvas)
        self.points = []
        self.setCursor(Qt.CrossCursor)
        self.band = QgsRubberBand(canvas, geometry_type("Polygon"))
        self.band.setStrokeColor(QColor(230, 120, 0, 230))
        self.band.setFillColor(QColor(230, 120, 0, 40))
        self.band.setWidth(2)
        self.band.setLineStyle(Qt.DashLine)
        self.vertices = QgsRubberBand(canvas, geometry_type("Point"))
        self.vertices.setColor(QColor(230, 120, 0))
        self.vertices.setIconSize(8)
        self.vertices.setIcon(QgsRubberBand.ICON_CIRCLE)

    # ------------------------------------------------------------ edição
    def add_point(self, point: QgsPointXY):
        if self.points:
            last = self.points[-1]
            tol = self.canvas().mapUnitsPerPixel() * 2
            if abs(last.x() - point.x()) <= tol and abs(last.y() - point.y()) <= tol:
                return  # clique repetido (ex.: duplo clique)
        self.points.append(QgsPointXY(point))
        self._redraw()

    def undo(self):
        if self.points:
            self.points.pop()
            self._redraw()

    def geometry(self) -> QgsGeometry:
        if len(self.points) == 1:
            return QgsGeometry.fromPointXY(self.points[0])
        if len(self.points) == 2:
            return QgsGeometry.fromPolylineXY(self.points)
        if len(self.points) >= 3:
            return QgsGeometry.fromPolygonXY([self.points + [self.points[0]]])
        return QgsGeometry()

    def finish(self):
        geom = self.geometry()
        self.reset()
        if geom.isNull():
            self.canceled.emit()
        else:
            self.finished.emit(geom)

    def cancel(self):
        self.reset()
        self.canceled.emit()

    def reset(self):
        self.points = []
        self.band.reset(geometry_type("Polygon"))
        self.vertices.reset(geometry_type("Point"))
        self.changed.emit(0)

    def _redraw(self, hover: QgsPointXY = None):
        pts = list(self.points) + ([hover] if hover is not None else [])
        self.band.reset(geometry_type("Polygon"))
        for p in pts:
            self.band.addPoint(p, False)
        self.band.show()
        self.band.updatePosition()
        self.band.update()
        self.vertices.reset(geometry_type("Point"))
        for p in self.points:
            self.vertices.addPoint(p, False)
        self.vertices.updatePosition()
        self.vertices.update()
        self.changed.emit(len(self.points))

    # ------------------------------------------------------------ eventos
    def canvasMoveEvent(self, event):
        if self.points:
            self._redraw(event.mapPoint())

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.add_point(event.mapPoint())
        elif event.button() == Qt.RightButton:
            self.finish()

    def canvasDoubleClickEvent(self, event):
        self.add_point(event.mapPoint())
        self.finish()

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key_Backspace, Qt.Key_Delete):
            self.undo()
            event.accept()
        elif key == Qt.Key_Escape:
            self.cancel()
            event.accept()
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            self.finish()
            event.accept()
        else:
            event.ignore()

    def deactivate(self):
        if self.points:
            self.reset()
        super().deactivate()

    def remove_bands(self):
        scene = self.canvas().scene()
        for band in (self.band, self.vertices):
            scene.removeItem(band)
