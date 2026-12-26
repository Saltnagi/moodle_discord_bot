import os
import sys
from cryptography.fernet import Fernet

os.environ.setdefault("URL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

# プロジェクトルートをインポートパスに追加
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
