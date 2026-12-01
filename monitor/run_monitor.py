"""빈자리 감시 1회 실행. 작업 스케줄러가 10분마다 이 파일을 실행한다.

1) 웹페이지에서 저장한 알림 설정(alert-settings.json)을 GitHub에서 받아온다
2) 목동(로그인) + 영등포 공단 + 추가 코트들의 빈자리를 동시에 조회
3) 웹페이지 '빈자리 현황'용 vacancies.json을 갱신·업로드
4) 알림 설정에 맞는 새 빈자리만 카카오톡으로 알림
옵션: --dry-run  카톡·업로드 없이 화면에만 출력 / --any-time  시간 조건 무시(테스트용)

실행 위치(MONITOR_SCOPE)에 따라 맡는 코트가 다르다.
- cloud: GitHub Actions(해외 서버). 해외 접속이 되는 목동·공단·JD. 노트북이 꺼져 있어도 동작.
- pc   : 노트북 작업 스케줄러. 해외 접속을 막는 영등포 공단·부천·관악·강서.
         GitHub 예약 실행은 몇 시간씩 밀리므로, 클라우드 결과가 CLOUD_STALE_MIN분보다 오래되면
         노트북이 클라우드 담당 코트도 같이 조회한다.
두 쪽은 서로가 마지막에 올린 빈자리 목록을 '이미 아는 빈자리'로 보므로 같은 빈자리를 두 번 알리지 않는다.
"""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import extra_sources
import features
import kakao
import push
import mokdong
import publish
import secret_store
import yeongdeungpo

HERE = Path(__file__).parent
SCOPE = os.environ.get("MONITOR_SCOPE", "pc")
# 클라우드 상태 파일은 실행마다 새 서버라서 저장소에 커밋해 이어 쓴다 (빈자리 키만 들어 있음)
STATE = HERE / ("state-cloud.json" if SCOPE == "cloud" else "state.json")
SETTINGS = publish.SITE / "alert-settings.json"
WEEKDAY = "월화수목금토일"
# 로그는 300KB씩 최대 2개까지만 남긴다
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[RotatingFileHandler(HERE / "monitor.log", maxBytes=300_000, backupCount=1, encoding="utf-8")])

COURT_INFO = {
    "mokdong": ("목동", mokdong.RENT_URL),
    "anyangcheon": ("안양천", yeongdeungpo.booking_url("anyangcheon")),
    "daerim": ("대림운동장", yeongdeungpo.booking_url("daerim")),
    **extra_sources.court_info(),
}
# 해외(GitHub) 서버 접속을 막는 사이트: 영등포 공단, 부천, 관악(차단 페이지 응답), 강서(국내에서 먼저 복구될 가능성)
PC_ONLY = {"anyangcheon", "daerim", *extra_sources.BUCHEON_COURTS,
           "gwanak-gumin", "ujangsan-tennis", "gangseo-banghwa-tennis", "hwanggeumnae-tennis"}
