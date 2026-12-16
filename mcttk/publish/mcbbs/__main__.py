"""mcttk/publish/mcbbs/__main__.py — 支持 `python -m mcttk.publish.mcbbs` 运行 MCBBS 独立命令行入口。"""

from mcttk.core.log_setup import setup_logging
from mcttk.core.utils import load_dotenv
from mcttk.publish.mcbbs.cli import main

if __name__ == "__main__":
    load_dotenv()
    setup_logging()
    main()
