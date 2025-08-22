#!/usr/bin/env python3
import os, json, re, time, pathlib, sys
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
from selenium.common.exceptions import TimeoutException

# ===== Konfiguracja =====
INPUT_JSON = "posts.json"                          # lista URL-i /p/.../ i /reel/.../
OUT_DIR = pathlib.Path("site_selenium")            # katalog wyjściowy
ASSETS = OUT_DIR / "assets" / "ig"                 # gdzie zapisujemy obrazy
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Safari/537.36"),
    "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.instagram.com/"
}
TIMEOUT_REQ = 40
WAIT_SECS = 20
AUTOPLAY_MS = 3500  # autoplay karuzeli

load_dotenv()
IG_USER = os.getenv("IG_USERNAME", "").strip()     # opcjonalnie
IG_PASS = os.getenv("IG_PASSWORD", "").strip()     # opcjonalnie

# ===== Pomocnicze =====
def norm_url(u: str) -> str | None:
    try:
        u = u.strip()
        if not u.endswith("/"): u += "/"
        if "/p/" not in u and "/reel/" not in u: return None
        return u
    except:
        return None

def only_digits(text: str) -> int | None:
    if not text: return None
    s = re.sub(r"[^\d]", "", text)
    return int(s) if s else None

def get_meta(html: str, prop: str, attr="property") -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    m = soup.find("meta", attrs={attr: prop})
    return m.get("content") if m and m.get("content") else None

def download_image(url: str, dest: pathlib.Path):
    if dest.exists():
        print(f"[DEBUG] File exists, skip: {dest}")
        return
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT_REQ) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(8192):
                if chunk: f.write(chunk)

def upgrade_cdn_url(u: str) -> str:
    """
    Usuwa przycięcia/rozmiary z URL-a cdninstagram/fbcdn:
    - segmenty ścieżki: /sNNNxMMM/, /pNNNxMMM/, /c0.0.0.0a/
    - w parametrze stp=: c...a_ / _sNNNxMMM / _pNNNxMMM
    Zostawia np. dst-jpg_e35(_tt6).
    """
    try:
        p = urlparse(u)
        path = p.path
        # path-level crops
        path = re.sub(r"/s\d+x\d+/", "/", path)
        path = re.sub(r"/p\d+x\d+/", "/", path)
        path = re.sub(r"/c\d+(?:\.\d+){3}a?/", "/", path)

        q = dict(parse_qsl(p.query, keep_blank_values=True))
        if "stp" in q and isinstance(q["stp"], str):
            stp = q["stp"]
            # usuń leading/inner 'c###.##.###.###a'
            stp = re.sub(r"(^|_)c\d+(?:\.\d+){3}a?(?=_|$)", "", stp)
            # usuń _sNNNxMMM i _pNNNxMMM (croppy)
            stp = re.sub(r"_s\d+x\d+\b", "", stp)
            stp = re.sub(r"_p\d+x\d+\b", "", stp)
            # posprzątaj wielokrotne podkreślniki
            stp = re.sub(r"__+", "_", stp).strip("_")
            q["stp"] = stp

        new = p._replace(path=path, query=urlencode(q, doseq=True))
        return urlunparse(new)
    except Exception:
        return u

# ===== Selenium =====
def chrome_driver():
    opts = Options()
    #`1 opts.add_argument("--headless=new")   # włącz jeśli chcesz headless
    opts.add_argument("--incognito")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--window-size=1280,1600")
    opts.add_argument("--lang=pl-PL")
    opts.add_argument(f"user-agent={HEADERS['User-Agent']}")
    service = Service(ChromeDriverManager().install())
    drv = webdriver.Chrome(service=service, options=opts)
    drv.set_page_load_timeout(60)
    return drv


def maybe_accept_cookies(driver):
    texts = [
        "Zezwól na wszystkie pliki cookie", "Allow all",
        "Allow essential and optional cookies", "Akceptuj wszystkie", "Zezwól wszystko"
    ]
    try:
        for t in texts:
            btns = driver.find_elements(By.XPATH, f"//button[contains(., '{t}')]")
            if btns:
                btns[0].click()
                time.sleep(0.8)
                print("[DEBUG] Cookies accepted.")
                return
    except Exception as e:
        print("[DEBUG] Cookies modal not found:", e)