SCOPE_COURTS = {
    "cloud": set(COURT_INFO) - PC_ONLY,
    "pc": PC_ONLY,
}
SCOPE_COURTS["all"] = set(COURT_INFO)
OTHER_SCOPE = {"cloud": "pc", "pc": "cloud"}
CLOUD_STALE_MIN = 70  # 클라우드는 변화가 없어도 60분마다 확인 시각을 올리므로 그보다 조금 길게
OTHER_MAX_AGE = timedelta(hours=24)  # 이보다 오래된 상대 목록은 믿지 않는다
# 알림 기본값이 꺼져 있는 코트 (사설이라 빈자리가 늘 많음)
DEFAULT_OFF = {extra_sources.JD_ID}
DEFAULT_SETTINGS = {
    "enabled": True,
    "weekday": {"on": True, "from": "18:00", "to": "23:00"},
    "weekend": {"on": True, "from": "06:00", "to": "23:00"},
    "courts": {},
    "favorites": ["mokdong"],          # 웹페이지 ★ (기기 간 동기화)
    "favorites_only": False,           # 즐겨찾기 코트만 알림
    "min_hours": 1,                    # 2면 같은 면 2시간 이상 연속일 때만 알림
    "rain": {"skip": True, "threshold": 60},       # 실외 코트 강수확률 이상이면 알림 제외
    "digest": True,                    # 여러 코트의 새 빈자리를 한 통으로 묶기
    "quiet": {"on": False, "from": "09:00", "to": "18:00", "weekdays_only": True},  # 이 시간엔 보내지 않고 나중에 보냄
    "open_reminder": {"on": True, "minutes": 10},  # 즐겨찾기 코트 예약 오픈 N분 전 알림
    "daily_summary": {"on": True, "time": "08:00"},
    "public_status": True,             # 서울시 공공서비스예약 '접수중' 전환 알림 (인증키 필요)
    # 출발지에서 대중교통 N분 이내 코트만 빈자리 알림 (origin: any=영등포구청·공덕 중 가까운 쪽, ydp, gd)
    "reach": {"on": True, "max_minutes": 30, "origin": "any"},
}


def court_minutes(court, origin):
    ydp = court["transit"]["min"]
    gd = (court.get("transit_gongdeok") or {}).get("min")
    if origin == "ydp":
        return ydp
    if origin == "gd":
        return gd
    return min(m for m in (ydp, gd) if m is not None)


def within_reach(settings, court):
    r = settings["reach"]
    if not r["on"]:
        return True
    m = court_minutes(court, r["origin"])
    return m is not None and m <= r["max_minutes"]
PAGE_URL = "https://eunjeongim.github.io/TennisCourt/"


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def load_settings():
    s = load_json(SETTINGS, {})
    merged = {**DEFAULT_SETTINGS, **s}
    for k, v in DEFAULT_SETTINGS.items():
        if isinstance(v, dict) and k != "courts":
            merged[k] = {**v, **s.get(k, {})}
    return merged


def in_quiet(settings, now):
    q = settings["quiet"]
    if not q["on"] or (q.get("weekdays_only") and now.weekday() >= 5):
        return False
    t = now.strftime("%H:%M")
    return q["from"] <= t < q["to"] if q["from"] < q["to"] else (t >= q["from"] or t < q["to"])


def court_alert_on(settings, cid):
    if settings.get("favorites_only"):
        return cid in settings.get("favorites", [])
    return settings["courts"].get(cid, cid not in DEFAULT_OFF)


def wanted(settings, cid, day, start):
    now = datetime.now()
    if day == now.date() and start <= now.strftime("%H:%M"):
        return False  # 오늘 이미 시작한 시간대
    if "--any-time" in sys.argv:
        return True
    if not settings["enabled"] or not court_alert_on(settings, cid):
        return False
    rule = settings["weekend" if day.weekday() >= 5 else "weekday"]
    return rule["on"] and rule["from"] <= start < rule["to"]


