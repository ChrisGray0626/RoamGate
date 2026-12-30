"""自动化测试使用独立临时目录，不接触本地联调库。"""
import tempfile
from pathlib import Path


def temporary_workspace():
    root = Path(__file__).resolve().parents[1] / ".dev"
    root.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root, prefix="test-")
