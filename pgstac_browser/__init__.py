def classFactory(iface):  # noqa: N802 — nome exigido pelo QGIS
    from .plugin import PgStacBrowserPlugin

    return PgStacBrowserPlugin(iface)
