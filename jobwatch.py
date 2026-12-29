#!/usr/bin/env python3
"""
채용공고 알리미 (jobwatch)

잡알리오(공공기관 채용정보 API) · 나라일터(공공취업정보 API) · 기관 홈페이지 게시판을
확인해서, 처음 보는 공고만 이메일(또는 디스코드)로 보내고
접수 중인 공고를 모은 웹페이지(site/index.html)를 만듭니다.

  python jobwatch.py                평소 실행 (GitHub Actions가 이 명령을 돌립니다)
  python jobwatch.py --dry-run      보내지도 저장하지도 않고 화면에만 출력
  python jobwatch.py --probe        API 원본 응답과 필드 이름 확인 (처음 설정할 때)
  python jobwatch.py --test-notify  알림 설정만 시험 (가짜 공고 1건 발송)

환경변수
  DATA_GO_KR_KEY       공공데이터포털 일반 인증키 (Decoding)
  SMTP_USER            보내는 메일 주소 (예: 내계정@gmail.com)
  SMTP_PASSWORD        메일 앱 비밀번호
  MAIL_TO              받는 주소 (쉼표로 여러 개 가능, 없으면 SMTP_USER로 보냄)
  DISCORD_WEBHOOK_URL  config.toml에서 method = "discord"일 때만 필요
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import smtplib
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, unquote, urljoin

import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.toml"
STATE_PATH = BASE_DIR / "seen.json"
TEMPLATE_PATH = BASE_DIR / "site_template.html"
SITE_DIR = BASE_DIR / "site"

ALIO_URL = "https://apis.data.go.kr/1051000/recruitment/list"
GOJOBS_URL = "https://apis.data.go.kr/1760000/PblJobService/getList"
ALIO_VIEW = "https://job.alio.go.kr/recruitview.do?idx={}"
GOJOBS_VIEW = "https://www.gojobs.go.kr/apmView.do?empmnsn={}"

HEADERS = {"User-Agent": "Mozilla/5.0 (personal job-posting watcher)"}
SOURCE_LABEL = {"alio": "잡알리오", "gojobs": "나라일터", "web": "홈페이지"}

# 필드 이름 후보. 대소문자와 밑줄은 무시하고 비교합니다 (Instt_nm = insttNm).
# 나라일터 API는 공개 문서에서 필드 이름을 확인하기 어려워 후보를 여럿 둡니다.
# --probe 결과에 나온 실제 이름이 여기 없으면 목록 맨 앞에 추가하세요.
ALIO_FIELDS = {
    "id": ["recrutPblntSn"],
    "title": ["recrutPbancTtl"],
    "inst": ["instNm"],
    "deadline": ["pbancEndYmd"],
}
GOJOBS_FIELDS = {
    "id": ["idx", "empmnsn", "sn", "seq"],
    "title": ["title", "sj", "pblancSj", "pblancNm", "empmnTtl", "subject", "ttl"],
    "inst": ["insttName", "insttNm", "instNm", "orgNm", "deptNm", "agencyNm"],
    "deadline": ["endDe", "rceptEndDe", "pblancEndDe", "closeDe", "endDate", "rcptEndDe"],
    "url": ["url", "link", "detailUrl", "linkUrl"],
}

OK_CODES = {"", "0", "00", "000", "200", "INFO-000", "NORMAL_CODE"}
GATEWAY_ERROR = re.compile(r"\b(SERVICE_KEY_IS_NULL|PERMISSION_DENIED|[A-Z]+(?:_[A-Z]+)*_ERROR)\b")
GATEWAY_HINTS = {
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR":
        "인증키가 틀렸거나 이 API의 활용신청이 아직 반영되지 않았습니다 (신청 직후엔 시간이 걸리기도 합니다).",
    "SERVICE_ACCESS_DENIED_ERROR": "이 API에 활용신청을 했는지 확인하세요. 활용신청은 API마다 따로 합니다.",
    "PERMISSION_DENIED": "이 API에 활용신청을 했는지 확인하세요. 활용신청은 API마다 따로 합니다.",
    "SERVICE_KEY_IS_NULL": "DATA_GO_KR_KEY가 비어 있습니다.",
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": "하루 호출 한도를 넘었습니다. lookback_days를 줄여 보세요.",
    "DEADLINE_HAS_EXPIRED_ERROR": "인증키 사용 기한이 끝났습니다. 공공데이터포털에서 연장하세요.",
}

_secrets: list[str] = []


# ── 공통 도구 ────────────────────────────────────────────────

@dataclass
class Posting:
    uid: str            # 출처 안에서의 고유값
    source: str         # alio / gojobs / web
    institution: str    # 알림에 표시할 기관 이름
    title: str
    url: str
    deadline: str = ""  # YYYY-MM-DD
    raw_inst: str = ""  # API가 알려준 실제 기관명
    via: str = ""       # 모아 보는 게시판에서 왔을 때 그 게시판 이름 (예: 국가정책연구포털)
    src: str = ""       # config에 적힌 출처 이름 (국내/해외 구분과 지원 조건 묶음에 씀)
    region: str = "domestic"  # domestic / overseas

    @property
    def title_key(self) -> str:
        """같은 공고가 잡알리오·나라일터·게시판 여러 곳에 올라와도 한 번만 알리기 위한 값.
        [기관명] 같은 말머리와 기관 이름은 빼고 비교합니다."""
        t = re.sub(r"\[[^\]]*\]", "", self.title)
        for word in {self.institution, self.raw_inst}:
            if word:
                t = t.replace(word, "")
        t = re.sub(r"\W", "", t)
        return "t:" + hashlib.sha1(f"{self.institution}|{t}".encode()).hexdigest()[:16]


def scrub(msg: str) -> str:
    """오류 메시지에 인증키나 비밀번호가 찍히지 않게 가립니다."""
    for s in _secrets:
        if s:
            msg = msg.replace(s, "***").replace(quote(s, safe=""), "***")
    return msg


def today_kst() -> date:
    return datetime.now(KST).date()


def norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def pick(item: dict, names: list[str]) -> str:
    normed = {norm(str(k)): v for k, v in item.items()}
    for n in names:
        v = normed.get(norm(n))
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def iso_date(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) >= 8 else ""


def short_hash(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def check_gateway(text: str, label: str) -> None:
    m = GATEWAY_ERROR.search(text[:3000])
    if m:
        code = m.group(1)
        raise RuntimeError(f"{label} 오류 {code}. {GATEWAY_HINTS.get(code, '')}".strip())


def http_get(url: str, params: dict | None = None, label: str = "",
             tries: int = 3, timeout: int = 25) -> requests.Response:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            if r.status_code >= 400:
                check_gateway(r.text, label or url)
                r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(scrub(f"{label or url} 접속 실패: {last}"))


def service_key() -> str:
    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not key:
        raise RuntimeError("DATA_GO_KR_KEY 환경변수가 없습니다.")
    if "%" in key:  # 인코딩 키를 넣었으면 디코딩 키로 바꿔 씁니다
        key = unquote(key)
    _secrets.append(key)
    return key


def first_list(data) -> list[dict]:
    """JSON 응답 안에서 공고 목록(딕셔너리 리스트)을 찾아 돌려줍니다."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("result"), list):
            return data["result"]
        for v in data.values():
            if isinstance(v, (dict, list)):
                found = first_list(v)
                if found:
                    return found
    return []


