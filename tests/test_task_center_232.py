"""任务中心明细测试，复用离线假客户端。"""
from test_task_center_ux import dialog, QtWidgets


def paper(pid, status, disposition=None, **data):
    result = data.pop("result", {})
    if disposition:
        result["disposition"] = disposition
    return dict(id=pid, paper_id=pid, status=status, result=result, **data)


def test_acquisition_results_and_elapsed(dialog):
    items = [paper(1, "failed", "blocked", source="cdp", attempts=0, reason="no doi"),
             paper(2, "succeeded", "existing", attempts=0),
             paper(3, "succeeded", "downloaded", source="cdp", attempts=1,
                   started_at="2026-01-01T00:00:00+00:00", finished_at="2026-01-01T00:01:03+00:00"),
             paper(4, "failed", "failed", attempts=1, source="multisource", outcome="verification_required"),
             paper(5, "succeeded", "skipped", attempts=0)]
    dialog.render(dict(id=1, task_type="acquire_plan", status="partial", items=items))
    row = dialog.table.topLevelItem
    assert [row(i).text(1) for i in range(4)] == ["未发起", "已有全文", "新增全文", "失败"]
    assert "本次成功 1 项" in dialog.summary.text()
    assert row(4).text(1) == "已跳过"
    assert row(0).text(2) == "CDP 未启动"
    assert "缺少 DOI" in row(0).text(5)
    assert row(1).text(4) == "—"
    assert "CDP" in row(2).text(2)
    assert row(2).text(4) == "1 分 03 秒"
    assert "镜像要求验证" in row(3).text(5)
    assert all(b.isHidden() for b in dialog.actions.values())


def test_filters_and_cdp_pending_are_per_paper(dialog):
    dialog.pending = {"paper_id": 3, "reason": "网页验证", "actions": ["continue"]}
    items = [paper(1, "queued", attempts=1,
                   result={"history": [{"source": "multisource", "outcome": "verification_required"}]}),
             paper(2, "running", source="multisource", updated_at="2020-01-01T00:00:00Z"),
             paper(3, "awaiting_user", source="cdp"), paper(4, "failed", "failed")]
    dialog.render(dict(id=1, task_type="acquire_plan", status="running", items=items,
                       params={"chains": ["multisource", "cdp"]}))
    row = dialog.table.topLevelItem
    assert row(0).text(1) == "待换源"
    assert "下一步 CDP" in row(0).text(5) and "镜像要求验证" in row(0).text(5)
    assert "CDP" not in row(0).text(2)
    for mode, index in (("manual", 2), ("stalled", 1), ("error", 3)):
        dialog.item_filter.setCurrentIndex(dialog.item_filter.findData(mode))
        assert [i for i in range(4) if not row(i).isHidden()] == [index]
        assert dialog.table.currentItem() == row(index)
        assert dialog.actions["continue"].isHidden() == (mode != "manual")
    dialog.locate_active.click()
    assert dialog.table.currentItem() == row(2) and not row(2).isHidden()


def test_selected_retry_keeps_multiple_rows_across_poll(dialog, monkeypatch):
    row = dialog.table.topLevelItem
    before = row(3)
    dialog.table.setCurrentItem(before)
    row(6).setSelected(True)
    row(7).setSelected(True)
    dialog.api.tasks[1]["items"][7]["status"] = "succeeded"
    dialog.refresh()
    dialog.pool.complete()
    assert row(3) is before
    assert len(dialog.table.selectedItems()) == 3
    box = QtWidgets.QMessageBox
    monkeypatch.setattr(box, "question", lambda *_: box.Yes)
    dialog.retry_selected.click()
    dialog.pool.complete()
    assert dialog.api.posts == [("/api/v1/tasks/1/retry",
                                 {"inspection_acknowledged": False, "item_ids": [4, 7]})]


def test_empty_filter_does_not_retry_hidden_items(dialog):
    dialog.item_filter.setCurrentIndex(dialog.item_filter.findData("manual"))
    assert not dialog.retry_selected.isEnabled()
    assert dialog.table.currentItem() is None
    assert "没有符合" in dialog.details.toPlainText()
