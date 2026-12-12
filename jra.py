"""
JRA公式サイト（www.jra.go.jp）から今週の出馬表・レース結果を取得する。

netkeiba が 2026年12月からボット対策を強化し、GitHub Actions からの取得に
403 を返すようになったため、取得元を JRA 公式に切り替えた。

方針:
  - JRAには「馬ごとの次走」を引けるページがないので、今週の出馬表を全レース
    見て、指名馬（血統登録番号＝netkeibaの馬IDと同じ10桁）を探す。
  - 結果は、金曜に保存した出走予定キャッシュのレースだけを見に行く。
    キャッシュがないときは対象日の全レース結果を見る。
  - JRAのページは CNAME（末尾2桁はチェック用）で開く。CNAME はサイト内の
    リンクから拾うので、こちらで計算する必要はない。
  - race_id は netkeiba と同じ12桁形式（YYYY + 場 + 回 + 日 + R）に揃える。

対象は中央競馬（JRA）のみ。地方・海外のレースは取得できない。
"""

import re
import time
from dataclasses import dataclass
from datetime import date

import requests
from bs4 import BeautifulSoup

BASE = "https://www.jra.go.jp"
SHUTUBA_TOP = ("/JRADB/accessD.html", "pw01dli00/F3")   # 出馬表トップ
RESULT_TOP = ("/JRADB/accessS.html", "pw01sli00/AF")    # レース結果トップ
# 投稿に載せるリンク。JRAの CNAME 末尾のチェック値は時間がたつと変わり、
# 古いリンクは「パラメータエラー」になるため、race_id で開ける netkeiba の
# ページに張る（人がブラウザで開く分には問題ない。取得には使わない）。
CARD_URL = "https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
RESULT_URL = "https://race.netkeiba.com/race/result.html?race_id={race_id}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}

VENUE_CODE: dict[str, str] = {
    "01": "札幌", "02": "函館", "03": "福島", "04": "新潟",
    "05": "東京", "06": "中山", "07": "中京", "08": "京都",
    "09": "阪神", "10": "小倉",
}

# 開催日のレース一覧: pw01drl00 / pw01srl00 + 場(2) + 年(4) + 回(2) + 日(2) + 日付(8)
DAY_LIST_RE = re.compile(r"pw01[ds]rl\d{2}(\d{2})\d{4}\d{2}\d{2}(\d{8})/[0-9A-F]{2}")
# 個別レース: pw01dde / pw01sde + 種別(2) + 場(2) + 年(4) + 回(2) + 日(2) + R(2) + 日付(8)
RACE_RE = re.compile(r"pw01[ds]de\d{2}(\d{2})(\d{4})(\d{2})(\d{2})(\d{2})(\d{8})/[0-9A-F]{2}")
HORSE_ID_RE = re.compile(r"pw01dud00(\d{10})/")


@dataclass
class RaceEntry:
    race_id: str
    race_name: str
    race_date: date
    venue: str
    race_num: int | None
    grade: str         # "G1", "G2", "G3", "" など
    place: int | None  # 着順（結果あり時）
    race_url: str
    confirmed: bool    # 結果確定済みかどうか


@dataclass
class _RaceRef:
    cname: str
    race_id: str
    venue: str
    race_num: int
    race_date: date


_session = requests.Session()
_session.headers.update(HEADERS)


def _fetch(path: str, cname: str) -> str:
    time.sleep(1)  # JRAへの負荷を抑える
    # サイト内の doAction() と同じく POST で開く（トップページは GET だとパラメータエラーになる）
    resp = _session.post(BASE + path, data={"cname": cname}, timeout=20)
    resp.raise_for_status()
    resp.encoding = "cp932"
    return resp.text


def _parse_ymd(s: str) -> date:
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def _day_lists(top: tuple[str, str], start: date, end: date) -> list[str]:
    """トップページから、期間内の開催日ごとのレース一覧の CNAME を返す"""
    html = _fetch(*top)
    found: dict[tuple[str, str], str] = {}
    for m in DAY_LIST_RE.finditer(html):
        venue, ymd = m.group(1), m.group(2)
        if start <= _parse_ymd(ymd) <= end:
            # 同じ開催日が別種別のリンクで重複して載ることがあるので1つにまとめる
            found.setdefault((venue, ymd), m.group(0))
    return sorted(found.values())