# ── 설정과 필터 ──────────────────────────────────────────────

def load_config() -> dict:
    with open(CONFIG_PATH, "rb") as f:
        cfg = tomllib.load(f)
    for section in ("settings", "notify", "filters", "gojobs", "site"):
        cfg.setdefault(section, {})
    for inst in cfg.setdefault("institution", []):
        inst.setdefault("source", "alio")
        inst.setdefault("match", [inst["name"]])
    return cfg


class Matcher:
    def __init__(self, cfg: dict):
        self.insts = [i for i in cfg["institution"] if i["source"] != "web"]
        self.exclude = cfg["filters"].get("exclude_title", [])
        self.extra = cfg["filters"].get("extra_title_keywords", [])

    def label(self, inst_name: str, title: str) -> str | None:
        """알릴 공고면 표시할 기관 이름을, 아니면 None을 돌려줍니다."""
        if any(x in title for x in self.exclude):
            return None
        for inst in self.insts:
            # 기본은 기관명에서만 찾습니다. 제목에 다른 기관 이름이 언급된 공고가 섞이지 않게요.
            # (다른 기관 명의로 올라오는 곳은 config에 match_title = true)
            haystack = f"{inst_name} {title}" if inst.get("match_title") else inst_name
            if any(m in haystack for m in inst["match"]):
                need = inst.get("title_any")
                if need and not any(w in title for w in need):
                    continue
                return inst["name"]
        if any(k in title for k in self.extra):
            return f"{inst_name or '기타 기관'} (키워드)"
        return None


# ── 잡알리오 ────────────────────────────────────────────────

def fetch_alio(cfg: dict, key: str, limit: int | None = None) -> list[dict]:
    days = int(cfg["settings"].get("lookback_days", 21))
    start = (today_kst() - timedelta(days=days)).isoformat()
    rows: list[dict] = []
    for page in range(1, 41):
        params = {"serviceKey": key, "resultType": "json", "ongoingYn": "Y",
                  "pbancBgngYmd": start, "numOfRows": 100, "pageNo": page}
        r = http_get(ALIO_URL, params, "잡알리오 API")
        check_gateway(r.text, "잡알리오 API")
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError("잡알리오 API 응답을 읽을 수 없습니다: " + r.text[:200])
        code = str(data.get("resultCode", "")) if isinstance(data, dict) else ""
        if code not in OK_CODES:
            raise RuntimeError(f"잡알리오 API 오류 {code}: {data.get('resultMsg', '')}")
        batch = first_list(data)
        if limit is not None and not batch:
            print("원본 응답 앞부분:\n" + r.text[:1500])
        rows.extend(batch)
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        total = int(data.get("totalCount") or 0) if isinstance(data, dict) else 0
        if not batch or (total and len(rows) >= total) or (not total and len(batch) < 100):
            break
    return rows


