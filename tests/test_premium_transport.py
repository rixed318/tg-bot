from __future__ import annotations

import os
from pathlib import Path

from tg_bot import premium_transport


def test_configured_owner_id_reads_env_file(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "bot.env"
    env_file.write_text("BOT_USERNAME=test\nTG_BOT_OWNER_ID=1028922964\n", encoding="utf-8")
    monkeypatch.delenv("TG_BOT_OWNER_ID", raising=False)
    monkeypatch.setenv("TG_BOT_ENV_FILE", str(env_file))
    assert premium_transport.configured_owner_id() == 1028922964


def test_harden_session_permissions_restricts_dir_and_files(tmp_path: Path) -> None:
    session_dir = tmp_path / "userbot"
    session_dir.mkdir(mode=0o755)
    prefix = session_dir / "owner"
    session_file = Path(f"{prefix}.session")
    journal_file = Path(f"{prefix}.session-journal")
    session_file.write_bytes(b"secret")
    journal_file.write_bytes(b"journal")
    os.chmod(session_dir, 0o755)
    os.chmod(session_file, 0o644)
    os.chmod(journal_file, 0o644)

    premium_transport.harden_session_permissions(str(prefix))

    assert (session_dir.stat().st_mode & 0o777) == 0o700
    assert (session_file.stat().st_mode & 0o777) == 0o600
    assert (journal_file.stat().st_mode & 0o777) == 0o600
