"""Инструменты бота из командной строки — поиск, чтение страниц, ссылки.

Тот же движок, что у бота: Startpage через настоящий Chromium. Отличается
от обычных поисковых API тем, что видит русскоязычную выдачу и открывает
сайты на JavaScript.

Примеры:
    python search.py симфония эволюции ranobelib
    python search.py -u https://ranobelib.me/ru/book/270326--jinhua-sishiliu-yi-chongzou
    python search.py -l https://ranobelib.me/ru/book/270326--... --filter read
    python search.py -f "договор аренды" --type pdf
    python search.py -i закат над морем
"""
import argparse
import asyncio
import logging
import sys


async def run(args) -> str:
    import browser
    import tools

    tools.start_request()
    try:
        query = " ".join(args.query)
        if args.url:
            return await tools.open_url(args.url, use_browser=args.js)
        if args.links:
            return await tools.list_links(args.links, args.filter or "")
        if args.files:
            return await tools.search_files(query or args.files, args.type or "")
        if args.images:
            return await tools.search_images(query or args.images)
        if not query:
            return "Нечего искать. Укажи запрос или ключ -u/-l/-f/-i."
        return await tools.web_search(query)
    finally:
        await browser.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Поиск и чтение страниц движком бота",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("query", nargs="*", help="поисковый запрос")
    parser.add_argument("-u", "--url", help="открыть страницу и показать текст")
    parser.add_argument("-l", "--links", metavar="URL", help="собрать ссылки со страницы")
    parser.add_argument("--filter", help="фильтр ссылок по подстроке (для -l)")
    parser.add_argument("-f", "--files", nargs="?", const="", help="искать файлы")
    parser.add_argument("--type", help="расширение файла: pdf, epub, fb2, docx")
    parser.add_argument("-i", "--images", nargs="?", const="", help="искать картинки")
    parser.add_argument("--js", action="store_true", help="сразу открывать через браузер")
    parser.add_argument("-v", "--verbose", action="store_true", help="показывать ход работы")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )

    # Консоль Windows не умеет UTF-8 по умолчанию — иначе кириллица падает.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    print(asyncio.run(run(args)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
