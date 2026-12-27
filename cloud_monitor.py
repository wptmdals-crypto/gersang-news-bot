"""Public Gersang list-page parser. No login or game automation."""
import hashlib
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

NOTICE_URL = "https://www.gersang.co.kr/news/notice.gs?GSbid=1001"
EVENT_URL = "https://www.gersang.co.kr/news/event.gs"
DATE = r"\d{4}[.-]\s?\d{1,2}[.-]\s?\d{1,2}"
DAY = re.compile(rf"^{DATE}$")
PERIOD = re.compile(rf"({DATE})\s*[~～–]\s*({DATE})")
CATEGORY = re.compile(r"^\[(?:공지|점검|패치|안내|이벤트|업데이트|운영|GM|당첨자발표)\]$")
VOID = set("area base br col embed hr img input link meta param source track wbr".split())

def clean(s):
    return " ".join(s.replace("\u200b", "").split())

class Node:
    def __init__(self, tag="", attrs=None, parent=None, value=""):
        self.tag, self.attrs, self.parent, self.value = tag, attrs or {}, parent, value
        self.children = []

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def ancestors(self):
        node = self
        while node:
            yield node
            node = node.parent

class Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = self.current = Node("root")
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, dict(attrs), self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for node in self.current.ancestors():
            if node.tag == tag:
                self.current = node.parent
                break

    def handle_data(self, data):
        if clean(data) and not any(n.tag in {"script", "style", "noscript", "template"} for n in self.current.ancestors()):
            self.current.children.append(Node("#text", parent=self.current, value=clean(data)))

def link(node, base, event=False):
    if node.tag != "a":
        return None
    href = node.attrs.get("href") or ""
    if not href or href.startswith(("#", "javascript:", "mailto:")):
        return None
    url = urljoin(base, href)
    p = urlsplit(url)
    if p.scheme != "https" or p.hostname not in {"www.gersang.co.kr", "gersang.co.kr"}:
        return None
    if event and not p.path.lower().startswith("/event/"):
        return None
    if not event and (p.path != "/news/notice.gs" or p.query == urlsplit(base).query):
        return None
    return url

def ancestors_link(node, base, event=False):
    for n in node.ancestors():
        url = link(n, base, event)
        if url:
            return url
    return None

def make_item(kind, title, date, url):
    key = hashlib.sha256(f"{kind}|{title}|{date}".encode()).hexdigest()
    return {"id": key, "title": title, "date": date, "url": url}

def parse(html, kind):
    doc = Document(html)
    nodes = [n for n in doc.root.walk() if n.tag == "#text"]
    out = {}
    if kind == "notice":
        for i, n in enumerate(nodes):
            if not CATEGORY.fullmatch(n.value):
                continue
            # Only classify a header when a stand-alone date immediately follows its title.
            for j in range(i+2, min(i+6, len(nodes))):
                if DAY.fullmatch(nodes[j].value):
                    title = clean(" ".join(t.value for t in nodes[i+1:j]))
                    if not title or len(title) > 240 or any(CATEGORY.fullmatch(t.value) for t in nodes[i+1:j]):
                        break
                    url = ancestors_link(nodes[i+1], NOTICE_URL) or NOTICE_URL
                    item = make_item(kind, title, nodes[j].value, url)
                    out[item["id"]] = item
                    break
    elif kind == "event":
        for i, n in enumerate(nodes):
            if n.value.replace(" ", "") != "진행중":
                continue
            for j in range(i+2, min(i+14, len(nodes))):
                if nodes[j].value.replace(" ", "") in {"진행중", "종료"}:
                    break
                date = PERIOD.search(" ".join(t.value for t in nodes[max(i+2,j-2):j+1]))
                if not date:
                    continue
                title_node = nodes[i+1]
                title = title_node.value
                if not title or len(title) > 240:
                    break
                url = ancestors_link(title_node, EVENT_URL, True)
                if not url:
                    for anc in title_node.ancestors():
                        if anc.tag in {"html", "body", "root"}:
                            break
                        # Do not accidentally link to another event in a shared list.
                        dates = [x for x in anc.walk() if x.tag == "#text" and x.value.replace(" ", "") == "진행중"]
                        if len(dates) > 1:
                            break
                        candidates = {u for x in anc.walk() if (u := link(x, EVENT_URL, True))}
                        if len(candidates) == 1:
                            url = candidates.pop()
                            break
                item = make_item(kind, title, f"{date.group(1)} ~ {date.group(2)}", url or EVENT_URL)
                out[item["id"]] = item
                break
    else:
        raise ValueError("Unknown category")
    if not out:
        raise ValueError("게시물 추출 0건: 페이지 변경 또는 접속 오류 가능. 기존 기록은 유지합니다.")
    return list(out.values())

# Cloud runner: one check per invocation, no gateway connection.
import json
import os
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

SOURCES = {"notice": NOTICE_URL, "event": EVENT_URL}
LABELS = {"notice": "거상 공지사항", "event": "거상 이벤트"}
STATE = Path("posted.json")

