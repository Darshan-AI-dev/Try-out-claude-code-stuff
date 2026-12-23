#!/usr/bin/env python3
"""Personal-use scraper for public Webnovel chapter comments.

Needs a visible Chromium window (you sign in / clear any "Just a moment..." check
yourself). No stealth, spoofing, proxies or captcha solving. Read-only.

Commands (run from anywhere):
  python scrape.py toc                 # fetch table of contents + run the ID checks
  python scrape.py probe               # chapter 1 only; saves raw JSON to ../output/raw/ to inspect how comments load
  python scrape.py run --test          # chapters 1, 2, 56; prints 10 sample rows + counts, then stops
  python scrape.py run                 # chapters 1-100, resumable
  python scrape.py build               # rebuild comments.csv/json + summary.md from saved progress
Setup: pip install playwright && playwright install chromium
"""
import argparse, csv, json, random, re, sys, time
from pathlib import Path
from urllib.parse import urlparse

BOOK = "7996858406002505"
BASE = "https://m.webnovel.com"
ROOT = Path(__file__).resolve().parent.parent
OUT, PROG, RAW, PROFILE = ROOT / "output", ROOT / "output" / "progress", ROOT / "output" / "raw", ROOT / "profile"
KNOWN = {1: "21533585005668024", 2: "21533591984989882", 3: "21533600574924475",
         4: "21533605675198140", 56: "22980384467770079", 57: "22983143984257783"}
FIELDS = ["chapter_number", "chapter_title", "chapter_id", "comment_id", "author", "text",
          "likes", "reply_count", "date", "is_reply", "parent_comment_id"]
TOTAL_CHAPTERS = 100


class Stop(Exception):
    pass


class Blocked(Exception):
    """The site refused a chapter (403/429). Not saved as done, so a later run tries it again."""


def nap(): time.sleep(random.uniform(3, 6))


def get(d, paths, default=None):
    for p in paths:
        cur = d
        for k in p.split("."):
            cur = cur.get(k) if isinstance(cur, dict) else None
        if cur not in (None, ""):
            return cur
    return default


# ---------- browser helpers ----------
class Session:
    def __init__(self, pw):
        PROFILE.mkdir(parents=True, exist_ok=True)
        self.ctx = pw.chromium.launch_persistent_context(str(PROFILE), headless=False,
                                                         viewport={"width": 430, "height": 900})
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.json_responses, self.bad_status = [], []
        self.page_status = None  # status of the latest main page load, including reloads after a check page
        self.blocked_data = []   # refused data requests to the site itself (not third-party ads/analytics)
        self.page.on("response", self._on_response)
        self.blocked_streak = 0

    def _on_response(self, r):
        try:
            if r.request.is_navigation_request() and r.frame == self.page.main_frame:
                self.page_status = r.status
            if (r.status in (403, 429) and r.request.resource_type in ("xhr", "fetch")
                    and (urlparse(r.url).hostname or "").endswith("webnovel.com")):
                self.blocked_data.append((r.status, r.url))
            if r.status in (403, 429) and r.request.resource_type in ("document", "xhr", "fetch"):
                self.bad_status.append((r.status, r.url))
            if "json" in (r.headers.get("content-type") or "") and r.status == 200:
                self.json_responses.append((r.url, r.json()))
        except Exception:
            pass

    def clear_check(self, max_wait=600):
        waited = 0
        while "just a moment" in (self.page.title() or "").lower():
            if waited == 0:
                print(">>> Check page detected. Please clear it / sign in in the browser window. Waiting...")
            time.sleep(5); waited += 5
            if waited > max_wait:
                raise Stop("Check not cleared within 10 minutes.")

    def goto(self, url):
        self.json_responses.clear(); self.bad_status.clear(); self.blocked_data.clear()
        self.page_status = None
        self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        self.clear_check()
        refused = len(self.bad_status)
        try: self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception: pass
        if self.page_status in (403, 429):
            self.blocked_streak += 1
        else:
            self.blocked_streak = 0
        if self.blocked_streak >= 2 or refused >= 3:
            raise Stop(f"Repeated 403/429 responses: {self.bad_status[:3]}")


