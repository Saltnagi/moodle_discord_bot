"""Moodle通知Bot：LINE版。

既存のルート直下のモジュール（moodle.py / database.py / health.py / syllabus.py / config.py）を
そのまま再利用する。Discord版とはDBを分けるため、config が読み込まれる前に DATA_DIR を切り替える。
（このパッケージを最初に import すること）
"""
import os

_DATA_DIR = os.environ.get("LINE_DATA_DIR", "data_line")
os.environ["DATA_DIR"] = _DATA_DIR
os.makedirs(_DATA_DIR, exist_ok=True)