def _race_refs(path: str, day_cname: str, kind: str) -> list[_RaceRef]:
    """開催日のレース一覧から、各レースの CNAME を返す（kind: 'dde' 出馬表 / 'sde' 結果）"""
    html = _fetch(path, day_cname)
    refs: dict[str, _RaceRef] = {}
    for m in RACE_RE.finditer(html):
        if f"pw01{kind}" not in m.group(0):
            continue
        venue, year, kai, day, rnum, ymd = m.groups()
        race_id = f"{year}{venue}{kai}{day}{rnum}"
        refs.setdefault(race_id, _RaceRef(
            cname=m.group(0), race_id=race_id, venue=VENUE_CODE.get(venue, ""),
            race_num=int(rnum), race_date=_parse_ymd(ymd),
        ))
    return sorted(refs.values(), key=lambda r: r.race_id)


def _grade(soup: BeautifulSoup) -> str:
    img = soup.select_one(".race_title .race_name img[src*='icon_grade_']")
    if not img:
        return ""
    m = re.search(r"icon_grade_j?g([123])", img.get("src", ""))
    return f"G{m.group(1)}" if m else ""


def _race_name(soup: BeautifulSoup) -> str:
    el = soup.select_one(".race_title .race_name")
    if not el:
        return ""
    for icon in el.select(".grade_icon"):
        icon.decompose()
    return el.get_text(strip=True)


def _horse_id(row) -> str:
    a = row.select_one("td.horse a[href*='pw01dud']")
    m = HORSE_ID_RE.search(a.get("href", "")) if a else None
    return m.group(1) if m else ""


# ── 公開API ──────────────────────────────────────────────────────────────────

def get_week_entries(horse_ids: set[str], start: date, end: date,
                     verbose: bool = False) -> dict[str, list[RaceEntry]]:
    """期間内の出馬表から指名馬を探し、馬ID → [RaceEntry] を返す（未確定扱い）。

    JRAの出馬表は今週分（通常は金曜に土日の2日分）しか載っていない。
    """
    result: dict[str, list[RaceEntry]] = {}
    for day_cname in _day_lists(SHUTUBA_TOP, start, end):
        refs = _race_refs(SHUTUBA_TOP[0], day_cname, "dde")
        if verbose:
            print(f"  出馬表 {day_cname[:-3]}: {len(refs)}レース")
        for ref in refs:
            soup = BeautifulSoup(_fetch(SHUTUBA_TOP[0], ref.cname), "html.parser")
            name, grade = None, None
            for row in soup.select("table tbody tr"):
                hid = _horse_id(row)
                if hid not in horse_ids:
                    continue
                if name is None:
                    grade = _grade(soup)  # _race_name がアイコンを消すので先に取る
                    name = _race_name(soup)
                result.setdefault(hid, []).append(RaceEntry(
                    race_id=ref.race_id, race_name=name, race_date=ref.race_date,
                    venue=ref.venue, race_num=ref.race_num, grade=grade, place=None,
                    race_url=CARD_URL.format(race_id=ref.race_id), confirmed=False,
                ))
    return result


def get_results(horse_ids: set[str], start: date, end: date,
                only_race_ids: set[str] | None = None,
                verbose: bool = False) -> dict[str, list[RaceEntry]]:
    """期間内のレース結果から指名馬の着順を探し、馬ID → [RaceEntry] を返す。

    only_race_ids を渡すとそのレースだけ見に行く（金曜のキャッシュ）。
    None なら期間内の全レースを見る。
    着順が数字でない（取消・除外・中止など）ときは place=None。
    """
    result: dict[str, list[RaceEntry]] = {}
    for day_cname in _day_lists(RESULT_TOP, start, end):
        refs = _race_refs(RESULT_TOP[0], day_cname, "sde")
        if only_race_ids is not None:
            refs = [r for r in refs if r.race_id in only_race_ids]
        if verbose:
            print(f"  結果 {day_cname[:-3]}: {len(refs)}レースを確認")
        for ref in refs:
            soup = BeautifulSoup(_fetch(RESULT_TOP[0], ref.cname), "html.parser")
            name, grade = None, None
            for row in soup.select("table tbody tr"):
                hid = _horse_id(row)
                if hid not in horse_ids:
                    continue
                if name is None:
                    grade = _grade(soup)  # _race_name がアイコンを消すので先に取る
                    name = _race_name(soup)
                place_el = row.select_one("td.place")
                place_txt = place_el.get_text(strip=True) if place_el else ""
                result.setdefault(hid, []).append(RaceEntry(
                    race_id=ref.race_id, race_name=name, race_date=ref.race_date,
                    venue=ref.venue, race_num=ref.race_num, grade=grade,
                    place=int(place_txt) if place_txt.isdigit() else None,
                    race_url=RESULT_URL.format(race_id=ref.race_id), confirmed=True,
                ))
    return result
