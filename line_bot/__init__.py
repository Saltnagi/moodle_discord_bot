"""Moodle通知Bot：LINE版。

既存のルート直下のモジュール（moodle.py / database.py / health.py / syllabus.py / config.py）を
そのまま再利用する。Discord版とはDBを分けるため、config が読み込まれる前に DATA_DIR を切り替える。
（このパッケージを最初に import すること）
"""
import os

# .env を、settings.py や config.py が環境変数を読むより前に読み込む。
# （settings.py は import した時点で環境変数を読むため、ここで先に読み込んでおかないと、
#   .env に書いたトークンが空のままになる）
try:
    from dotenv import load_dotenv

    load_dotenv()  # このファイルの場所から上へ向かって .env を探す（既にある環境変数は上書きしない）
except ImportError:
    pass

_DATA_DIR = os.environ.get("LINE_DATA_DIR", "data_line")
os.environ["DATA_DIR"] = _DATA_DIR
os.makedirs(_DATA_DIR, exist_ok=True)
