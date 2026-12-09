"""Executa consultas em segundo plano para não travar o QGIS."""

from qgis.core import QgsFeedback, QgsTask


class SqlTask(QgsTask):
    """Roda ``work(execute)`` numa thread do gerenciador de tarefas.

    ``execute(sql)`` usa a conexão PostgreSQL salva no QGIS (com as credenciais
    do próprio QGIS). ``on_done(ok, result, error)`` é chamado na thread
    principal ao terminar.
    """

    def __init__(self, description, connection, work, on_done):
        super().__init__(description, QgsTask.CanCancel)
        self.connection = connection
        self.work = work
        self.on_done = on_done
        self.feedback = QgsFeedback()
        self.result = None
        self.error = None

    def _execute(self, sql):
        return self.connection.executeSql(sql, self.feedback)

    def run(self):
        try:
            self.result = self.work(self._execute)
            return not self.isCanceled()
        except Exception as exc:  # noqa: BLE001 — mensagem vai para a interface
            self.error = exc
            return False

    def cancel(self):
        self.feedback.cancel()
        super().cancel()

    def finished(self, ok):
        if self.isCanceled() and self.error is None:
            self.error = RuntimeError("Consulta cancelada.")
        self.on_done(ok, self.result, self.error)
