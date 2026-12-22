"""批量发现和补录华住会门店。运行 python -m hotel_price.sync_catalog --help。"""
import argparse
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from email.utils import parsedate_to_datetime

import requests

from hotel_price.discovery import OfficialSearchError, records_from_response, search_official
from utils import hotel_catalog, hotel_tools

MIN_INTERVAL = 8
REFRESH_SECONDS = 7 * 24 * 60 * 60


def city_key(city):
    return city.strip().removesuffix("市")


def search_plan(cities, brands):
    # 先建立各城市的覆盖，再细查指定品牌。
    return [(city, city) for city in cities] + [(city, brand) for city in cities for brand in brands]


def verified_hotels(data, city):
    hotels = {}
    for hotel in records_from_response(data):
        if city_key(hotel["城市名"]) == city_key(city):
            hotels[hotel["酒店ID"]] = hotel
    return list(hotels.values())


def cooldown_for(error, now):
    if not isinstance(error, OfficialSearchError):
        return 60
    cooldown = 30 * 60
    if error.retry_after:
        try:
            delay = int(error.retry_after)
        except ValueError:
            try:
                delay = parsedate_to_datetime(error.retry_after).timestamp() - now
            except (ValueError, TypeError, OverflowError):
                delay = 0
        cooldown = max(cooldown, delay)
    return cooldown


def run_batch(db, plan, known_ids, *, interval, max_requests, dry_run, search):
    attempted = added = skipped = 0
    checked_at = {(city, keyword): stamp for city, keyword, stamp in db.execute("SELECT * FROM searches")}
    # 有预算限制时先处理从未查询的城市和品牌，然后优先重查最早的记录。
    for city, keyword in sorted(plan, key=lambda item: checked_at.get(item, 0)):
        previous = checked_at.get((city, keyword))
        if previous is not None and time.time() - previous < REFRESH_SECONDS:
            skipped += 1
            continue
        if attempted >= max_requests:
            break
        now = time.time()
        blocked_until = hotel_catalog.timestamp(db, "blocked_until")
        if blocked_until > now:
            print(f"官网访问冷却中，最早可在 {datetime.fromtimestamp(blocked_until):%Y-%m-%d %H:%M:%S} 再运行。", flush=True)
            return 2
        delay = hotel_catalog.timestamp(db, "last_request") + interval - now
        if delay > 0:
            time.sleep(delay)
        hotel_catalog.remember(db, "last_request", time.time())
        attempted += 1
        try:
            records = verified_hotels(search(city, keyword), city)
        except (OfficialSearchError, requests.RequestException) as exc:
            now = time.time()
            cooldown = cooldown_for(exc, now)
            hotel_catalog.remember(db, "blocked_until", now + cooldown)
            detail = str(exc) if isinstance(exc, OfficialSearchError) else type(exc).__name__
            print(f"{city} / {keyword} 查询停止（{detail}）。已保留此前进度。", flush=True)
            return 2
        fresh = [hotel for hotel in records if hotel["酒店ID"] not in known_ids]
        now = int(time.time())
        if not dry_run:
            for hotel in fresh:
                hotel.update(来源="华住会官网门店搜索", 核实时间=now, 检索词=keyword)
            added += hotel_catalog.save_search(db, city, keyword, fresh, now)
        else:
            added += len(fresh)
        known_ids.update(hotel["酒店ID"] for hotel in fresh)
        print(f"{city} / {keyword} · 官网门店 {len(records)} 家 · {'可补录' if dry_run else '新增'} {len(fresh)} 家", flush=True)
    print(f"本批请求 {attempted} 次，跳过近期已查 {skipped} 项，{'可补录' if dry_run else '新增'} {added} 家。", flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--city", action="append", help="城市，可重复指定")
    scope.add_argument("--all", action="store_true", help="按现有库中的城市分批补录，优先未查城市")
    parser.add_argument("--brand", action="append", default=[], help="额外搜索的品牌，可重复指定")
    parser.add_argument("--interval", type=float, default=MIN_INTERVAL, help="请求起始间隔秒数，最低 8 秒")
    parser.add_argument("--max-requests", type=int, default=10, help="每次运行的请求预算，默认 10")
    parser.add_argument("--dry-run", action="store_true", help="预览数量，不写入酒店记录或完成进度")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < MIN_INTERVAL or args.max_requests < 1:
        parser.error("间隔至少 8 秒，请求预算至少 1 次")

    path = hotel_catalog.CATALOG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 独立锁文件上的事务贯穿整批，多个进程共用同一访问节奏。
        with closing(sqlite3.connect(path.with_name("hotel_catalog.lock.db"), timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with closing(hotel_catalog.open_catalog(path)) as db, requests.Session() as session:
                hotels = hotel_tools._load_hotel_db()
                cities = args.city or sorted({hotel["城市名"] for hotel in hotels if hotel.get("城市名")})
                cities = list(dict.fromkeys(city_key(city) for city in cities if city_key(city)))
                brands = list(dict.fromkeys(brand.strip() for brand in args.brand if brand.strip()))
                if not cities:
                    parser.error("未找到可查询的城市，请使用 --city 指定")
                return run_batch(db, search_plan(cities, brands), {str(h["酒店ID"]) for h in hotels},
                                 interval=args.interval, max_requests=args.max_requests, dry_run=args.dry_run,
                                 search=lambda city, keyword: search_official(city, keyword, session=session))
    except sqlite3.OperationalError as exc:
        print(f"同步无法继续，可能已有补录程序运行或数据库无法写入（{exc}）。", flush=True)
        return 2
    except KeyboardInterrupt:
        print("已停止，本次已完成的进度仍然有效。", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
