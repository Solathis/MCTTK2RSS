"""mcttk/news/converter/cli.py — 转换器命令行入口。"""

import argparse
from pathlib import Path

from mcttk.core.log_setup import log_error, log_info, log_warning
from mcttk.core.utils import CONFIG_DIR
from mcttk.news.converter.core import J2MMConverter
from mcttk.news.converter.files import (
    _load_json,
    _load_modules,
    _save,
)


def main():
    parser = argparse.ArgumentParser(description='mcttk/news/converter.py — JSON 到 BBCode/Markdown 转换器')
    parser.add_argument('input', nargs='?', help='输入 JSON 文件路径')
    parser.add_argument('--batch', metavar='DIR', help='批量转换目录')
    parser.add_argument('-o', '--output', help='输出路径')
    parser.add_argument('-m', '--modules', help='模块配置文件路径')
    parser.add_argument('--bbcode-only', action='store_true', help='仅输出 BBCode')
    parser.add_argument('--markdown-only', action='store_true', help='仅输出 Markdown')
    args = parser.parse_args()

    if not args.modules:
        default_cfg = Path(CONFIG_DIR) / 'modules_config.json'
        if default_cfg.exists():
            args.modules = str(default_cfg)

    if args.batch:
        in_dir = Path(args.batch)
        out_dir = Path(args.output) if args.output else in_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        modules = _load_modules(args.modules)
        conv = J2MMConverter(modules)
        json_files = list(in_dir.glob('*.json'))
        if not json_files:
            log_warning(f'未找到 JSON 文件: {in_dir}')
            return
        ok = 0
        for jf in json_files:
            try:
                data = _load_json(str(jf))
                stem = jf.stem
                if not args.markdown_only:
                    _save(conv.convert_to_bbcode(data), str(out_dir / f'{stem}.txt'))
                if not args.bbcode_only:
                    _save(conv.convert_to_markdown(data), str(out_dir / f'{stem}.md'))
                ok += 1
            except Exception as e:
                log_error(f'[错误] {jf.name}: {e}')
        log_info(f'\n完成：{ok}/{len(json_files)}')
    elif args.input:
        modules = _load_modules(args.modules)
        data = _load_json(args.input)
        conv = J2MMConverter(modules)
        stem = args.output or Path(args.input).stem
        if not args.markdown_only:
            _save(conv.convert_to_bbcode(data), f'{stem}.txt')
        if not args.bbcode_only:
            _save(conv.convert_to_markdown(data), f'{stem}.md')
    else:
        parser.print_help()