def alio_postings(rows: list[dict], matcher: Matcher) -> list[Posting]:
    out = []
    for it in rows:
        sn = pick(it, ALIO_FIELDS["id"])
        title = pick(it, ALIO_FIELDS["title"])
        inst = pick(it, ALIO_FIELDS["inst"])
        label = matcher.label(inst, title)
        if not label:
            continue
        out.append(Posting(
            uid=f"alio:{sn or short_hash(inst + title)}",
            source="alio", institution=label, title=title,
            url=ALIO_VIEW.format(sn) if sn else "https://job.alio.go.kr",
            deadline=iso_date(pick(it, ALIO_FIELDS["deadline"])), raw_inst=inst,
        ))
    return out


# ── 나라일터 ────────────────────────────────────────────────

def parse_gojobs(content: bytes) -> tuple[list[dict], int, str, str]:
    text = content.decode("utf-8", errors="replace").lstrip()
    if text.startswith("{"):
        data = json.loads(text)
        total = data.get("totalCount", 0) if isinstance(data, dict) else 0
        return first_list(data), int(total or 0), "", ""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        raise RuntimeError("나라일터 API 응답을 읽을 수 없습니다: " + text[:200])
    rows, total, code, msg = [], 0, "", ""
    for el in root.iter():
        tag = el.tag.split("}")[-1].lower()
        value = (el.text or "").strip()
        if tag == "item":
            rows.append({c.tag.split("}")[-1]: (c.text or "").strip() for c in el})
        elif tag == "totalcount" and value.isdigit():
            total = int(value)
        elif tag == "resultcode":
            code = value
        elif tag == "resultmsg":
            msg = value
    return rows, total, code, msg


def fetch_gojobs(cfg: dict, key: str, limit: int | None = None) -> list[dict]:
    """나라일터 API는 해외(GitHub 서버)에서 부르면 응답이 느리거나 끊길 때가 많습니다. 그래서
    최근 며칠치만 받고, 요청마다 https와 http를 번갈아 시도하며,
    중간에 막히면 거기까지 받은 공고는 버리지 않고 씁니다."""
    g = cfg["gojobs"]
    days = int(g.get("lookback_days", 5))
    size = int(g.get("page_size", 50))
    budget = float(g.get("time_budget_sec", 240))
    fmt = g.get("date_format", "%Y%m%d")
    end = today_kst()
    start = end - timedelta(days=days)
    urls = [GOJOBS_URL, GOJOBS_URL.replace("https://", "http://", 1)]
    prefer = 0
    started = time.monotonic()
    rows: list[dict] = []
    ids: set[str] = set()
    for page in range(1, 101):
        params = {"serviceKey": key, "Begin_de": start.strftime(fmt), "End_de": end.strftime(fmt),
                  "pageNo": page, "numOfRows": size}
        params.update(g.get("extra_params", {}))
        r, last_error = None, ""
        for attempt in range(4):
            if time.monotonic() - started > budget:
                last_error = last_error or "시간 제한 초과"
                break
            url = urls[(prefer + attempt) % 2]
            try:
                r = http_get(url, params, "나라일터 API", tries=1, timeout=30)
                prefer = urls.index(url)  # 잘 되는 주소를 다음 요청에도 먼저 씁니다
                break
            except RuntimeError as e:
                msg = str(e)
                if "오류 " in msg and "접속 실패" not in msg:
                    raise  # 인증키·파라미터 문제는 다시 해도 같으니 바로 알립니다
                last_error = msg
                time.sleep(2)
        if r is None:
            if rows:
                print(f"나라일터: {page}쪽에서 응답이 없어, 받은 데까지({len(rows)}건)만 씁니다.", file=sys.stderr)
                break
            short = re.sub(r"\s+", " ", last_error)[:160]
            raise RuntimeError("나라일터 서버가 응답하지 않았습니다. 해외에서 접속이 느린 것으로 보이며, "
                               f"다음 실행 때 다시 시도합니다. ({short})")
        check_gateway(r.text, "나라일터 API")
        batch, total, code, msg = parse_gojobs(r.content)
        if limit is not None and not batch:
            print("원본 응답 앞부분:\n" + r.text[:1500])
        if not batch and code not in OK_CODES:
            raise RuntimeError(f"나라일터 API 오류 {code}: {msg}")
        added = 0
        for it in batch:
            k = pick(it, GOJOBS_FIELDS["id"]) or json.dumps(it, sort_keys=True, ensure_ascii=False)
            if k not in ids:
                ids.add(k)
                rows.append(it)
                added += 1
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        if not batch or added == 0 or (total and len(rows) >= total):
            break
        time.sleep(0.5)
    return rows