# ---------- table of contents ----------
def walk_chapters(obj, found):
    """Find dicts that look like chapter entries in any JSON."""
    if isinstance(obj, dict):
        cid = get(obj, ["chapterId", "id"]); idx = get(obj, ["chapterIndex", "index", "chapterNo", "chapterNum"])
        name = get(obj, ["chapterName", "name", "title"])
        if cid and idx is not None and name and str(cid).isdigit() and len(str(cid)) >= 15:
            try: found[int(idx)] = (str(cid), str(name))
            except (TypeError, ValueError): pass
        for v in obj.values(): walk_chapters(v, found)
    elif isinstance(obj, list):
        for v in obj: walk_chapters(v, found)


def fetch_toc(s):
    found = {}
    for path in (f"/book/{BOOK}/catalog", f"/book/{BOOK}"):
        s.goto(BASE + path)
        for _ in range(15):  # scroll to trigger lazy lists
            s.page.mouse.wheel(0, 4000); time.sleep(0.7)
        for _, data in s.json_responses: walk_chapters(data, found)
        # fallback: chapter links in the page itself
        links = s.page.eval_on_selector_all(f'a[href*="/book/{BOOK}/"]',
                                            "els=>els.map(e=>[e.getAttribute('href'),e.innerText.trim()])")
        for href, text in links:
            m = re.search(rf"/book/{BOOK}/(\d{{15,}})", href or "")
            if m:
                n = re.search(r"(?:chapter\s*)?(\d+)", text, re.I)
                if n and int(n.group(1)) not in found:
                    found[int(n.group(1))] = (m.group(1), text)
        if len(found) >= TOTAL_CHAPTERS: break
    return found


def verify(found):
    errs = []
    for n, cid in KNOWN.items():
        if n not in found: errs.append(f"chapter {n} missing from TOC")
        elif found[n][0] != cid: errs.append(f"chapter {n}: TOC has {found[n][0]}, expected {cid}")
    for n in range(1, TOTAL_CHAPTERS + 1):
        if n not in found: errs.append(f"chapter {n} missing from TOC")
    nums = [n for n in range(1, TOTAL_CHAPTERS + 1) if n in found]
    for a, b in zip(nums, nums[1:]):
        if int(found[b][0]) <= int(found[a][0]):
            errs.append(f"IDs not strictly increasing between chapter {a} and {b}")
    return errs


def load_chapters():
    f = OUT / "chapters.json"
    if not f.exists(): sys.exit("Run `scrape.py toc` first.")
    d = {int(k): tuple(v) for k, v in json.loads(f.read_text("utf-8")).items()}
    errs = verify(d)
    if errs: sys.exit("TOC verification failed:\n" + "\n".join(errs))
    return d


