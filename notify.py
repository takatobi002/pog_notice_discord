"""
週次通知メイン処理。

使い方:
  python notify.py schedule           # 今週の出走予定を投稿（金曜夜実行想定）
  python notify.py results            # 今週の土日レース結果を投稿（日曜夜実行想定）
  python notify.py results --skip-if-monday-race
      # 日曜用: 出走予定キャッシュに月曜のレースがあれば投稿せず終了（月曜にまとめる）
  python notify.py results --only-if-monday-race
      # 月曜用: 出走予定キャッシュに月曜のレースがなければ投稿せず終了。
      # あれば土〜月の結果をまとめて投稿（3連休などの変則開催向け）
  python notify.py schedule --dry-run # Discord投稿せずターミナルに表示
  python notify.py results  --dry-run
"""

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import discord_notify
import netkeiba

HORSES_FILE = Path(__file__).parent / "horses.json"
WEEK_CACHE_FILE = Path(__file__).parent / "this_week_races.json"

WEEKDAY_JP = ["月", "火", "水", "木", "金", "土", "日"]
PLACE_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def grade_win_banner(grade: str, place: int | None) -> str:
    """重賞を勝ったときのお祝い見出し（それ以外は空文字）"""
    if place != 1 or not grade:
        return ""
    if grade == "G1":
        return "👑🏆🎉 **G1制覇！！** 🎉🏆👑"
    return f"🏆🎉 **重賞制覇！（{grade}）** 🎉🏆"


def load_horses() -> list[dict]:
    if not HORSES_FILE.exists():
        print(f"エラー: {HORSES_FILE} が見つかりません。先に import_horses.py を実行してください。")
        sys.exit(1)
    with open(HORSES_FILE, encoding="utf-8") as f:
        return json.load(f)