def maybe_login(driver):
    if not (IG_USER and IG_PASS): return
    driver.get("https://www.instagram.com/accounts/login/")
    maybe_accept_cookies(driver)
    try:
        WebDriverWait(driver, WAIT_SECS).until(EC.presence_of_element_located((By.NAME, "username")))
        driver.find_element(By.NAME, "username").send_keys(IG_USER)
        driver.find_element(By.NAME, "password").send_keys(IG_PASS)
        driver.find_element(By.XPATH, "//button[@type='submit']").click()
        WebDriverWait(driver, WAIT_SECS).until_not(EC.presence_of_element_located((By.NAME, "username")))
        time.sleep(1.2)
        print("[DEBUG] Logged in.")
    except Exception as e:
        print("⚠️  Logowanie nie powiodło się (jadę bez logowania):", e)

def maybe_close_login_modal(driver, wait_after_cookies=1.2):
    """
    Po cookies czeka chwilę, wykrywa modal logowania i klika X.
    Obsługuje SVG z <title>Zamknij/Close</title> lub aria-label.
    Gdy brak <button>, klika bezpośrednio SVG lub najbliższego klikalnego przodka.
    """
    time.sleep(wait_after_cookies)

    try:
        # czekaj aż modal w ogóle się pokaże
        WebDriverWait(driver, 6).until(
            EC.presence_of_element_located((By.XPATH, "//div[@role='dialog']"))
        )
        print("[DEBUG] Modal logowania wykryty.")

        # 1) Znajdź ikonę X jako SVG:
        svg_candidates = driver.find_elements(
            By.XPATH,
            "//div[@role='dialog']//*[name()='svg' and ("
            " @aria-label='Zamknij' or @aria-label='Close' or "
            " .//*[name()='title' and (normalize-space(text())='Zamknij' or normalize-space(text())='Close')]"
            ")]"
        )

        if not svg_candidates:
            print("[DEBUG] Nie znaleziono SVG X w modalu.")
            return

        svg = svg_candidates[0]

        # 2) Spróbuj znaleźć najbliższego przodka, który wygląda na klikalny
        clickable = None
        for xp in [
            "./ancestor::*[@role='button'][1]",
            "./ancestor::*[@tabindex][1]",
            "./ancestor::*[self::button][1]",
            "./ancestor::*[contains(@class,'x')][1]"  # bardzo luźny fallback
        ]:
            try:
                el = svg.find_element(By.XPATH, xp)
                if el:
                    clickable = el
                    break
            except:
                pass

        target = clickable or svg  # jeśli brak przodka, klikamy SVG bezpośrednio

        # przewiń do elementu i kliknij JS-em (pewniej w headless)
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", target)
        time.sleep(0.15)
        driver.execute_script("arguments[0].click();", target)
        time.sleep(0.6)
        print("[DEBUG] Kliknięto X (modal zamknięty).")

    except TimeoutException:
        print("[DEBUG] Modal logowania się nie pojawił.")
    except Exception as e:
        try:
            # diagnostyka: pokaż mały fragment HTML znalezionego SVG (jeśli jest)
            outer = driver.execute_script(
                "var n=document.querySelector('div[role=dialog] svg'); return n? n.outerHTML.slice(0,200):'';"
            )
            print("[DEBUG] Błąd przy zamykaniu modala:", e, "| SVG snippet:", outer)
        except:
            print("[DEBUG] Błąd przy zamykaniu modala:", e)






# ===== Ekstrakcje =====
def extract_counts(driver):
    """like_count z linku /liked_by/, comments_count z '…komentarze'/'comments'."""
    like_count = None
    comments_count = None
    try:
        el_like = WebDriverWait(driver, WAIT_SECS).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, 'a[href$="/liked_by/"] span, a[href$="/liked_by/"]'))
        )
        like_count = only_digits(el_like.text.strip())
    except: pass
    try:
        links = driver.find_elements(By.XPATH, "//a[contains(., 'komentarz') or contains(., 'comments')]")
        for a in links:
            m = re.search(r"(\d[\d\s.,]*)", a.text)
            if m:
                comments_count = only_digits(m.group(1)); break
    except: pass
    return like_count or 0, comments_count or 0