def cmd_toc(pw):
    OUT.mkdir(exist_ok=True)
    s = Session(pw)
    found = {n: v for n, v in fetch_toc(s).items() if 1 <= n <= TOTAL_CHAPTERS}
    (OUT / "chapters_raw_attempt.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), "utf-8")
    errs = verify(found)
    if errs:
        print("TOC CHECK FAILED - stopping. Nothing scraped.\n" + "\n".join(errs[:30]))
        sys.exit(1)
    (OUT / "chapters.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), "utf-8")
    print(f"TOC OK: {len(found)} chapters; IDs for 1,2,3,4,56,57 match; IDs strictly increasing.")
    s.ctx.close()


# ---------- comment extraction ----------
TEXT_K = ["content", "commentContent", "text", "comment"]
ID_K = ["commentId", "id", "replyId"]


def walk_comments(obj, out, parent=None):
    if isinstance(obj, dict):
        cid = get(obj, ID_K); text = get(obj, TEXT_K)
        if cid is not None and isinstance(text, str):
            pid = get(obj, ["parentCommentId", "parentId", "rootCommentId"]) or parent
            replies = get(obj, ["replyAmount", "replyCount", "replyNum", "replies_count", "subCommentNum"], 0)
            out[str(cid)] = {
                "comment_id": str(cid),
                "author": get(obj, ["userName", "nickName", "nickname", "authorName", "user.name", "user.userName", "name"], ""),
                "text": text,
                "likes": get(obj, ["likeAmount", "likeCount", "likes", "praiseNum", "likeNum"], 0),
                "reply_count": replies if isinstance(replies, int) else 0,
                "date": get(obj, ["createTime", "createTimeStr", "time", "date", "createdAt"], ""),
                "is_reply": bool(pid and str(pid) != "0"),
                "parent_comment_id": str(pid) if pid and str(pid) != "0" else "",
            }
            for v in obj.values(): walk_comments(v, out, str(cid))
        else:
            for v in obj.values(): walk_comments(v, out, parent)
    elif isinstance(obj, list):
        for v in obj: walk_comments(v, out, parent)


def find_total(responses, page_text):
    for _, data in responses:
        stack = [data]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                for k in ("total", "totalCount", "commentTotal", "commentAmount", "totalNum", "total_count"):
                    if isinstance(o.get(k), int) and o[k] > 0: return o[k]
                stack.extend(o.values())
            elif isinstance(o, list): stack.extend(o)
    m = re.search(r"(\d[\d,]*)\s+comments?", page_text, re.I)
    return int(m.group(1).replace(",", "")) if m else None


MORE_RE = re.compile(r"^(load more|view more|show more|more comments?|view \d+ more.*|view all \d+ repl.*|view \d+ repl.*|more repl.*|show repl.*)$", re.I)


def expand_all(s, collected):
    stable = 0
    for _ in range(200):
        before = len(collected(s))
        s.page.mouse.wheel(0, 6000)
        clicked = 0
        for el in s.page.query_selector_all("button, a, div, span"):
            try:
                t = (el.inner_text() or "").strip()
                if len(t) < 40 and MORE_RE.match(t) and el.is_visible():
                    el.click(timeout=2000); clicked += 1; time.sleep(0.4)
            except Exception: pass
        time.sleep(1.2)
        stable = stable + 1 if (len(collected(s)) == before and not clicked) else 0
        if stable >= 3: break


def collected(s):
    out = {}
    for _, d in s.json_responses: walk_comments(d, out)
    return out


def scrape_chapter(s, n, cid, title, save_raw=False):
    s.goto(f"{BASE}/book/{BOOK}/{cid}/comments?orderType=1")
    if s.page_status in (403, 429):
        raise Blocked(f"chapter page returned {s.page_status}")
    try:
        nd = s.page.eval_on_selector("script#__NEXT_DATA__", "e=>JSON.parse(e.textContent)")
        s.json_responses.append(("__NEXT_DATA__", nd))
    except Exception: pass
    expand_all(s, collected)
    cs = collected(s)
    if not cs and s.blocked_data:  # no comments because the request for them was refused, not because there are none
        raise Blocked(f"no comments captured and data requests were refused: {s.blocked_data[:3]}")
    total = find_total(s.json_responses, s.page.inner_text("body"))
    if save_raw:
        RAW.mkdir(parents=True, exist_ok=True)
        for i, (u, d) in enumerate(s.json_responses):
            (RAW / f"ch{n}_{i:02d}.json").write_text(json.dumps({"url": u, "data": d}, ensure_ascii=False, indent=1), "utf-8")
    rows = [{"chapter_number": n, "chapter_title": title, "chapter_id": cid, **c} for c in cs.values()]
    return {"chapter_number": n, "chapter_title": title, "chapter_id": cid,
            "page_total": total, "captured": len(rows), "rows": rows}


def run_chapters(pw, nums, probe=False):
    chapters = load_chapters(); PROG.mkdir(parents=True, exist_ok=True)
    s = Session(pw); first = True
    try:
        for n in nums:
            f = PROG / f"chapter_{n:03d}.json"
            if f.exists() and not probe:
                print(f"chapter {n}: already done, skipping"); continue
            if not first: nap()
            first = False
            cid, title = chapters[n]
            for attempt in range(3):  # first try + 2 retries
                try:
                    res = scrape_chapter(s, n, cid, title, save_raw=probe)
                    f.write_text(json.dumps(res, ensure_ascii=False, indent=1), "utf-8")
                    f.with_suffix(".failed").unlink(missing_ok=True)
                    flag = "" if res["page_total"] in (None, res["captured"]) else f"  (page says {res['page_total']})"
                    print(f"chapter {n}: {res['captured']} captured{flag}"); break
                except Stop as e:
                    f.with_suffix(".failed").write_text(str(e), "utf-8"); raise
                except Blocked as e:  # don't press on a block; leave the chapter for a later run
                    print(f"chapter {n} blocked: {e}. Marked as failed; the next run will try it again.")
                    f.with_suffix(".failed").write_text(str(e), "utf-8"); break
                except Exception as e:
                    print(f"chapter {n} attempt {attempt+1} failed: {e}")
                    if attempt == 2:
                        f.with_suffix(".failed").write_text(str(e), "utf-8")
                    else: nap()
    finally:
        s.ctx.close()


def build():
    chapters = load_chapters(); rows, lines, failed, empty, mism = [], [], [], [], []
    for n in range(1, TOTAL_CHAPTERS + 1):
        f = PROG / f"chapter_{n:03d}.json"
        if not f.exists():
            failed.append(n); continue
        d = json.loads(f.read_text("utf-8")); rows += d["rows"]
        lines.append(f"| {n} | {d['chapter_title']} | {d['captured']} | {d['page_total'] if d['page_total'] is not None else 'n/a'} |")
        if d["captured"] == 0: empty.append(n)
        if d["page_total"] is not None and d["page_total"] != d["captured"]: mism.append((n, d["captured"], d["page_total"]))
    OUT.mkdir(exist_ok=True)
    with open(OUT / "comments.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore"); w.writeheader(); w.writerows(rows)
    (OUT / "comments.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    md = ["# Summary", f"\nTotal rows: {len(rows)}\n", "| Ch | Title | Captured | Page total |", "|---|---|---|---|", *lines,
          "\n## Not scraped / failed", ", ".join(map(str, failed)) or "none",
          "\n## Came back empty", ", ".join(map(str, empty)) or "none",
          "\n## Captured count differs from page total",
          *([f"- chapter {n}: captured {c}, page total {t}" for n, c, t in mism] or ["none"])]
    (OUT / "summary.md").write_text("\n".join(md), "utf-8")
    print(f"Wrote {len(rows)} rows to {OUT}")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["toc", "probe", "run", "build"])
    ap.add_argument("--test", action="store_true"); a = ap.parse_args()
    if a.cmd == "build": return build()
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            if a.cmd == "toc": cmd_toc(pw)
            elif a.cmd == "probe": run_chapters(pw, [1], probe=True)
            elif a.test:
                run_chapters(pw, [1, 2, 56])
                sample = []
                for n in (1, 2, 56):
                    if not (PROG / f"chapter_{n:03d}.json").exists():
                        print(f"chapter {n}: not captured, see above"); continue
                    sample += json.loads((PROG / f"chapter_{n:03d}.json").read_text("utf-8"))["rows"]
                for r in sample[:10]: print(json.dumps(r, ensure_ascii=False))
                print("\nTest done. Review the above, then run without --test to continue.")
            else:
                run_chapters(pw, range(1, TOTAL_CHAPTERS + 1)); build()
    except Stop as e:
        print(f"STOPPED: {e}"); sys.exit(2)


if __name__ == "__main__":
    main()
