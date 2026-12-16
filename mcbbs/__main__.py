"""mcbbs/__main__.py — 支持 `python -m mcbbs` 运行 MCBBS 独立命令行入口。"""

from log_setup import setup_logging
from mcbbs.cli import main
from utils import load_dotenv

if __name__ == "__main__":
    load_dotenv()
    setup_logging()
    main()