def gojobs_postings(rows: list[dict], matcher: Matcher) -> list[Posting]:
    out, warned = [], False
    for it in rows:
        idx = pick(it, GOJOBS_FIELDS["id"])
        title = pick(it, GOJOBS_FIELDS["title"])
        inst = pick(it, GOJOBS_FIELDS["inst"])
        if not title or not inst:
            if not warned:
                print("나라일터: 제목/기관 필드를 찾지 못했습니다. --probe로 필드 이름을 확인하세요. "
                      f"받은 필드: {', '.join(it.keys())}", file=sys.stderr)
                warned = True
            values = [str(v) for v in it.values() if v]
            title = title or (max(values, key=len)[:150] if values else "(제목 없음)")
            inst = inst or " ".join(values)  # 기관 필드를 모르면 전체 내용에서 기관명을 찾습니다
        label = matcher.label(inst, title)
        if not label:
            continue
        link = pick(it, GOJOBS_FIELDS["url"])
        if link:
            link = urljoin("https://www.gojobs.go.kr/", link)
        out.append(Posting(
            uid=f"gojobs:{idx or short_hash(inst + title)}",
            source="gojobs", institution=label, title=title,
            url=link or (GOJOBS_VIEW.format(idx) if idx else "https://www.gojobs.go.kr"),
            deadline=iso_date(pick(it, GOJOBS_FIELDS["deadline"])), raw_inst=inst,
        ))
    return out


# ── 홈페이지 게시판 ──────────────────────────────────────────

DATE_RE = re.compile(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
EN_DATE_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r",?\s+(20\d{2})", re.I)
EN_DATE_MDY = re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})", re.I)


def _dates_in(text: str) -> list[str]:
    """글 안의 날짜를 YYYY-MM-DD로 모읍니다. 2026-12-28, 2026.12.28, 15th January 2027, January 15, 2027 모두 읽습니다."""
    found: list[tuple[int, str]] = []
    for m in DATE_RE.finditer(text):
        y, mo, d = m.groups()
        found.append((m.start(), f"{y}-{int(mo):02d}-{int(d):02d}"))
    for m in EN_DATE_DMY.finditer(text):
        d, mon, y = m.groups()
        found.append((m.start(), f"{y}-{_MONTHS[mon[:3].lower()]:02d}-{int(d):02d}"))
    for m in EN_DATE_MDY.finditer(text):
        mon, d, y = m.groups()
        found.append((m.start(), f"{y}-{_MONTHS[mon[:3].lower()]:02d}-{int(d):02d}"))
    return [x for _, x in sorted(found)]


def _row_of(a, is_posting_link=None):
    """링크가 들어 있는 목록 한 줄을 찾습니다. 표(tr)나 목록(li)이 없으면 링크를 감싼 작은 상자(카드)를 쓰되,
    다른 공고 링크까지 품은 큰 상자로는 넓히지 않습니다."""
    best = a
    for parent in a.parents:
        if parent.name in ("tr", "li"):
            return parent
        if parent.name in ("table", "ul", "ol", "body", "main", "[document]") or parent.parent is None:
            break
        if len(parent.get_text(" ", strip=True)) > 400:
            break
        if is_posting_link:
            targets = {x.get("href") for x in parent.find_all("a") if is_posting_link(x.get("href") or "")}
            if len(targets) > 1:
                break
        best = parent
    return best


def _urls(inst: dict) -> list[str]:
    u = inst.get("url") or []
    return [u] if isinstance(u, str) else list(u)


def fetch_web(inst: dict, default_keywords: list[str], today: date | None = None) -> list[Posting]:
    """게시판 페이지에서 공고로 보이는 링크를 모읍니다.
    사이트마다 구조가 달라도 동작하도록 링크 글자와, 그 링크가 있는 줄의 글자만 봅니다.

    config에서 출처마다 쓸 수 있는 설정:
      url           : 주소 하나, 또는 ["주소1", "주소2"]처럼 여러 개
      link_keywords : 링크 글자에 이 말이 있어야 공고로 봅니다 (빈 목록이면 모든 링크)
      href_contains : 링크 주소에 이 글자가 있어야 합니다 (예: "/job/")
      title_any     : 링크 글자에 이 말 중 하나가 있어야 합니다 (대소문자 무시)
      row_any       : 그 줄(구분·기관 칸 포함)에 이 말 중 하나가 있어야 합니다
      row_labels    : 모아 보는 게시판용. 줄에 들어 있는 기관 이름으로 표시하고, 없으면 건너뜁니다
      row_deadline  : true면 그 줄의 날짜를 마감일로 씁니다
      status_regex  : 링크 대신 페이지 문장을 지켜봅니다. 이 정규식에 맞는 문장이 바뀌면 알립니다
                      (예: 'Applications are currently CLOSED'가 OPEN으로 바뀔 때)"""
    today = today or today_kst()
    keywords = [k.lower() for k in inst.get("link_keywords", default_keywords)]
    href_has = inst.get("href_contains", "")
    title_any = [w.lower() for w in inst.get("title_any", [])]
    row_any = inst.get("row_any", [])
    labels = inst.get("row_labels", [])
    out, uids = [], set()
    for url in _urls(inst):
        r = http_get(url, label=inst["name"])
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        soup = BeautifulSoup(r.text, "html.parser")

        if inst.get("status_regex"):
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            page_text = " ".join(soup.get_text(" ", strip=True).split())
            for m in re.finditer(inst["status_regex"], page_text, re.I):
                sentence = m.group(0).strip()
                uid = "web:" + hashlib.sha1(f"{inst['name']}|{sentence}".encode()).hexdigest()[:16]
                if uid not in uids:
                    uids.add(uid)
                    out.append(Posting(uid, "web", inst["name"], f"모집 상태: {sentence}"[:200],
                                       url, src=inst["name"]))
            continue

        def is_posting(h: str) -> bool:
            if href_has:
                return href_has in h
            return bool(h) and not h.startswith(("javascript", "#"))

        hrefs: set[str] = set()
        for a in soup.find_all("a"):
            text = " ".join(a.get_text(" ", strip=True).split())
            if len(text) < 6:
                continue
            href = (a.get("href") or "").strip()
            if href_has and href_has not in href:
                continue
            if keywords and not any(k in text.lower() for k in keywords):
                continue
            if title_any and not any(w in text.lower() for w in title_any):
                continue
            row_text = " ".join(_row_of(a, is_posting).get_text(" ", strip=True).split())
            if row_any and not any(w in row_text for w in row_any):
                continue
            label = inst["name"]
            if labels:
                hit = next((x for x in labels if x in row_text), None)
                if not hit:
                    continue
                label = hit
            real_link = bool(href) and not href.startswith(("javascript", "#"))
            link = urljoin(url, href) if real_link else url
            if real_link:
                if link in hrefs:
                    continue  # 같은 공고를 가리키는 두 번째 링크('자세히 보기' 등)
                hrefs.add(link)
            dates = _dates_in(row_text)
            deadline = dates[-1] if (dates and inst.get("row_deadline")) else ""
            if deadline and deadline < today.isoformat():
                continue  # 이미 마감된 줄
            # 같은 제목으로 다시 올린 공고도 구분되도록 줄의 날짜를 함께 씁니다
            stamp = dates[0] if dates else ""
            uid = "web:" + hashlib.sha1(f"{inst['name']}|{text}|{stamp}".encode()).hexdigest()[:16]
            if uid not in uids:
                uids.add(uid)
                via = inst["name"] if labels else ""
                out.append(Posting(uid, "web", label, text[:150], link, deadline, via=via, src=inst["name"]))
    return out