def fetch(kind):
    req = Request(SOURCES[kind], headers={"User-Agent": "GersangNewsNotifier/1.0 (public news monitor)"})
    with urlopen(req, timeout=25) as r:
        raw = r.read(8_000_001)
        encoding = r.headers.get_content_charset()
    if len(raw) > 8_000_000:
        raise ValueError("홈페이지 응답이 너무 큽니다.")
    for codec in dict.fromkeys([encoding, "utf-8-sig", "cp949"]):
        if codec:
            try:
                html = raw.decode(codec)
                break
            except (UnicodeError, LookupError):
                pass
    else:
        raise ValueError("홈페이지 인코딩 확인 실패")
    return parse(html, kind)

def read_state():
    if not STATE.exists():
        return {}
    data = json.loads(STATE.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(k not in {"notice", "event", "notice_backfill", "event_backfill"} or not isinstance(v, list) or any(not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{64}", x) for x in v) for k, v in data.items()):
        raise ValueError("중복 방지 기록 형식 오류. 기존 기록을 보호하기 위해 중지합니다.")
    return data

def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE)

def discord_call(token, channel, payload=None):
    url = f"https://discord.com/api/v10/channels/{channel}" + ("/messages" if payload is not None else "")
    headers = {"Authorization": "Bot " + token, "User-Agent": "DiscordBot (https://github.com, 1.0)", "Content-Type": "application/json"}
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt in range(3):
        req = Request(url, data=body, headers=headers, method="POST" if payload is not None else "GET")
        try:
            with urlopen(req, timeout=20) as r:
                return r.status
        except HTTPError as e:
            if e.code == 429 and attempt < 2:
                try:
                    wait = float(json.loads(e.read()).get("retry_after", 2))
                except Exception:
                    wait = 2
                time.sleep(min(30, max(1, wait)))
                continue
            raise RuntimeError(f"Discord HTTP {e.code}") from None
    raise RuntimeError("Discord 요청 실패")

def payload_for(kind, item):
    return {
        "embeds": [{
            "title": item["title"][:256],
            "url": item["url"],
            "description": ("등록일: " if kind == "notice" else "기간: ") + item["date"],
            "color": 0xD8AA48 if kind == "notice" else 0x37AB85,
            "author": {"name": LABELS[kind] + " · 신규 소식"},
            "footer": {"text": "거상 공식 홈페이지"},
        }],
        "allowed_mentions": {"parse": []},
        "nonce": item["id"][:24],
        "enforce_nonce": True,
    }

def main():
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    values = [v.strip() for v in os.environ.get("DISCORD_CHANNEL_IDS", "").split(",")]
    if not token or len(values) != 2 or any(not re.fullmatch(r"[0-9]{17,20}", v) for v in values) or values[0] == values[1]:
        print("필수 Secret 확인: DISCORD_BOT_TOKEN, DISCORD_CHANNEL_IDS")
        return 1
    channels = dict(zip(SOURCES, values))
    state = read_state()
    failed = False
    test = os.environ.get("SEND_TEST", "").lower() == "true"
    publish_existing = os.environ.get("PUBLISH_EXISTING", "").lower() == "true"
    for kind in SOURCES:
        try:
            items = fetch(kind)
            print(f"{LABELS[kind]}: {len(items)}건 확인")
            discord_call(token, channels[kind])
            if publish_existing:
                # Explicit manual backfill; keep a per-item receipt to avoid repeat backfills.
                marker = kind + "_backfill"
                state.setdefault(kind, [])
                state.setdefault(marker, [])
                known = set(state[kind])
                already = set(state[marker])
                count = 0
                for item in reversed(items):
                    if item["id"] in already:
                        continue
                    payload = payload_for(kind, item)
                    payload["embeds"][0]["author"]["name"] = LABELS[kind] + " · 기존 소식"
                    discord_call(token, channels[kind], payload)
                    if item["id"] not in known:
                        state[kind].append(item["id"])
                        known.add(item["id"])
                    state[marker].append(item["id"])
                    already.add(item["id"])
                    save_state(state)
                    count += 1
                    time.sleep(0.3)
                print(f"{LABELS[kind]} 기존 게시물 {count}건 등록 완료")
            elif kind not in state:
                state[kind] = [x["id"] for x in items]
                save_state(state)
                print(f"{LABELS[kind]} 최초 기준점 저장 (기존 글 알림 없음)")
            else:
                known = set(state[kind])
                count = 0
                for item in reversed(items):
                    if item["id"] in known:
                        continue
                    discord_call(token, channels[kind], payload_for(kind, item))
                    state[kind].append(item["id"])
                    save_state(state)
                    known.add(item["id"])
                    count += 1
                print(f"{LABELS[kind]} 신규 알림 {count}건")
            if test:
                discord_call(token, channels[kind], {"content": f"✅ {LABELS[kind]} 클라우드 연결 테스트입니다.", "allowed_mentions": {"parse": []}})
                print(f"{LABELS[kind]} 클라우드 연결 테스트 성공")
        except HTTPError as exc:
            print(f"{LABELS[kind]} 홈페이지 HTTP {exc.code}")
            failed = True
        except (URLError, TimeoutError):
            print(f"{LABELS[kind]} 네트워크 접속 실패")
            failed = True
        except (ValueError, RuntimeError) as exc:
            print(f"{LABELS[kind]} 오류: {exc}")
            failed = True
        except Exception as exc:
            print(f"{LABELS[kind]} 오류: {type(exc).__name__}")
            failed = True
    return int(failed)

if __name__ == "__main__":
    sys.exit(main())

