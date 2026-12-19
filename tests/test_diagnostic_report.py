from m3u8_downloader.gui_v2 import MainWindow
from m3u8_downloader.tasking import TaskService, SQLiteTaskRepository, CreateTaskRequest


def test_export_report_excludes_raw_messages_and_old_logs(qtbot, tmp_path, monkeypatch):
    service = TaskService(SQLiteTaskRepository(tmp_path / "tasks.db"))
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://private.test/secret.m3u8?token=sensitive",
        save_directory=str(tmp_path)))[0]
    service.add_log(task.id, "错误", "下载", "HTTP 401")
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._force_exit = True
    service.add_log(task.id, "错误", "下载", "分片序号 19 下载异常：HTTP 403 Cookie: sensitive 密钥 secret")
    service.add_log(task.id, "信息", "提取", "HTTP 503")
    window.log_scope_combo.setCurrentIndex(1)
    window.log_level_combo.setCurrentIndex(window.log_level_combo.findData("错误"))
    report = tmp_path / "report.txt"
    monkeypatch.setattr("m3u8_downloader.gui_v2.QFileDialog.getSaveFileName",
                        lambda *_: (str(report), ""))
    window.export_diagnostics_button.click()
    text = report.read_text(encoding="utf-8-sig")
    assert "HTTP 403" in text and "下载项" in text and "分片序号 19" in text
    for raw in ("sensitive", "secret", "private.test", str(tmp_path), task.id, "HTTP 401", "HTTP 503", "Cookie"):
        assert raw not in text
    window.clear_logs_button.click()
    window.export_diagnostics_button.click()
    assert "HTTP 403" not in report.read_text(encoding="utf-8-sig")


def test_report_scope_and_recent_events(qtbot, tmp_path, monkeypatch):
    service = TaskService(SQLiteTaskRepository(tmp_path / "tasks.db"))
    a, b = service.create_tasks(CreateTaskRequest(
        addresses="https://test.invalid/a.m3u8\nhttps://test.invalid/b.m3u8",
        save_directory=str(tmp_path)))
    window = MainWindow(service)
    qtbot.addWidget(window)
    window._force_exit = True
    target = tmp_path / "report.txt"
    monkeypatch.setattr("m3u8_downloader.gui_v2.QFileDialog.getSaveFileName",
                        lambda *_: (str(target), ""))
    window.export_diagnostics_button.click()
    assert not target.exists()
    window._show_task_by_id(a.id)
    service.add_log(a.id, "错误", "下载", "HTTP 410")
    service.add_log(b.id, "错误", "下载", "HTTP 502")
    window.export_diagnostics_button.click()
    content = target.read_text(encoding="utf-8-sig")
    assert "HTTP 410" in content and "HTTP 502" not in content
    assert content.count("下载项") == 1
    assert service.list_logs(after_id=window._log_session_start_id, latest=1)[0].task_id == b.id


def test_recovery_report_distinguishes_actions_from_results(tmp_path):
    from m3u8_downloader.diagnostics import report
    service = TaskService(SQLiteTaskRepository(tmp_path / "tasks.db"))
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://private.test/a.m3u8", save_directory=str(tmp_path)))[0]
    service.add_log(task.id, "信息", "下载", "时长异常，正在按分片时间线重新合并")
    service.add_log(task.id, "信息", "下载", "完整性修复成功：重新合并 secret")
    text = report(service, task.id, None, 0)
    assert "动作：重新合并" in text and "结果：修复成功" in text and "secret" not in text