# ── 알림 ────────────────────────────────────────────────────

def dday(deadline: str, today: date) -> str:
    try:
        n = (date.fromisoformat(deadline) - today).days
    except ValueError:
        return ""
    return "오늘 마감" if n == 0 else (f"D-{n}" if n > 0 else "마감")


def meta_line(p: Posting, today: date) -> str:
    parts = [p.via or SOURCE_LABEL[p.source]]
    if p.deadline:
        parts.append(f"마감 {p.deadline}")
        parts.append(dday(p.deadline, today))
    return " · ".join(x for x in parts if x)


def grouped(postings: list[Posting]) -> dict[str, list[Posting]]:
    groups: dict[str, list[Posting]] = {}
    for p in postings:
        groups.setdefault(p.institution, []).append(p)
    return groups


def subject_line(postings: list[Posting], errors: list[str], today: date) -> str:
    if postings:
        return f"[채용알림] 새 공고 {len(postings)}건 · {today:%m/%d}"
    if errors:
        return f"[채용알림] 일부 출처를 확인하지 못했어요 · {today:%m/%d}"
    return f"[채용알림] 새 공고 없음 · {today:%m/%d}"


REGION_TITLE = {"domestic": "국내 공고", "overseas": "해외 공고"}


def by_region(postings: list[Posting]) -> list[tuple[str, list[Posting]]]:
    """국내·해외 공고가 섞여 있으면 둘로 나눕니다. 한쪽만 있으면 제목 없이 하나로 둡니다."""
    regions = [(r, [p for p in postings if p.region == r]) for r in ("domestic", "overseas")]
    regions = [(r, ps) for r, ps in regions if ps]
    if len(regions) == 1 and regions[0][0] == "domestic":
        return [("", postings)]  # 국내만 있으면 예전처럼 제목 없이
    return regions


def render_text(postings: list[Posting], errors: list[str], today: date) -> str:
    lines = []
    for region, part in by_region(postings):
        if region:
            lines.append(f"[{REGION_TITLE[region]}]\n")
        lines += _render_text_part(part, today)
    if not postings:
        lines.append("새로 올라온 공고가 없습니다.\n")
    if errors:
        lines.append("※ 이번에 확인하지 못한 곳")
        lines += [f"  - {e}" for e in errors]
    return "\n".join(lines)


def _render_text_part(postings: list[Posting], today: date) -> list[str]:
    lines = []
    for inst, ps in grouped(postings).items():
        lines.append(f"■ {inst}")
        for p in ps:
            lines.append(f"  - {p.title}  ({meta_line(p, today)})")
            lines.append(f"    {p.url}")
        lines.append("")
    return lines