def load_other():
    """상대 실행 위치(cloud↔pc)가 마지막에 올린 빈자리 결과. 없거나 너무 오래됐으면 {}."""
    try:
        data = json.loads(publish.out_path(OTHER_SCOPE[SCOPE]).read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(data["checked_at"])
    except (KeyError, ValueError, FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if datetime.now() - checked <= OTHER_MAX_AGE else {}


def active_courts(other):
    """이번 실행에서 조회할 코트. 노트북은 클라우드 결과가 오래됐으면 클라우드 담당분도 맡는다."""
    on = set(SCOPE_COURTS[SCOPE])
    if SCOPE == "pc":
        checked = other.get("checked_at")
        if not checked or datetime.now() - datetime.fromisoformat(checked) > timedelta(minutes=CLOUD_STALE_MIN):
            on |= SCOPE_COURTS["cloud"]
    return on


def known_elsewhere(settings, other, cid):
    """상대가 이미 본 빈자리 키. 상대가 조용한 시간에 본 목록은 알림을 안 보냈을 수 있으니 쓰지 않는다."""
    if not other or in_quiet(settings, datetime.fromisoformat(other["checked_at"])):
        return set()
    return {f"{cid}|{x['date']}|{x['start']}|{x.get('court', '')}" for x in other.get("courts", {}).get(cid, [])}


def collect(cfg, active):
    """{court_id: [(date, start, end, label), ...]}, {court_id: error}  — 사이트별로 동시에 조회"""
    on = [cid for cid in COURT_INFO if cid in active and cfg["courts"].get(cid, True)]

    def run_mokdong():
        return {"mokdong": [(d, s, e, c) for d, s, e, c, _ in mokdong.fetch_slots()]}, {}

    def run_yeongdeungpo():
        found, errors = {}, {}
        for cid in ("anyangcheon", "daerim"):
            if cid in on:
                try:
                    found[cid] = [(d, s, e, "") for d, s, e in
                                  yeongdeungpo.fetch_slots(cid, next_month_open_day=cfg["next_month_open_day"])]
                except Exception as ex:
                    errors[cid] = str(ex)[:120]
        return found, errors

    jobs = [run_yeongdeungpo, lambda: extra_sources.fetch_all(on)]
    if "mokdong" in on:
        jobs.append(run_mokdong)
    found, errors = {}, {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {pool.submit(job): job for job in jobs}
        for fut in futures:
            try:
                res, err = fut.result()
            except Exception as ex:
                res, err = {}, {"mokdong": str(ex)[:120]} if futures[fut] is run_mokdong else {"?": str(ex)[:120]}
                logging.error(traceback.format_exc())
            found.update(res)
            errors.update(err)
    for cid, err in errors.items():
        logging.warning("%s 조회 실패: %s", cid, err)
        print(f"조회 실패 {cid}: {err[:100]}")  # 실행 기록(공개)에 남는 건 코트 id와 오류 종류뿐
    return found, errors


MOKDONG_INDOOR = {4, 5, 6}


_COURTS = {}


def place_kind(cid, labels):
    """빈자리 라벨들이 실내인지 야외인지: '실내' / '야외' / '야외·실내' (courts.js 정보 기준)"""
    if not _COURTS:
        _COURTS.update(features.load_courts())
    court = _COURTS.get(cid)
    if not court:
        return ""
    kinds = {"실내" if features.is_indoor(court, label) else "야외" for label in (labels or [""])}
    return "·".join(k for k in ("야외", "실내") if k in kinds)


def name_with_kind(cid, slots):
    """'응봉(야외)', '목동(야외·실내)'. 이름에 이미 실내/야외가 들어 있으면 그대로 ('부천실내')."""
    name, kind = COURT_INFO[cid][0], place_kind(cid, [x[3] for x in slots])
    return name if not kind or kind in name else f"{name}({kind})"


def court_numbers(labels):
    """['코트-07', '코트-05', '코트-17(월,화,목,금 레슨)'] → '야외 7·17번, 실내 5번'"""
    nums = sorted({int(m.group(1)) for m in (re.search(r"(\d+)", x) for x in labels) if m})
    outdoor = [str(n) for n in nums if n not in MOKDONG_INDOOR]
    indoor = [str(n) for n in nums if n in MOKDONG_INDOOR]
    parts = ([f"야외 {'·'.join(outdoor)}번"] if outdoor else []) + ([f"실내 {'·'.join(indoor)}번"] if indoor else [])
    return ", ".join(parts)


def build_message(cid, slots):
    """같은 날짜·시간의 여러 면은 하나로 묶고, 끝에 예약 사이트 주소를 붙인다. 텍스트 200자 제한에 맞춰 줄인다."""
    name, url = COURT_INFO[cid]
    grouped = defaultdict(list)
    for d, s, e, label in slots:
        grouped[(d, s, e)].append(label)

    def describe(labels):
        if cid == "mokdong":
            return " " + court_numbers(labels)
        return f" {len(labels)}면" if len(labels) > 1 else ""

    lines = [f"{d.month}/{d.day}({WEEKDAY[d.weekday()]}) {s}~{e}{describe(labels)}"
             for (d, s, e), labels in sorted(grouped.items())]
    head = f"🎾 {name_with_kind(cid, slots)} 빈자리 {len(grouped)}건"
    tail = f"👉 예약: {url}"
    budget = kakao.TEXT_LIMIT - len(head) - len(tail) - 2 - 8  # 줄바꿈 + "외 N건" 자리
    body = []
    for line in lines:
        if sum(len(x) + 1 for x in body) + len(line) + 1 > budget:
            break
        body.append(line)
    if len(body) < len(lines):
        body.append(f"외 {len(lines) - len(body)}건")
    return "\n".join([head, *body, tail]), url


def build_digest(new_by_court):
    """여러 코트의 새 빈자리를 한 통으로: 코트별 한 줄 + 웹페이지 링크"""
    lines = []
    for cid, slots in sorted(new_by_court.items(), key=lambda kv: kv[1][0][0]):
        d, s, e, _ = min(slots)
        lines.append(f"{name_with_kind(cid, slots)} {len(slots)}건 · {d.month}/{d.day}({WEEKDAY[d.weekday()]}) {s}~")
    head = f"🎾 새 빈자리 {len(new_by_court)}곳"
    tail = f"👉 {PAGE_URL}"
    budget = kakao.TEXT_LIMIT - len(head) - len(tail) - 12
    body = []
    for line in lines:
        if sum(len(x) + 1 for x in body) + len(line) + 1 > budget:
            body.append(f"외 {len(lines) - len(body)}곳")
            break
        body.append(line)
    return "\n".join([head, *body, tail]), PAGE_URL


def main(dry_run=False):
    cfg = load_json(HERE / "config.json", {})
    now = datetime.now()
    state = load_json(STATE, {"seen": {}, "last_error": ""})
    today = date.today().isoformat()
    logging.info("실행 시작 (%s)", SCOPE)

    if not dry_run and SCOPE != "cloud":  # 클라우드는 워크플로가 체크아웃·커밋을 맡는다
        publish.sync()  # 웹페이지에서 바꾼 알림 설정 받아오기
    settings = load_settings()
    courts = features.load_courts()

    other = load_other()
    active = active_courts(other)
    if active != SCOPE_COURTS[SCOPE]:
        logging.info("클라우드 결과가 오래돼서 클라우드 담당 코트도 조회")
    found, errors = collect(cfg, active)

    rain = {}
    if settings["rain"]["skip"]:
        try:
            rain = features.fetch_rain({cid: courts[cid] for cid in found if cid in courts})
        except Exception as ex:
            logging.warning("날씨 조회 실패: %s", ex)

    quiet = in_quiet(settings, now) and "--any-time" not in sys.argv
    min_minutes = 120 if settings.get("min_hours") == 2 else 0
    new_by_court, outbox = {}, []
    for cid, slots in found.items():
        slots = [x for x in slots if wanted(settings, cid, x[0], x[1])]
        if cid in courts and not within_reach(settings, courts[cid]):
            slots = []  # 출발지에서 먼 코트는 빈자리 알림 제외
        if min_minutes:
            slots = features.merge_runs(slots, min_minutes)
        if rain and cid in courts:  # 비 올 확률이 높은 실외 자리는 알림에서 뺀다
            th = settings["rain"]["threshold"]
            slots = [x for x in slots if features.is_indoor(courts[cid], x[3])
                     or (features.slot_rain(rain, cid, x[0], x[1], x[2]) or 0) < th]
        keys = {f"{cid}|{d}|{s}|{label}" for d, s, e, label in slots}
        seen = set(state["seen"].get(cid, []))
        known = seen | known_elsewhere(settings, other, cid)
        new = [x for x in slots if f"{cid}|{x[0]}|{x[1]}|{x[3]}" not in known]
        # 지금 보이는 빈자리만 기억 → 누가 예약했다가 다시 풀리면 또 알린다.
        # 조용한 시간에는 새 빈자리를 기억하지 않아서, 조용한 시간이 끝난 뒤에도 남아 있으면 그때 알린다.
        remember = (keys & seen) if quiet else keys
        state["seen"][cid] = sorted(k for k in remember if k.split("|")[1] >= today)
        if new and not quiet:
            logging.info("%s: 조건 맞는 빈자리 %d, 새로 생긴 것 %d", cid, len(slots), len(new))
            new_by_court[cid] = new
    if new_by_court:
        if settings["digest"] and len(new_by_court) > 1:
            outbox.append(build_digest(new_by_court))
        else:
            outbox += [build_message(cid, new) for cid, new in new_by_court.items()]
    alerts_sent = sum(len(v) for v in new_by_court.values())
    logging.info("조회 %d곳, 실패 %d곳, 새 빈자리 %d건%s", len(found), len(errors), alerts_sent, " (조용한 시간)" if quiet else "")

    # 목동 로그인 문제처럼 직접 손봐야 하는 오류만 카톡으로 알린다 (다른 사이트 일시 장애는 기록만)
    error_text = errors.get("mokdong", "")
    if error_text and error_text != state.get("last_error"):
        outbox.append((f"⚠️ 목동 조회 오류\n{error_text}"[:kakao.TEXT_LIMIT], mokdong.RENT_URL))
    state["last_error"] = error_text

    extra = {}
    # 오픈 미리 알림·공공예약 상태·하루 요약은 클라우드가 맡고, 클라우드가 밀리면 노트북이 대신 맡는다.
    # 보낸 표시(sent)를 결과 파일에 같이 올려서 상대가 같은 알림을 다시 보내지 않게 한다.
    lead = SCOPE == "cloud" or active != SCOPE_COURTS[SCOPE]
    other_sent = dict(other.get("sent", {}))
    if SCOPE == "pc":  # 클라우드 상태 파일은 저장소에 있으니 그쪽 기록도 본다
        cs = load_json(HERE / "state-cloud.json", {})
        other_sent["reminded"] = sorted(set(other_sent.get("reminded", [])) | set(cs.get("reminded", [])))
        other_sent["summary_sent"] = max(other_sent.get("summary_sent", ""), cs.get("summary_sent", ""))
    if lead:
        # 예약 오픈 미리 알림 (즐겨찾기 코트)
        if settings["open_reminder"]["on"] and not quiet:
            reminded = set(state.get("reminded", [])) | set(other_sent.get("reminded", []))
            for key, text, url in features.open_reminders(
                    now, settings.get("favorites", []), settings["open_reminder"]["minutes"], reminded,
                    {cid: n for cid, (n, _) in COURT_INFO.items()} | {cid: c["name"] for cid, c in courts.items() if cid not in COURT_INFO},
                    {cid: u for cid, (_, u) in COURT_INFO.items()} | {cid: c["links"].get("reserve", "") for cid, c in courts.items() if cid not in COURT_INFO}):
                outbox.append((text[:kakao.TEXT_LIMIT], url or PAGE_URL))
                reminded.add(key)
            state["reminded"] = sorted(k for k in reminded if k.split("|")[1] >= today)

        # 서울시 공공서비스예약 상태 (인증키가 있을 때만)
        api_key = secret_store.get("SEOUL_API_KEY")
        if settings["public_status"] and api_key:
            try:
                public = features.fetch_public_status(api_key, courts)
                extra["public"] = public
                prev = state.get("public", {})
                # 상대가 이미 '접수중'으로 본 서비스는 상대가 알렸거나 처음부터 접수중이었던 것
                other_public = {sv["id"]: sv["status"] for svcs in other.get("public", {}).values() for sv in svcs}
                watch = set(settings.get("favorites", [])) | {cid for cid in courts if court_alert_on(settings, cid)}
                for cid, svcs in public.items():
                    for sv in svcs:
                        was = prev.get(sv["id"])
                        if sv["status"] == "접수중" and was and was != "접수중" and other_public.get(sv["id"]) != "접수중"                                 and cid in watch and not quiet:
                            outbox.append((f"🟢 {courts[cid]['name']} 공공예약 접수중으로 바뀜\n{sv['name']}"[:kakao.TEXT_LIMIT - 30]
                                           + f"\n👉 {sv['url']}", sv["url"]))
                state["public"] = {sv["id"]: sv["status"] for svcs in public.values() for sv in svcs}
            except Exception as ex:
                logging.warning("서울시 공공예약 조회 실패: %s", ex)

    # 하루 통계 (요약 알림용): 이 실행 범위의 알림 수·실패 코트
    stats = state.setdefault("stats", {})
    st = stats.setdefault(today, {"alerts": 0, "errors": []})
    st["alerts"] += alerts_sent
    st["errors"] = sorted(set(st["errors"]) | {COURT_INFO.get(c, (c,))[0] for c in errors})
    state["stats"] = {d: v for d, v in stats.items() if d >= (date.today() - timedelta(days=3)).isoformat()}
    extra["stats"] = state["stats"]

    if lead and settings["daily_summary"]["on"] and today not in (state.get("summary_sent"), other_sent.get("summary_sent")) \
            and now.strftime("%H:%M") >= settings["daily_summary"]["time"]:
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        if SCOPE == "cloud":
            cloud_stats, pc_stats, pc_checked = state["stats"], other.get("stats", {}), other.get("checked_at")
        else:
            cloud_stats, pc_stats, pc_checked = other.get("stats", {}), state["stats"], now.isoformat(timespec="minutes")
        outbox.append((features.summary_text(yesterday, cloud_stats, pc_stats, pc_checked), PAGE_URL))
        state["summary_sent"] = today
    extra["sent"] = {"reminded": state.get("reminded", []), "summary_sent": state.get("summary_sent", "")}

    days_left = None
    try:
        days_left = kakao.refresh_token_days_left()
    except Exception:
        pass
    if days_left is not None and days_left < 7 and state.get("token_warned") != today:
        outbox.append((f"⏰ 카카오 알림 권한이 {max(0, int(days_left))}일 뒤 만료돼요. kakao_auth.py를 다시 실행해 주세요.",
                       "https://developers.kakao.com"))
        state["token_warned"] = today

    # 웹페이지 '빈자리 현황'용 데이터 업로드 (알림 설정과 무관하게 전체 빈자리)
    if not dry_run:
        meta = {cid: {"name": name, "url": url, **({"error": True} if cid in errors else {})}
                for cid, (name, url) in COURT_INFO.items()
                if cid in active and cfg["courts"].get(cid, True)}
        try:
            publish.publish(found, list(errors), meta, scope=SCOPE, use_git=SCOPE != "cloud", extra=extra)
        except Exception:
            logging.error(traceback.format_exc())

    for text, url in outbox:
        print(text, "\n ->", url, "\n")
        if not dry_run:
            # 카카오 '나에게 보내기'는 팝업이 안 떠서 ntfy로도 보낸다. 한쪽이 실패해도 다른 쪽은 보낸다.
            for sender in (push.send, kakao.send):
                try:
                    sender(text, url)
                except Exception:
                    logging.error(traceback.format_exc())
    if not dry_run:
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[{now:%m-%d %H:%M}] 완료: 조회 {len(found)}곳, 실패 {len(errors)}곳, 알림 {len(outbox)}건"
          + (" (조용한 시간)" if quiet else "") + (" (dry-run, 미발송)" if dry_run else ""))


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