def load_week_cache() -> dict[str, list[dict]]:
    """schedule実行時に保存した今週の出走予定キャッシュを読み込む。
    存在しない場合は空辞書を返す（初回実行など）。"""
    if not WEEK_CACHE_FILE.exists():
        return {}
    with open(WEEK_CACHE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_week_cache(week_cache: dict[str, list[dict]]) -> None:
    with open(WEEK_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(week_cache, f, ensure_ascii=False, indent=2)


def this_week_range() -> tuple[date, date]:
    """今週の範囲（土〜金）を返す。

    3連休などで月曜に変則開催がある場合も週末とまとめて扱えるよう、
    週の区切りを土曜始まりにしている。金曜は出走予定の投稿日なので
    「翌土曜から始まる週」として扱う（金曜夜に実行すると翌日から1週間分）。
    """
    today = date.today()
    # 直近の金曜（今日が金曜なら今日）の翌日が週の始まり
    last_friday = today - timedelta(days=(today.weekday() - 4) % 7)
    saturday = last_friday + timedelta(days=1)
    return saturday, saturday + timedelta(days=6)


def this_weekend_range() -> tuple[date, date]:
    """今週末のレース結果の対象範囲（直近の土曜〜今日）。

    日曜夜に実行すれば土日、月曜の変則開催後に実行すれば土〜月が対象になる。
    """
    today = date.today()
    saturday = today - timedelta(days=(today.weekday() - 5) % 7)
    return saturday, today


def format_date(d: date) -> str:
    return f"{d.month}/{d.day}({WEEKDAY_JP[d.weekday()]})"


def _owners_label(owners: list[str]) -> str:
    return "・".join(owners) + " の指名馬"


def _dedup_horses(horses: list[dict]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """馬ID → [owner, ...] と 馬ID → 馬名 の辞書を返す"""
    id_to_owners: dict[str, list[str]] = {}
    id_to_name: dict[str, str] = {}
    for h in horses:
        hid = h["netkeiba_id"]
        id_to_owners.setdefault(hid, [])
        if h["owner"] not in id_to_owners[hid]:
            id_to_owners[hid].append(h["owner"])
        id_to_name[hid] = h["name"]
    return id_to_owners, id_to_name


def build_schedule_message(
    horses: list[dict], verbose: bool = False, week_cache: dict[str, list[dict]] | None = None
) -> str:
    """今週（土〜金）の出走予定メッセージを返す。

    同じレースに複数の指名馬が出走する場合は1つにまとめて表示する。
    week_cache を渡すと、今週の出走予定を horse_id ごとに書き込む。
    日曜の結果取得時に、netkeiba側の「次走情報」が既に次のレースへ
    切り替わってしまい今週末の結果を見失うケースへの備え（詳細は
    build_results_message を参照）。
    """
    this_start, this_end = this_week_range()
    id_to_owners, id_to_name = _dedup_horses(horses)
    unique_ids = list(id_to_owners.keys())

    # レースごとにまとめる（race_id → {"entry": 代表のRaceEntry, "horses": [(name, owners_str, entry), ...]}）
    races: dict[str, dict] = {}
    race_order: list[str] = []

    for i, horse_id in enumerate(unique_ids, 1):
        name = id_to_name[horse_id]
        owners_str = _owners_label(id_to_owners[horse_id])
        dup = f" (共同指名: {len(id_to_owners[horse_id])}人)" if len(id_to_owners[horse_id]) > 1 else ""

        if verbose:
            print(f"[{i:2d}/{len(unique_ids)}] {name}{dup} ...", end=" ", flush=True)

        entries = netkeiba.get_race_entries(horse_id)
        # 今週全て（地方競馬平日含む）。確定済みも含める
        this_week = [e for e in entries if this_start <= e.race_date <= this_end]

        if verbose:
            print(f"戦績{len(entries)}件 {'今週' + str(len(this_week)) + '件' if this_week else '対象なし'}")

        if week_cache is not None and this_week:
            week_cache[horse_id] = [
                {
                    "race_id": e.race_id,
                    "race_date": e.race_date.isoformat(),
                    "race_name": e.race_name,
                    "venue": e.venue,
                    "race_num": e.race_num,
                    "grade": e.grade,
                }
                for e in this_week
                if e.race_id
            ]

        for e in this_week:
            # race_idが取れないケース（稀）はレースをまとめず個別に表示する
            key = e.race_id or f"__no_id_{id(e)}"
            if key not in races:
                races[key] = {"entry": e, "horses": []}
                race_order.append(key)
            races[key]["horses"].append((name, owners_str, e))

    lines = [f"📅 **今週の出走予定**（{format_date(this_start)}〜{format_date(this_end)}）"]

    if not race_order:
        lines.append("今週の出走予定はありません。")
        return "\n\n".join(lines)

    race_order.sort(key=lambda k: (races[k]["entry"].race_date, races[k]["entry"].venue, races[k]["entry"].race_num or 0))

    for key in race_order:
        e = races[key]["entry"]
        grade_tag = f" [{e.grade}]" if e.grade else ""
        venue_race = f"{e.venue}{e.race_num}R " if e.venue and e.race_num else ""

        horse_lines = []
        for name, owners_str, he in races[key]["horses"]:
            if he.confirmed:
                medal = PLACE_MEDALS.get(he.place, "")
                place_str = f" → {he.place}着 {medal}" if he.place else " → 結果確定"
            else:
                place_str = ""
            banner = grade_win_banner(e.grade, he.place) if he.confirmed else ""
            if banner:
                place_str += f"　{banner}"
            horse_lines.append(f"　🐴 **{name}**（{owners_str}）{place_str}")

        lines.append(
            f"🏁 {format_date(e.race_date)} | {venue_race}{e.race_name}{grade_tag}\n"
            + "\n".join(horse_lines)
            + f"\n　🔗 <{e.race_url}>"
        )

    # レースごとに空行を挟んで読みやすくする
    return "\n\n".join(lines)


def has_cached_race_on(week_cache: dict[str, list[dict]], d: date) -> bool:
    """出走予定キャッシュに指定日のレースが1件でもあるか"""
    iso = d.isoformat()
    return any(c.get("race_date") == iso for entries in week_cache.values() for c in entries)


def build_results_message(horses: list[dict], verbose: bool = False) -> str:
    """今週末のレース結果メッセージを返す（日曜夜実行想定。月曜に実行すれば土〜月）"""
    sat, sun = this_weekend_range()
    id_to_owners, id_to_name = _dedup_horses(horses)
    unique_ids = list(id_to_owners.keys())
    week_cache = load_week_cache()

    period = format_date(sat) if sat == sun else f"{format_date(sat)}〜{format_date(sun)}"
    lines = [f"🏆 **今週末のレース結果**（{period}）"]
    any_result = False

    for i, horse_id in enumerate(unique_ids, 1):
        name = id_to_name[horse_id]
        owners_str = _owners_label(id_to_owners[horse_id])
        dup = f" (共同指名: {len(id_to_owners[horse_id])}人)" if len(id_to_owners[horse_id]) > 1 else ""

        if verbose:
            print(f"[{i:2d}/{len(unique_ids)}] {name}{dup} ...", end=" ", flush=True)

        entries = netkeiba.get_race_entries(horse_id)
        # 今週末の確定済み結果のみ表示
        weekend = [e for e in entries if sat <= e.race_date <= sun and e.confirmed]

        # netkeiba側の「次走情報」が既に来週以降の登録へ切り替わっていると、
        # 戦績テーブルの反映が間に合わない場合に今週末の結果が両ソースから
        # 抜け落ちてしまう。金曜の予定投稿時に保存したキャッシュのレースIDを
        # 直接結果ページで確認し、見つかった分を補完する。
        found_race_ids = {e.race_id for e in weekend if e.race_id}
        for cached in week_cache.get(horse_id, []):
            if cached.get("race_id") in found_race_ids:
                continue
            try:
                race_date = date.fromisoformat(cached["race_date"])
                if not (sat <= race_date <= sun):
                    continue
                place = netkeiba.fetch_confirmed_place(cached["race_id"], horse_id)
            except Exception as ex:
                # キャッシュ補完は失敗しても致命的ではないため、1件のエラーで
                # 全体を止めずスキップする（形式不正・通信エラー等）
                if verbose:
                    print(f"  ↳ キャッシュ補完に失敗（スキップ）: {ex}")
                continue
            if place is None:
                continue
            weekend.append(netkeiba.RaceEntry(
                race_id=cached["race_id"],
                race_name=cached["race_name"],
                race_date=race_date,
                venue=cached["venue"],
                race_num=cached["race_num"],
                grade=cached["grade"],
                place=place,
                race_url=netkeiba.RESULT_PAGE_URL.format(race_id=cached["race_id"]),
                confirmed=True,
            ))
            found_race_ids.add(cached["race_id"])
            if verbose:
                print(f"  ↳ キャッシュ経由で結果を補完: {cached['race_name']} {place}着")

        if verbose:
            print(f"戦績{len(entries)}件 {'今週末結果' + str(len(weekend)) + '件' if weekend else '対象なし'}")

        for e in weekend:
            any_result = True
            grade_tag = f" [{e.grade}]" if e.grade else ""
            medal = PLACE_MEDALS.get(e.place, "")
            place_str = f"{e.place}着 {medal}" if e.place else "着順未取得"
            venue_race = f"{e.venue}{e.race_num}R " if e.venue and e.race_num else ""
            banner = grade_win_banner(e.grade, e.place)
            lines.append(
                (f"{banner}\n" if banner else "")
                + f"🐴 **{name}**（{owners_str}）\n"
                f"　→ {format_date(e.race_date)} | {venue_race}{e.race_name}{grade_tag} {place_str}\n"
                f"　🔗 <{e.race_url}>"
            )

    if not any_result:
        lines.append("今週末の出走はありませんでした。")

    # レースごとに空行を挟んで読みやすくする
    return "\n\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["schedule", "results"], help="schedule: 出走予定 / results: レース結果")
    parser.add_argument("--dry-run", action="store_true", help="Discordに投稿せずターミナルに表示")
    parser.add_argument(
        "--skip-if-monday-race",
        action="store_true",
        help="results専用（日曜用）: 出走予定キャッシュに月曜のレースがあれば投稿しない（月曜にまとめて投稿する）",
    )
    parser.add_argument(
        "--only-if-monday-race",
        action="store_true",
        help="results専用（月曜用）: 出走予定キャッシュに月曜のレースがなければ投稿しない",
    )
    args = parser.parse_args()
    if (args.skip_if_monday_race or args.only_if_monday_race) and args.mode != "results":
        parser.error("--skip-if-monday-race / --only-if-monday-race は results モードでのみ使えます")

    horses = load_horses()
    print(f"{len(horses)} 頭の指名馬を読み込みました。netkeibaから情報取得中...")

    if args.mode == "schedule":
        week_cache: dict[str, list[dict]] = {}
        msg = build_schedule_message(horses, verbose=args.dry_run, week_cache=week_cache)
        save_week_cache(week_cache)
        label = "出走予定"
    else:
        if args.skip_if_monday_race or args.only_if_monday_race:
            sat, _ = this_weekend_range()
            monday = sat + timedelta(days=2)
            monday_race = has_cached_race_on(load_week_cache(), monday)
            # キャッシュがない（restore失敗など）場合は monday_race=False となり、
            # 日曜は通常通り投稿・月曜はスキップ、という通常週と同じ挙動に倒れる
            if args.skip_if_monday_race and monday_race:
                print(f"{format_date(monday)} に出走予定があるため、今回は投稿せず月曜にまとめて投稿します。")
                return
            if args.only_if_monday_race and not monday_race:
                print(f"{format_date(monday)} の出走予定はキャッシュにないため、投稿をスキップします。")
                return
        msg = build_results_message(horses, verbose=args.dry_run)
        label = "レース結果"

    if args.dry_run:
        print(f"\n--- {label} ---")
        print(msg)
    else:
        discord_notify.post(msg)
        print(f"{label}を投稿しました。")


if __name__ == "__main__":
    main()