def render_html(postings: list[Posting], errors: list[str], today: date) -> str:
    out = ['<div style="font-family:-apple-system,\'Malgun Gothic\',sans-serif;'
           'font-size:14px;line-height:1.6;color:#222;max-width:640px">']
    for region, part in by_region(postings):
        if region:
            out.append(f'<h2 style="margin:28px 0 4px;font-size:17px">{REGION_TITLE[region]}</h2>')
        for inst, ps in grouped(part).items():
            out.append(f'<h3 style="margin:18px 0 6px;font-size:15px;border-bottom:1px solid #ddd;'
                       f'padding-bottom:4px">{html.escape(inst)}</h3><ul style="margin:0;padding-left:18px">')
            for p in ps:
                out.append(f'<li style="margin-bottom:8px"><a href="{html.escape(p.url, quote=True)}" '
                           f'style="color:#1a56db;text-decoration:none">{html.escape(p.title)}</a><br>'
                           f'<span style="color:#666;font-size:12px">{html.escape(meta_line(p, today))}</span></li>')
            out.append("</ul>")
    if not postings:
        out.append("<p>새로 올라온 공고가 없습니다.</p>")
    if errors:
        out.append('<p style="margin-top:24px;color:#a33;font-size:12px">※ 이번에 확인하지 못한 곳<br>'
                   + "<br>".join(html.escape(e) for e in errors) + "</p>")
    out.append("</div>")
    return "".join(out)


def send_email(cfg: dict, postings: list[Posting], errors: list[str], today: date) -> None:
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").replace(" ", "")
    if not user or not password:
        raise RuntimeError("SMTP_USER / SMTP_PASSWORD 환경변수가 필요합니다.")
    _secrets.append(password)
    to = [x.strip() for x in (os.environ.get("MAIL_TO") or user).split(",") if x.strip()]

    msg = EmailMessage()
    msg["Subject"] = subject_line(postings, errors, today)
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(render_text(postings, errors, today))
    msg.add_alternative(render_html(postings, errors, today), subtype="html")

    host = cfg["notify"].get("smtp_host", "smtp.gmail.com")
    port = int(cfg["notify"].get("smtp_port", 465))
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls()
                s.login(user, password)
                s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("메일 로그인 실패. 일반 비밀번호가 아니라 '앱 비밀번호'를 넣었는지 확인하세요.")