def wake_up_lazyloader(driver, steps=8, px=300, delay=0.12):
    """Delikatnie przewija stronę (pion) i wewnętrzne scrolle (poziom), żeby IG zainicjował lazy-load."""
    # pion
    for _ in range(steps):
        driver.execute_script(f"window.scrollBy(0,{px});")
        time.sleep(delay)
    for _ in range(steps // 2):
        driver.execute_script(f"window.scrollBy(0,{-px});")
        time.sleep(delay)
    driver.execute_script("window.scrollTo(0,0);")
    time.sleep(0.2)

    # poziome tracki/karuzele w poście (Reactowa lista)
    try:
        driver.execute_script("""
          const els = Array.from(document.querySelectorAll('[role="list"], [role="group"], ul, div'))
            .filter(e => e.scrollWidth > e.clientWidth + 20);
          els.forEach(e => { e.scrollLeft = e.scrollWidth; });
        """)
        time.sleep(0.2)
        driver.execute_script("""
          const els = Array.from(document.querySelectorAll('[role="list"], [role="group"], ul, div'))
            .filter(e => e.scrollWidth > e.clientWidth + 20);
          els.forEach(e => { e.scrollLeft = 0; });
        """)
        time.sleep(0.2)
    except:
        pass

    # zasygnalizuj relayout
    try:
        driver.execute_script("window.dispatchEvent(new Event('resize'));")
    except:
        pass

def find_best_image_anywhere(driver):
    """Największy <img> w całym dokumencie (fallback)."""
    imgs = driver.execute_script("""
        const isHttp = u => !!u && (u.startsWith('http://') || u.startsWith('https://'));
        const list = Array.from(document.images || []);
        return list.map(img => ({
            alt: img.alt || '',
            src: img.getAttribute('src') || '',
            currentSrc: img.currentSrc || '',
            w: img.naturalWidth || 0,
            h: img.naturalHeight || 0
        })).filter(o => (o.w>0 && o.h>0) && (isHttp(o.src) || isHttp(o.currentSrc)));
    """) or []
    if not imgs:
        print("[DEBUG] No images in document.")
        return None
    imgs.sort(key=lambda o: (o.get('w',0)*o.get('h',0), o.get('w',0)), reverse=True)
    top = imgs[0]
    print(f"[DEBUG] BIG IMG anywhere: {top.get('w')}x{top.get('h')} → {top.get('currentSrc') or top.get('src')}")
    return top

def wait_for_photo_shared_by_src(driver, total_timeout=6.0, interval=0.25):
    """
    Czeka aż pojawi się IMG z ALT zawierającym 'Photo shared by' / 'Zdjęcie udostępnione przez'
    w całym dokumencie. Gdy nie ma – zwraca największy dostępny IMG (fallback).
    """
    tries = max(1, int(total_timeout / interval))
    last_any = None
    for i in range(tries):
        imgs = driver.execute_script("""
            const list = Array.from(document.images || []);
            return list.map(img => ({
                alt: img.alt || '',
                src: img.getAttribute('src') || '',
                currentSrc: img.currentSrc || '',
                w: img.naturalWidth || 0,
                h: img.naturalHeight || 0
            }));
        """) or []
        print(f"[DEBUG] scan {i+1}/{tries}: document has {len(imgs)} <img>")

        cand = [im for im in imgs if ('photo shared by' in (im.get('alt','').lower()))
                                  or ('zdjęcie udostępnione przez' in (im.get('alt','').lower()))]
        if cand:
            cand.sort(key=lambda o: (o.get('w',0)*o.get('h',0), o.get('w',0)), reverse=True)
            c = cand[0]
            print(f"[DEBUG] MATCH alt={c.get('alt')!r} {c.get('w')}x{c.get('h')}")
            return c

        any_top = find_best_image_anywhere(driver)
        if any_top:
            last_any = any_top

        time.sleep(interval)

    if last_any:
        return last_any
    print("[DEBUG] No usable IMG after polling.")
    return None



# ===== Scraping pojedynczego posta =====
def scrape_single_url(u: str) -> dict | None:
    driver = chrome_driver()
    try:
        print("• scrapuję:", u)
        return scrape_post(driver, u)
    except Exception as e:
        print("  ⚠️  błąd:", e)
        return None
    finally:
        driver.quit()


def scrape_post(driver, url: str) -> dict | None:
    driver.get(url)
    maybe_accept_cookies(driver)
    maybe_close_login_modal(driver)

    try:
        WebDriverWait(driver, WAIT_SECS).until(
            EC.presence_of_element_located((By.TAG_NAME, "article"))
        )
        time.sleep(0.6)
    except:
        pass

    # klucz – obudź lazy loader (pion + poziom)
    wake_up_lazyloader(driver, steps=10, px=350, delay=0.12)

    chosen = wait_for_photo_shared_by_src(driver, total_timeout=6.0, interval=0.25)
    full_img = None
    if chosen:
        full_img = chosen.get("currentSrc") or chosen.get("src") or None
        print(f"[DEBUG] Using IMG URL: {full_img}")

    # --- B) reels/video fallback
    if not full_img:
        try:
            poster = driver.execute_script(
                "var v=document.querySelector('article video');"
                "return v ? (v.poster || v.currentSrc || '') : '';"
            )
            if poster:
                print(f"[DEBUG] VIDEO poster: {poster}")
                full_img = poster
        except:
            pass

    # --- C) meta og/twitter fallback
    if not full_img:
        html = driver.page_source
        meta_img = get_meta(html, "og:image") or get_meta(html, "twitter:image", "name")
        print(f"[DEBUG] Fallback meta og/twitter image={meta_img}")
        full_img = meta_img

    if not full_img:
        print(f"⚠️  brak obrazu: {url}")
        return None

    # --- D) poprawa URL
    better_img = upgrade_cdn_url(full_img)
    if better_img != full_img:
        print(f"[DEBUG] Upgraded CDN URL: {better_img}")

    # --- E) liczby
    likes, comments = extract_counts(driver)

    # --- F) zapis
    ASSETS.mkdir(parents=True, exist_ok=True)
    fname_base = urlparse(url).path.strip("/").replace("/", "_")
    ext = ".png" if ".png" in (better_img or full_img).lower() else ".jpg"
    out = ASSETS / f"{fname_base}{ext}"

    try:
        print(f"[DEBUG] Downloading from: {better_img}")
        download_image(better_img, out)
    except Exception as e:
        print(f"[DEBUG] Better URL failed ({e}), trying original: {full_img}")
        try:
            download_image(full_img, out)
        except Exception as e2:
            print("⚠️  problem z pobieraniem obrazka:", e2)
            return None

    return {
        "url": url,
        "img": f"assets/ig/{out.name}",
        "likes": likes,
        "comments": comments
    }


# ===== Budowa statycznej strony =====
def build_static(posts: list[dict]):
    styles = f"""/* ==== IG gallery (pełny kadr + sztywne kafelki) ==== */
:root {{ --gap:16px; --radius:14px; --shadow:0 6px 24px rgba(0,0,0,.12); }}
.igx-wrap {{ max-width:1120px; margin:0 auto; padding:16px; font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif; }}
.igx-head {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; }}
.igx-title {{ margin:0; font-size: clamp(1.2rem,1rem + 1vw,1.8rem); }}
.igx-link {{ opacity:.8; font-size:.95rem; text-decoration:none; }}
.igx-link:hover {{ text-decoration:underline; }}

/* Karuzela */
.igx-carousel {{ position:relative; overflow:hidden; }}
.igx-track {{
  display:grid; grid-auto-flow:column; grid-auto-columns: clamp(240px, 28vw, 360px);
  gap:var(--gap); overflow-x:auto; scroll-snap-type:x mandatory; padding-bottom:10px; scroll-behavior:smooth;
}}
.igx-item {{
  scroll-snap-align:start; position:relative; border-radius:var(--radius); overflow:hidden;
  background:#111; box-shadow:var(--shadow); transform:translateZ(0); transition:transform .25s ease, box-shadow .25s ease;
}}
.igx-item:hover {{ transform:scale(1.03); box-shadow:0 10px 32px rgba(0,0,0,.18); }}

.igx-frame {{ width:100%; aspect-ratio:1/1; display:grid; place-items:center; background:#000; }}
.igx-img {{ width:100%; height:100%; object-fit:contain; object-position:center center; display:block; }}

.igx-overlay {{
  position:absolute; inset:0; display:flex; align-items:center; justify-content:center; gap:18px;
  background:rgba(0,0,0,0); color:#fff; opacity:0; transition:opacity .25s ease, background .25s ease;
}}
.igx-item:hover .igx-overlay {{ opacity:1; background:rgba(0,0,0,.35); }}
.igx-badge {{ display:flex; align-items:center; gap:8px; font-weight:600; }}
.igx-btn {{ appearance:none; border:0; padding:10px 14px; border-radius:999px; background:#fff; color:#111; font-weight:600; cursor:pointer; text-decoration:none; }}
.igx-btn:hover {{ filter:brightness(.95); }}

/* Strzałki + kropki */
.igx-nav {{ position:absolute; inset:0; pointer-events:none; }}
.igx-nav button {{ pointer-events:auto; position:absolute; top:50%; transform:translateY(-50%); background:rgba(0,0,0,.5); color:#fff; border:0; width:40px; height:40px; border-radius:50%; cursor:pointer; }}
.igx-prev{{left:8px;}} .igx-next{{right:8px;}}
.igx-nav button:hover{{ background:rgba(0,0,0,.7); }}
.igx-dots{{ display:flex; gap:6px; justify-content:center; margin-top:10px; }}
.igx-dot{{ width:8px; height:8px; border-radius:50%; background:#ccc; }} .igx-dot.is-active{{ background:#333; }}

@media (max-width: 600px){{ .igx-track{{ grid-auto-columns: clamp(260px, 70vw, 340px); }} }}
"""
    app_js = f"""/* ==== runtime (autoplay + dots) ==== */
(function(){{
  const track = document.querySelector('.igx-track');
  const dotsWrap = document.querySelector('.igx-dots');
  const prevBtn = document.querySelector('.igx-prev');
  const nextBtn = document.querySelector('.igx-next');
  if (!track) return;
  const cards = [...track.children];

  cards.forEach((_, i) => {{
    const d = document.createElement('div');
    d.className = 'igx-dot' + (i===0?' is-active':'');
    d.addEventListener('click', () => cards[i].scrollIntoView({{behavior:'smooth', inline:'start'}}));
    dotsWrap.appendChild(d);
  }});
  function updateDots(){{
    const cardW = cards[0].clientWidth + parseInt(getComputedStyle(track).gap);
    const idx = Math.round(track.scrollLeft / cardW);
    [...dotsWrap.children].forEach((el,i)=>el.classList.toggle('is-active', i===idx));
  }}
  track.addEventListener('scroll', () => requestAnimationFrame(updateDots));
  function move(dir){{ const cardW = cards[0].clientWidth + parseInt(getComputedStyle(track).gap); track.scrollBy({{ left: dir * cardW, behavior:'smooth' }}); }}
  prevBtn.addEventListener('click', () => move(-1));
  nextBtn.addEventListener('click', () => move( 1));
  let timer = setInterval(() => move(1), {AUTOPLAY_MS});
  track.addEventListener('pointerdown', () => clearInterval(timer));
}})();
"""

    items_html = []
    for p in posts:
        items_html.append(f"""
      <article class="igx-item">
        <div class="igx-frame">
          <img class="igx-img" src="{p['img']}" alt="Instagram post" loading="lazy" decoding="async">
          <div class="igx-overlay">
            <div class="igx-badge" aria-label="Polubienia">❤️ {p['likes']}</div>
            <div class="igx-badge" aria-label="Komentarze">💬 {p['comments']}</div>
            <a class="igx-btn" href="{p['url']}" target="_blank" rel="noopener">Obejrzyj na Instagramie</a>
          </div>
        </div>
      </article>""")

    index = f"""<!doctype html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Galeria IG (scraper)</title>
  <link rel="stylesheet" href="styles.css">
  <meta name="description" content="Statyczna galeria postów z Instagrama">
</head>
<body>
  <main class="igx-wrap">
    <header class="igx-head">
      <h1 class="igx-title">Najnowsze na Instagramie</h1>
      <a class="igx-link" href="https://www.instagram.com/kawjorek" target="_blank" rel="noopener">@kawjorek →</a>
    </header>
    <section class="igx-carousel" aria-label="Karuzela postów">
      <div class="igx-track">
{''.join(items_html) if items_html else '        <p>Brak postów do wyświetlenia.</p>'}
      </div>
      <div class="igx-nav">
        <button class="igx-prev" aria-label="Poprzedni">‹</button>
        <button class="igx-next" aria-label="Następny">›</button>
      </div>
      <div class="igx-dots" aria-hidden="true"></div>
    </section>
  </main>
  <script src="app.js"></script>
</body>
</html>
"""

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "styles.css").write_text(styles, encoding="utf-8")
    (OUT_DIR / "app.js").write_text(app_js, encoding="utf-8")
    (OUT_DIR / "index.html").write_text(index, encoding="utf-8")
    (OUT_DIR / "posts.json").write_text(json.dumps(posts, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ zapisano do {OUT_DIR.resolve()}")

# ===== Main =====
def main():
    urls = json.loads(pathlib.Path(INPUT_JSON).read_text(encoding="utf-8"))
    urls = [u for u in (norm_url(u) for u in urls) if u]
    if not urls:
        sys.exit("Brak poprawnych URL-i w posts.json")

    results = []
    for u in urls:
        data = scrape_single_url(u)   # << świeża sesja Chrome dla każdego posta
        if data:
            results.append(data)
        time.sleep(0.6)               # delikatny throttling między uruchomieniami

    if not results:
        sys.exit("Nie udało się zebrać żadnych danych.")

    build_static(results)
    print("✅ Gotowe! Otwórz plik:", OUT_DIR / "index.html")



if __name__ == "__main__":
    main()
