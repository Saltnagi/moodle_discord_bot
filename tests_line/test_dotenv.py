import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROOT_MODULES = ["config.py", "database.py", "moodle.py", "errors.py", "health.py", "syllabus.py", "single_instance.py", "url_crypto.py"]


def test_env_file_is_loaded_before_settings(tmp_path):
    """.env に書いたトークンが settings に反映される（読み込み順の不具合の再発防止）。
    本物の .env には触れないよう、リポジトリの写しを一時フォルダに作って確かめる。"""
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "line_bot", repo / "line_bot", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ROOT_MODULES:
        shutil.copy(ROOT / name, repo / name)
    (repo / ".env").write_text(
        "LINE_CHANNEL_ACCESS_TOKEN=from-dotenv\nLINE_CHANNEL_SECRET=sec\nMOODLE_ALLOWED_HOSTS=a.example.jp\n"
    )
    code = textwrap.dedent("""
        import os
        for k in ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_CHANNEL_SECRET"):
            os.environ.pop(k, None)
        import line_bot.admin  # admin / main と同じ import 順
        from line_bot import settings
        print(settings.ACCESS_TOKEN, settings.CHANNEL_SECRET)
    """)
    env = {"LINE_DATA_DIR": str(tmp_path / "data"), "PATH": "", "SYSTEMROOT": ""}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(repo), env=env)
    assert out.stdout.strip() == "from-dotenv sec", out.stderr