def send_discord(postings: list[Posting], errors: list[str], today: date) -> None:
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        raise RuntimeError("DISCORD_WEBHOOK_URL 환경변수가 필요합니다.")
    _secrets.append(url)
    lines = [f"**{subject_line(postings, errors, today)}**"]
    for region, part in by_region(postings):
        if region:
            lines.append(f"\n**[{REGION_TITLE[region]}]**")
        for inst, ps in grouped(part).items():
            lines.append(f"\n__{inst}__")
            for p in ps:
                title = p.title.replace("[", "(").replace("]", ")")
                lines.append(f"• [{title}](<{p.url}>)  {meta_line(p, today)}")
    if errors:
        lines.append("\n※ 확인하지 못한 곳\n" + "\n".join(f"- {e}" for e in errors))

    chunks, chunk = [], ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 1900:  # 디스코드 메시지 길이 제한(2000자)
            chunks.append(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        chunks.append(chunk)
    for c in chunks:
        r = requests.post(url, json={"content": c}, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"디스코드 전송 실패 (HTTP {r.status_code})")
        time.sleep(1)


def notify(cfg: dict, postings: list[Posting], errors: list[str], today: date) -> None:
    method = cfg["notify"].get("method", "email")
    if method == "email":
        send_email(cfg, postings, errors, today)
    elif method == "discord":
        send_discord(postings, errors, today)
    else:
        raise RuntimeError(f"알 수 없는 알림 방식: {method} (email 또는 discord)")


# ── 상태 저장 ───────────────────────────────────────────────

def load_state() -> dict:
    state = {}
    if STATE_PATH.exists():
        try:
            state = json.loads(STATE_PATH.read_text("utf-8"))
        except json.JSONDecodeError:
            print("seen.json이 손상되어 새로 시작합니다.", file=sys.stderr)
    state.setdefault("seen", {})
    state.setdefault("web_baselined", [])
    state.setdefault("board", {})
    return state


def save_state(state: dict, keep_days: int) -> None:
    cutoff = (today_kst() - timedelta(days=keep_days)).isoformat()
    state["seen"] = {k: v for k, v in sorted(state["seen"].items()) if v >= cutoff}
    state["board"] = {k: v for k, v in state["board"].items() if v.get("last_seen", "") >= cutoff}
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", "utf-8")


# ── 웹페이지 ────────────────────────────────────────────────

def update_board(board: dict, found: list[Posting], new: list[Posting], today: date) -> None:
    """접수 중인 공고 목록을 갱신합니다. 웹페이지는 이 목록으로 만들어집니다."""
    t = today.isoformat()
    first_run = not board
    new_uids = {p.uid for p in new}
    by_url = {(e.get("source"), e.get("url")): k for k, e in board.items()}
    for p in found:
        old_key = by_url.get((p.source, p.url))
        if p.title_key not in board and old_key and p.source != "web":
            board[p.title_key] = board.pop(old_key)  # 비교 방식이 바뀐 예전 항목을 새 이름으로 옮깁니다
        entry = board.get(p.title_key)
        if entry:
            entry["last_seen"] = t
            entry["inst"] = p.institution
            if p.raw_inst:
                entry["raw_inst"] = p.raw_inst
            if p.deadline and not entry.get("deadline"):
                entry["deadline"] = p.deadline
            continue
        if p.source == "web" and p.uid not in new_uids:
            continue  # 게시판에 예전부터 있던 글은 웹페이지에 올리지 않습니다
        board[p.title_key] = {
            "inst": p.institution, "title": p.title, "url": p.url, "deadline": p.deadline,
            "source": p.source, "first_seen": t, "last_seen": t, "raw_inst": p.raw_inst,
            **({"via": p.via} if p.via else {}),
            **({"src": p.src} if p.src else {}),
            # 처음 실행 때 모인 공고는 '새 공고'로 표시하지 않습니다
            **({"initial": True} if first_run else {}),
        }


def write_site(cfg: dict, board: dict, errors: list[str], today: date, matcher: Matcher) -> None:
    if not TEMPLATE_PATH.exists():
        return
    t = today.isoformat()
    recent = (today - timedelta(days=2)).isoformat()  # 출처 하나가 잠깐 실패해도 목록이 비지 않게
    web_window = (today - timedelta(days=30)).isoformat()
    week = (today - timedelta(days=7)).isoformat()

    by_src = {i["name"]: i for i in cfg["institution"]}

    def visible(e: dict) -> bool:
        if e.get("deadline") and e["deadline"] < t:
            return False
        source, last = e.get("source"), e.get("last_seen", "")
        if source == "web" and by_src.get(e.get("src", ""), {}).get("show_existing"):
            return last >= recent  # 열린 공고만 보여주는 목록: 목록에 있는 동안 계속 표시
        if source in ("alio", "gojobs"):
            # 지금 설정으로 다시 걸러서, 기관 목록을 바꾸면 홈페이지에도 바로 반영되게 합니다
            if "raw_inst" not in e:
                return False
            label = matcher.label(e["raw_inst"], e.get("title", ""))
            if not label:
                return False
            e["inst"] = label
        if source == "gojobs":  # 나라일터는 최근 며칠치만 다시 받으므로 마감일까지 계속 보여줍니다
            return bool(e.get("deadline")) or last >= week
        if source == "web":
            return last >= recent and e.get("first_seen", "") >= web_window
        return last >= recent

    jobs = []
    for e in board.values():
        if not visible(e):
            continue
        conf = by_src.get(e.get("src", ""), {})
        jobs.append({**e, "region": conf.get("region", "domestic"), "group": conf.get("group", "")})
    failed = []
    for err in errors:
        name = err.split(":")[0] if ":" in err else "공공데이터포털 API"
        if name not in failed:
            failed.append(name)
    notice = (f"이번 확인에서 {', '.join(failed)} 목록을 읽지 못했습니다. "
              "그 출처는 직전에 확인한 공고까지 보여줍니다.") if failed else ""
    active = set()
    for i in cfg["institution"]:
        if i["source"] != "web" or _urls(i):
            active.update(i.get("row_labels") or [i["name"]])
    data = {
        "title": cfg["site"].get("title", "채용공고 모아보기"),
        "generated": datetime.now(KST).isoformat(timespec="minutes"),
        "institutions": len(active),
        "notice": notice,
        "jobs": jobs,
        "groups": cfg.get("group", []),
        "links": cfg.get("link", []),
    }
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = TEMPLATE_PATH.read_text("utf-8").replace("__JOBWATCH_DATA__", payload)
    SITE_DIR.mkdir(exist_ok=True)
    (SITE_DIR / "index.html").write_text(page, "utf-8")
    print(f"웹페이지를 만들었습니다: site/index.html (공고 {len(jobs)}건)")


# ── 실행 ────────────────────────────────────────────────────

def probe(cfg: dict) -> None:
    key = service_key()
    for name, fetch in (("잡알리오", fetch_alio), ("나라일터", fetch_gojobs)):
        print(f"\n=== {name} ===")
        try:
            rows = fetch(cfg, key, limit=2)
        except Exception as e:
            print(scrub(str(e)))
            continue
        for it in rows:
            print(json.dumps(it, ensure_ascii=False, indent=2))
        if rows:
            print("필드 이름:", ", ".join(rows[0].keys()))
    default_kw = cfg["settings"].get("link_keywords", ["채용", "모집", "공고"])
    for inst in cfg["institution"]:
        if inst["source"] == "web" and _urls(inst):
            print(f"\n=== {inst['name']} (홈페이지) ===")
            try:
                for p in fetch_web(inst, default_kw)[:10]:
                    extra = f" ({p.institution})" if p.via else ""
                    print(f"- {p.title}{extra}  {p.deadline}\n  {p.url}")
            except Exception as e:
                print(scrub(str(e)))


def main() -> int:
    ap = argparse.ArgumentParser(description="채용공고 알리미")
    ap.add_argument("--dry-run", action="store_true", help="보내지도 저장하지도 않고 출력만")
    ap.add_argument("--probe", action="store_true", help="API 응답 필드 확인")
    ap.add_argument("--test-notify", action="store_true", help="가짜 공고로 알림 시험")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(line_buffering=True)  # GitHub Actions 기록에 순서대로 찍히게
    except Exception:
        pass

    cfg = load_config()
    today = today_kst()

    if args.test_notify:
        sample = [Posting("test", "alio", "테스트 기관", "알림 설정 시험용 공고입니다",
                          "https://job.alio.go.kr", (today + timedelta(days=7)).isoformat())]
        notify(cfg, sample, [], today)
        print("시험 알림을 보냈습니다.")
        return 0
    if args.probe:
        probe(cfg)
        return 0

    matcher = Matcher(cfg)
    state = load_state()
    seen = state["seen"]
    found: list[Posting] = []
    errors: list[str] = []

    source_ok = state.setdefault("source_ok", {})
    reported = state.setdefault("error_reported", {})
    recent_ok = (today - timedelta(days=2)).isoformat()
    week_ago = (today - timedelta(days=7)).isoformat()

    def failed(src: str, msg: str) -> None:
        """실패를 기록합니다. 최근에 잘 되던 곳의 일시적 실패나, 이번 주에 이미 알린 실패는 메일로 보내지 않습니다."""
        if source_ok.get(src, "") >= recent_ok:
            print("경고(일시적, 알림 생략):", msg, file=sys.stderr)
        elif reported.get(src, "") >= week_ago:
            print("경고(이번 주에 이미 알림):", msg, file=sys.stderr)
        else:
            errors.append(msg)
            reported[src] = today.isoformat()

    def succeeded(src: str) -> None:
        source_ok[src] = today.isoformat()
        reported.pop(src, None)

    if matcher.insts or matcher.extra:
        try:
            key = service_key()
        except RuntimeError as e:
            errors.append(str(e))
            key = ""
        if key:
            for name, src, fetch, convert in (("잡알리오", "alio", fetch_alio, alio_postings),
                                              ("나라일터", "gojobs", fetch_gojobs, gojobs_postings)):
                if src == "gojobs" and not cfg["gojobs"].get("enabled", True):
                    continue
                try:
                    rows = fetch(cfg, key)
                    ps = convert(rows, matcher)
                    print(f"{name}: 공고 {len(rows)}건 확인, 관심 공고 {len(ps)}건")
                    found += ps
                    succeeded(src)
                except Exception as e:
                    failed(src, f"{name}: {scrub(str(e))}")

    default_kw = cfg["settings"].get("link_keywords", ["채용", "모집", "공고"])
    shown_quietly: list[Posting] = []
    for inst in cfg["institution"]:
        if inst["source"] != "web" or not _urls(inst):
            continue
        try:
            ps = fetch_web(inst, default_kw, today)
            succeeded("web:" + inst["name"])
        except Exception as e:
            failed("web:" + inst["name"], f"{inst['name']}: {scrub(str(e))}")
            continue
        if inst["name"] not in state["web_baselined"]:
            # 처음 보는 게시판은 예전 글이 한꺼번에 오지 않도록 기억만 해 둡니다
            for p in ps:
                seen[p.uid] = today.isoformat()
            if inst.get("show_existing"):
                # 지금 열려 있는 공고만 보여주는 목록이면, 알림은 보내지 않되 홈페이지에는 올립니다
                shown_quietly.extend(p for p in ps if not any(x in p.title for x in matcher.exclude))
            state["web_baselined"].append(inst["name"])
            print(f"{inst['name']}: 처음 확인이라 지금 있는 글 {len(ps)}개는 알리지 않고 기억만 합니다.")
            continue
        print(f"{inst['name']}: 공고로 보이는 링크 {len(ps)}개 확인")
        found += [p for p in ps if not any(x in p.title for x in matcher.exclude)]

    by_src = {i["name"]: i for i in cfg["institution"]}
    for p in found:
        p.region = by_src.get(p.src, {}).get("region", "domestic")

    new: list[Posting] = []
    taken: set[str] = set()
    for p in found:
        keys = {p.uid, p.title_key}
        if keys & seen.keys() or keys & taken:
            continue
        taken |= keys
        new.append(p)
    for p in found:  # 아직 보이는 공고는 날짜를 갱신해서 잊지 않게 합니다
        seen[p.uid] = today.isoformat()
        seen.setdefault(p.title_key, today.isoformat())  # 제목 비교용은 처음 본 날만 기억합니다
    update_board(state["board"], found, new, today)
    for p in shown_quietly:
        state["board"].setdefault(p.title_key, {
            "inst": p.institution, "title": p.title, "url": p.url, "deadline": p.deadline,
            "source": p.source, "first_seen": today.isoformat(), "last_seen": today.isoformat(),
            "src": p.src, "initial": True, **({"via": p.via} if p.via else {}),
        })
    write_site(cfg, state["board"], errors, today, matcher)

    order = {i["name"]: n for n, i in enumerate(cfg["institution"])}
    new.sort(key=lambda p: (p.region != "domestic", order.get(p.src or p.institution, order.get(p.institution, 999)),
                            p.deadline or "9999-99-99"))

    print(f"\n새 공고 {len(new)}건")
    for e in errors:
        print("경고:", e, file=sys.stderr)

    if args.dry_run:
        print("\n" + render_text(new, errors, today))
        return 0

    n = cfg["notify"]
    if new or (errors and n.get("notify_errors", True)) or n.get("send_when_empty", False):
        notify(cfg, new, errors, today)  # 실패하면 여기서 멈추고 저장하지 않아 다음 실행 때 다시 보냅니다
        print("알림을 보냈습니다.")

    lookback = int(cfg["settings"].get("lookback_days", 21))
    keep = max(int(cfg["settings"].get("keep_days", 90)), lookback * 2)
    save_state(state, keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
