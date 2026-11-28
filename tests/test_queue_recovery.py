from pathlib import Path

from tg_bot.queue_db import connect, enqueue, recover_processing_tasks


def test_processing_task_can_be_recovered_after_worker_restart(tmp_path: Path) -> None:
    database_path = tmp_path / "queue.db"
    enqueue(
        chat_id=-100,
        thread_id=None,
        message_id=7,
        reply_to_message_id=None,
        sender_id=42,
        sender_name="Руслан",
        text="test",
        reply_context=None,
        path=database_path,
    )
    with connect(database_path) as database:
        database.execute("update tasks set status='processing', attempts=1")
        assert recover_processing_tasks(database) == [1]
        row = database.execute("select status, attempts, error from tasks").fetchone()
    assert dict(row) == {
        "status": "queued",
        "attempts": 0,
        "error": "worker restarted while task was processing",
    }
