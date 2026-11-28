import asyncio
import html
import io
import json
import logging
import os
import re
import secrets
import string
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import motor.motor_asyncio
from docx import Document
from docx.oxml.ns import qn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field

app = FastAPI(title="PixelRoot Digital API")
logger = logging.getLogger(__name__)

# Base directory setup for reliable path resolution on Windows/Linux
BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"
BLOGS_DIR = FRONTEND_DIR / "assets" / "blogs"
DATA_FILE = FRONTEND_DIR / "data.json"

MAX_DOCX_BYTES = 8 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_DOCX_ENTRIES = 2000
BLOG_UPLOAD_PASSWORD = os.getenv("BLOG_UPLOAD_PASSWORD", "")
_blog_write_lock = asyncio.Lock()

# Enable CORS for frontend integration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# MongoDB Connection
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
client = motor.motor_asyncio.AsyncIOMotorClient(MONGO_URI)
db = client.pixelroot_db
applications_collection = db.applications
leads_collection = db.leads
visitors_collection = db.visitors

# Mount static directories safely
css_dir = FRONTEND_DIR / "css"
js_dir = FRONTEND_DIR / "js"
assets_dir = FRONTEND_DIR / "assets"

if css_dir.exists():
    app.mount("/css", StaticFiles(directory=str(css_dir)), name="css")
if js_dir.exists():
    app.mount("/js", StaticFiles(directory=str(js_dir)), name="js")
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

class ApplicationSchema(BaseModel):
    name: str
    email: EmailStr
    biz: str
    service: str
    rev: str
    budget: str
    msg: str

class LeadSchema(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    business: str = Field(min_length=1, max_length=160)
    email: EmailStr
    phone: str = Field(pattern=r"^\+?(?:[0-9][ -]?){9,12}[0-9]$", max_length=26)
    location: str = Field(min_length=1, max_length=160)
    budget: str = Field(min_length=1, max_length=40)
    notes: str = Field(default="", max_length=5000)

def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if slug:
        return slug[:80].strip("-")
    return f"post-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"


def _plain_paragraph_text(paragraph) -> str:
    return "".join(node.text or "" for node in paragraph._p.iter(qn("w:t"))).strip()


def _run_text(run) -> str:
    parts = []
    for node in run.iter():
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif node.tag == qn("w:br"):
            parts.append("\n")
        elif node.tag == qn("w:tab"):
            parts.append("\t")
    return "".join(parts)


def _run_flag(run, tag: str) -> bool:
    rpr = run.find(qn("w:rPr"))
    if rpr is None:
        return False
    node = rpr.find(qn(tag))
    if node is None:
        return False
    return node.get(qn("w:val")) not in ("0", "false", "off")


def _run_html(run) -> str:
    text = _run_text(run)
    if not text:
        return ""
    rendered = html.escape(text).replace("\n", "<br>").replace("\t", "&emsp;")
    if _run_flag(run, "w:b"):
        rendered = f"<strong>{rendered}</strong>"
    if _run_flag(run, "w:i"):
        rendered = f"<em>{rendered}</em>"
    return rendered


def _paragraph_html(paragraph) -> str:
    parts = []
    for child in paragraph._p.iterchildren():
        if child.tag == qn("w:r"):
            parts.append(_run_html(child))
        elif child.tag == qn("w:hyperlink"):
            href = None
            rel_id = child.get(qn("r:id"))
            if rel_id:
                try:
                    rel = paragraph.part.rels[rel_id]
                except KeyError:
                    rel = None
                if rel is not None and rel.is_external:
                    target = rel.target_ref
                    if target.startswith(("https://", "http://", "mailto:")):
                        href = target
            inner = "".join(_run_html(run) for run in child.iter(qn("w:r")))
            if not inner:
                inner = html.escape(
                    "".join(node.text or "" for node in child.iter(qn("w:t")))
                )
            if href:
                parts.append(
                    f'<a href="{html.escape(href, quote=True)}" '
                    f'rel="noopener noreferrer">{inner}</a>'
                )
            else:
                parts.append(inner)
    return "".join(parts)


def extract_docx(file_bytes: bytes, provided_title: str = "") -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as archive:
            names = archive.namelist()
            if "word/document.xml" not in names:
                raise ValueError("This file is not a valid Word .docx document.")
            if len(names) > MAX_DOCX_ENTRIES:
                raise ValueError("The document contains too many internal parts.")
            if sum(item.file_size for item in archive.infolist()) > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ValueError("The document is too large when unpacked.")
    except zipfile.BadZipFile as exc:
        raise ValueError("This file is not a valid Word .docx document.") from exc

    try:
        document = Document(io.BytesIO(file_bytes))
    except Exception as exc:
        raise ValueError("This file is not a valid Word .docx document.") from exc

    blocks = []
    plain_parts = []
    list_kind = None
    list_items = []
    title = ""

    def flush_list():
        nonlocal list_kind, list_items
        if list_kind:
            items = "".join(f"<li>{item}</li>" for item in list_items)
            blocks.append(f"<{list_kind}>{items}</{list_kind}>")
        list_kind = None
        list_items = []

    for index, paragraph in enumerate(document.paragraphs):
        plain = _plain_paragraph_text(paragraph)
        if not plain:
            continue

        style = (paragraph.style.name or "").lower()

        if index == 0 and style in ("title", "heading 1"):
            if not provided_title:
                title = plain
                continue
            if plain.lower() == provided_title.strip().lower():
                continue

        if style == "title" or style.startswith("heading"):
            flush_list()
            level = 2
            match = re.search(r"(\d+)", style)
            if match:
                level = min(4, max(2, int(match.group(1)) + 1))
            blocks.append(f"<h{level}>{_paragraph_html(paragraph)}</h{level}>")
        elif style.startswith("list bullet"):
            if list_kind != "ul":
                flush_list()
                list_kind = "ul"
            list_items.append(_paragraph_html(paragraph))
        elif style.startswith("list number"):
            if list_kind != "ol":
                flush_list()
                list_kind = "ol"
            list_items.append(_paragraph_html(paragraph))
        elif style in ("quote", "intense quote"):
            flush_list()
            blocks.append(f"<blockquote>{_paragraph_html(paragraph)}</blockquote>")
        else:
            flush_list()
            blocks.append(f"<p>{_paragraph_html(paragraph)}</p>")
        plain_parts.append(plain)

    flush_list()

    if not blocks:
        raise ValueError("The document does not contain any readable text.")

    full_text = " ".join(plain_parts).strip()
    word_count = len(re.findall(r"\b[\w'-]+\b", full_text))
    read_minutes = max(1, round(word_count / 200))
    excerpt = full_text[:180].rsplit(" ", 1)[0].strip()
    if len(full_text) > len(excerpt):
        excerpt = f"{excerpt}…"

    return {
        "title": title,
        "body_html": "\n".join(blocks),
        "read_minutes": read_minutes,
        "excerpt": excerpt,
    }


def load_contact_config() -> dict:
    config = {}
    path = FRONTEND_DIR / "contact.txt"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            trimmed = line.strip()
            if trimmed and not trimmed.startswith("#") and "=" in trimmed:
                key, value = trimmed.split("=", 1)
                config[key.strip()] = value.strip()
    return config


ARTICLE_TEMPLATE = string.Template("""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>$title | PixelRoot Digital</title>
  <meta name="description" content="$excerpt">
  <link rel="canonical" href="$canonical">
  <meta property="og:title" content="$title">
  <meta property="og:description" content="$excerpt">
  <meta property="og:type" content="article">
  <meta property="og:url" content="$canonical">

  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/css/styles.css">

  <script type="application/ld+json">
$jsonld
  </script>
</head>
<body class="bg-[var(--bg)] text-[var(--text)] transition-colors duration-200">

  <header class="sticky top-0 z-50 backdrop-blur-md bg-[var(--bg)]/80 border-b border-[var(--border)] py-4 px-6 sm:px-10 lg:px-16">
    <div class="w-full max-w-[1600px] mx-auto flex items-center justify-between">
      <a href="/" class="flex items-center gap-3.5 group">
        <img src="/assets/images/logo.jpeg" alt="PixelRoot Logo" class="w-12 h-12 md:w-14 md:h-14 rounded-2xl object-cover border-2 border-[var(--border)] shadow-lg shadow-[var(--accent)]/20 transition-transform group-hover:scale-105" />
        <div class="flex items-baseline gap-2">
          <span class="serif text-2xl md:text-3xl font-black tracking-tight text-[var(--text)]">PixelRoot</span>
          <span class="text-[10px] md:text-xs font-black px-2 py-0.5 rounded-md bg-[var(--accent)] text-white tracking-widest uppercase">DIGITAL</span>
        </div>
      </a>
      <nav class="hidden lg:flex items-center space-x-10">
        <a href="/services" class="text-sm font-semibold hover:text-[var(--accent)] transition-colors">Services</a>
        <a href="/about" class="text-sm font-semibold hover:text-[var(--accent)] transition-colors">About</a>
        <a href="/blogs" class="text-sm font-semibold text-[var(--accent)] transition-colors">Blogs</a>
        <a href="/contact" class="text-sm font-semibold hover:text-[var(--accent)] transition-colors">Contact Us</a>
      </nav>
      <div class="flex items-center gap-4">
        <a href="/contact" class="btn btn-primary hidden sm:inline-flex text-sm py-2.5 px-5">Request a Proposal</a>
        <div class="theme-dropdown relative">
          <button id="themeToggleBtn" class="btn btn-line !p-2.5 rounded-full" aria-label="Toggle theme">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>
          </button>
          <div id="themeMenu" class="theme-menu">
            <button class="theme-option" data-value="light">☀️ Light</button>
            <button class="theme-option" data-value="dark">🌙 Dark</button>
            <button class="theme-option" data-value="system">💻 System</button>
          </div>
        </div>
      </div>
    </div>
  </header>

  <main class="py-12 md:py-20 px-6 sm:px-10 lg:px-16 w-full">
    <article class="w-full max-w-4xl mx-auto space-y-10">
      <header class="space-y-4">
        <div class="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[var(--surface-2)] border border-[var(--border)]">
          <span class="w-1.5 h-1.5 rounded-full bg-[var(--accent)]"></span>
          <span class="text-[11px] font-bold tracking-widest uppercase text-[var(--accent)]">$category</span>
        </div>
        <h1 class="serif text-3xl sm:text-4xl md:text-5xl font-black tracking-tight text-[var(--text)] leading-tight">
          $title
        </h1>
        <div class="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs text-[var(--muted)] pt-2 border-b border-[var(--border)] pb-6">
          <span>Published by <strong class="text-[var(--text)]">$author</strong></span>
          <span aria-hidden="true">•</span>
          <time datetime="$date_iso">$display_date</time>
          <span aria-hidden="true">•</span>
          <span>$read_time</span>
        </div>
      </header>

      <div class="space-y-6 text-sm md:text-base leading-relaxed text-[var(--muted)]">
$body
      </div>

      <div class="p-8 sm:p-10 rounded-3xl bg-[var(--surface)] border border-[var(--border)] text-center space-y-4">
        <span class="text-xs font-bold uppercase tracking-wider text-[var(--accent)]">Next step</span>
        <h2 class="serif text-2xl sm:text-3xl font-extrabold text-[var(--text)]">Want this kind of visibility for your business?</h2>
        <p class="text-xs sm:text-sm text-[var(--muted)] max-w-xl mx-auto">
          We audit your site, fix what blocks search and AI engines, and publish content built to be found.
        </p>
        <div class="pt-3 flex flex-wrap justify-center gap-4">
          <a href="/contact" class="btn btn-primary text-xs font-bold py-3 px-6">Request a proposal</a>
          <a href="/blogs" class="btn btn-line text-xs font-bold py-3 px-6">Back to all articles</a>
        </div>
      </div>
    </article>
  </main>

  <footer class="border-t border-[var(--border)] bg-[var(--surface)] py-12 px-6 sm:px-10 lg:px-16 mt-20">
    <div class="w-full max-w-[1600px] mx-auto grid grid-cols-1 md:grid-cols-4 gap-8">
      <div>
        <div class="flex items-center gap-3">
          <img src="/assets/images/logo.jpeg" alt="PixelRoot Logo" class="w-10 h-10 rounded-xl object-cover border border-[var(--border)]">
          <span class="serif text-2xl font-black">PixelRoot</span>
        </div>
        <p class="text-xs text-[var(--muted)] mt-3 leading-relaxed">Building digital foundations rooted in search performance, custom web engineering, and brand strategy.</p>
      </div>
      <div class="space-y-3">
        <p class="text-xs font-bold uppercase tracking-wider text-[var(--accent)]">Pages</p>
        <ul class="text-xs space-y-2 text-[var(--muted)]">
          <li><a href="/services" class="hover:text-[var(--accent)] transition-colors">Services</a></li>
          <li><a href="/about" class="hover:text-[var(--accent)] transition-colors">About Us</a></li>
          <li><a href="/blogs" class="hover:text-[var(--accent)] transition-colors">Blogs</a></li>
          <li><a href="/contact" class="hover:text-[var(--accent)] transition-colors">Contact Us</a></li>
          <li><a href="/upload" class="hover:text-[var(--accent)] transition-colors">Publish a post</a></li>
        </ul>
      </div>
      <div class="space-y-3">
        <p class="text-xs font-bold uppercase tracking-wider text-[var(--text)]">Solutions</p>
        <ul class="text-xs space-y-2 text-[var(--muted)]">
          <li>Technical SEO Audits</li>
          <li>Generative Engine Optimization (GEO)</li>
          <li>Custom Web Architecture</li>
          <li>Meta &amp; Google Ads</li>
        </ul>
      </div>
      <div class="space-y-3">
        <p class="text-xs font-bold uppercase tracking-wider text-[var(--text)]">Get in Touch</p>
        <ul class="text-xs space-y-2 text-[var(--muted)]">
          <li><a href="mailto:$email" class="hover:text-[var(--accent)] transition-colors">$email</a></li>
          <li><a href="tel:$phone_digits" class="hover:text-[var(--accent)] transition-colors">$phone</a></li>
          <li>$location</li>
        </ul>
      </div>
    </div>
    <div class="w-full max-w-[1600px] mx-auto mt-10 pt-6 border-t border-[var(--border)] flex flex-col sm:flex-row items-center justify-between text-xs text-[var(--muted)] gap-4">
      <p>© $year PixelRoot Digital. All rights reserved.</p>
      <p>Engineered for High-Velocity Search &amp; Discovery</p>
    </div>
  </footer>

  <script src="/js/app.js"></script>
</body>
</html>
""")


def render_article_html(
    *,
    title: str,
    category: str,
    author: str,
    date_iso: str,
    display_date: str,
    read_time: str,
    body_html: str,
    excerpt: str,
    canonical: str,
    contact: dict,
) -> str:
    email = contact.get("email") or "hello@pixelroot.in"
    phone = contact.get("phone") or "+91 98765 43210"
    location = contact.get("location") or "Chennai, Tamil Nadu, India"
    phone_digits = re.sub(r"[^\d+]", "", phone)
    year = datetime.now(timezone.utc).year

    jsonld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "BlogPosting",
            "headline": title,
            "description": excerpt,
            "datePublished": date_iso,
            "dateModified": date_iso,
            "author": {
                "@type": "Organization",
                "name": author,
                "url": "https://pixelroot.in",
            },
            "publisher": {
                "@type": "Organization",
                "name": "PixelRoot Digital",
                "logo": {
                    "@type": "ImageObject",
                    "url": "https://pixelroot.in/assets/images/logo.jpeg",
                },
            },
            "mainEntityOfPage": {
                "@type": "WebPage",
                "@id": canonical,
            },
        },
        indent=2,
        ensure_ascii=False,
    )

    return ARTICLE_TEMPLATE.substitute(
        title=html.escape(title),
        category=html.escape(category),
        author=html.escape(author),
        excerpt=html.escape(excerpt),
        canonical=html.escape(canonical, quote=True),
        date_iso=html.escape(date_iso, quote=True),
        display_date=html.escape(display_date),
        read_time=html.escape(read_time),
        body=body_html,
        jsonld=jsonld,
        email=html.escape(email),
        phone=html.escape(phone),
        phone_digits=html.escape(phone_digits),
        location=html.escape(location),
        year=year,
    )


@app.post("/api/apply")
async def submit_application(data: ApplicationSchema):
    try:
        application_data = data.dict()
        application_data["created_at"] = datetime.utcnow()
        result = await applications_collection.insert_one(application_data)
        return {
            "status": "success",
            "message": "Application submitted successfully",
            "id": str(result.inserted_id)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/lead")
async def submit_lead(data: LeadSchema):
    lead_data = data.model_dump()
    lead_data["created_at"] = datetime.utcnow()
    try:
        result = await leads_collection.insert_one(lead_data)
        return {
            "status": "success",
            "message": "Proposal request submitted successfully",
            "id": str(result.inserted_id)
        }
    except Exception as exc:
        logger.exception("Failed to store proposal request")
        raise HTTPException(
            status_code=500,
            detail="Unable to submit proposal request."
        ) from exc

@app.post("/api/blogs/upload")
async def upload_blog(
    file: UploadFile = File(...),
    title: str = Form(""),
    category: str = Form("Insights"),
    author: str = Form("PixelRoot Insights"),
    excerpt: str = Form(""),
    password: str = Form(""),
):
    if BLOG_UPLOAD_PASSWORD and not secrets.compare_digest(password, BLOG_UPLOAD_PASSWORD):
        raise HTTPException(status_code=401, detail="Incorrect upload password.")

    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".docx"):
        raise HTTPException(
            status_code=415,
            detail="Only Word .docx files are supported.",
        )

    contents = await file.read(MAX_DOCX_BYTES + 1)
    if len(contents) > MAX_DOCX_BYTES:
        raise HTTPException(
            status_code=413,
            detail="The document is larger than 8 MB.",
        )
    if not contents.startswith(b"PK\x03\x04"):
        raise HTTPException(
            status_code=415,
            detail="This file is not a valid .docx document.",
        )

    try:
        extracted = extract_docx(contents, provided_title=title.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    final_title = title.strip() or extracted["title"]
    if not final_title:
        raise HTTPException(
            status_code=422,
            detail="Add a title, or start the document with a Heading 1.",
        )

    final_category = category.strip() or "Insights"
    final_author = author.strip() or "PixelRoot Insights"
    final_excerpt = excerpt.strip() or extracted["excerpt"]
    read_time = f'{extracted["read_minutes"]} min read'
    now = datetime.now(timezone.utc)

    async with _blog_write_lock:
        BLOGS_DIR.mkdir(parents=True, exist_ok=True)

        base_slug = slugify(final_title)
        candidate = BLOGS_DIR / f"{base_slug}.html"
        suffix = 2
        while candidate.exists():
            candidate = BLOGS_DIR / f"{base_slug}-{suffix}.html"
            suffix += 1
        slug = candidate.stem
        canonical = f"https://pixelroot.in/assets/blogs/{slug}.html"

        page = render_article_html(
            title=final_title,
            category=final_category,
            author=final_author,
            date_iso=now.isoformat(timespec="seconds"),
            display_date=now.strftime("%d %B %Y"),
            read_time=read_time,
            body_html=extracted["body_html"],
            excerpt=final_excerpt,
            canonical=canonical,
            contact=load_contact_config(),
        )

        temp_page = candidate.with_name(candidate.name + ".tmp")
        temp_page.write_text(page, encoding="utf-8")
        os.replace(temp_page, candidate)

        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}

        blogs = data.get("blogs")
        if not isinstance(blogs, list):
            blogs = []

        blogs.insert(
            0,
            {
                "title": final_title,
                "company": final_author,
                "category": final_category,
                "excerpt": final_excerpt,
                "readTime": read_time,
                "url": f"/assets/blogs/{slug}.html",
                "date": now.strftime("%Y-%m-%d"),
            },
        )
        data["blogs"] = blogs

        temp_data = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
        temp_data.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temp_data, DATA_FILE)

    return {
        "status": "success",
        "title": final_title,
        "url": f"/assets/blogs/{slug}.html",
        "category": final_category,
        "readTime": read_time,
    }


# Link map for route resolution
LINK_ROUTER = {
    "why choose pixel root": "/about",
    "explore our services": "/services",
    "about pixel root": "/about",
    "contact us": "/contact",
    "our website development process": "/services",
    "our linkedin solutions": "/services",
    "our content marketing solutions": "/blogs",
    "our social media services": "/services",
}

@app.get("/api/faqs")
async def get_faqs_from_text():
    faq_path = FRONTEND_DIR / "assets" / "faq.txt"
    if not faq_path.exists():
        return JSONResponse(content=[], status_code=200)

    try:
        content = faq_path.read_text(encoding="utf-8")
        blocks = [block.strip() for block in re.split(r"\n\s*\n", content) if block.strip()]

        parsed_faqs = []
        for block in blocks:
            lines = [line.strip() for line in block.split("\n") if line.strip()]
            if not lines:
                continue

            question = lines[0]
            answer_lines = []
            link_text = None
            link_url = None

            for line in lines[1:]:
                if re.match(r"^internal link:", line, re.IGNORECASE):
                    raw_link = re.sub(
                        r"^internal link:\s*",
                        "",
                        line,
                        flags=re.IGNORECASE,
                    ).strip()
                    clean_text = re.sub(r"\s*\(.*?\)\s*$", "", raw_link).strip()
                    link_text = clean_text

                    lookup_key = clean_text.replace("→", "").strip().lower()
                    link_url = LINK_ROUTER.get(lookup_key, "/contact")
                else:
                    answer_lines.append(line)

            parsed_faqs.append({
                "question": question,
                "answer": " ".join(answer_lines),
                "linkText": link_text,
                "linkUrl": link_url,
            })

        return JSONResponse(
            content=parsed_faqs,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to parse faq.txt: {exc}",
        ) from exc

async def track_visit():
    try:
        await visitors_collection.insert_one({
            "visited_at": datetime.utcnow()
        })
    except Exception as e:
        logger.warning("Visitor tracking skipped: %s", e)

# Serve data.json reliably
@app.get("/data.json")
async def serve_data():
    file_path = FRONTEND_DIR / "data.json"
    if file_path.exists():
        return FileResponse(
            file_path,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
    raise HTTPException(status_code=404, detail="data.json not found")

# Serve contact.txt with UTF-8 decoding fallback
@app.get("/contact.txt", response_class=PlainTextResponse)
async def serve_contact_text():
    file_path = FRONTEND_DIR / "contact.txt"
    if file_path.exists():
        return file_path.read_text(encoding="utf-8")
    return "email=hello@pixelroot.in\nphone=+91 98765 43210\nlocation=Chennai / Ambattur, Tamil Nadu, India"

@app.get("/robots.txt", response_class=PlainTextResponse)
async def serve_robots():
    return "User-agent: *\nAllow: /\n\nSitemap: https://pixelroot.in/sitemap.xml\n"


@app.get("/sitemap.xml")
async def serve_sitemap():
    base_url = "https://pixelroot.in"
    urls = [
        f"{base_url}/",
        f"{base_url}/services",
        f"{base_url}/about",
        f"{base_url}/blogs",
        f"{base_url}/contact",
    ]
    data_path = FRONTEND_DIR / "data.json"
    if data_path.exists():
        try:
            data = json.loads(data_path.read_text(encoding="utf-8"))
            for blog in data.get("blogs", []):
                blog_url = blog.get("url", "")
                if isinstance(blog_url, str) and blog_url.startswith("/"):
                    urls.append(f"{base_url}{blog_url}")
        except Exception:
            pass

    url_entries = "\n".join(
        f"  <url><loc>{html.escape(u)}</loc></url>" for u in dict.fromkeys(urls)
    )
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{url_entries}\n"
        "</urlset>\n"
    )
    return Response(content=xml_body, media_type="application/xml")


@app.get("/")
@app.get("/index.html")
async def serve_home():
    await track_visit()
    return FileResponse(FRONTEND_DIR / "index.html")

@app.get("/services")
async def serve_services_page():
    services_path = FRONTEND_DIR / "services.html"
    if not services_path.exists():
        logger.error("services.html NOT found at path: %s", services_path)
        raise HTTPException(
            status_code=404,
            detail=f"services.html was not found at '{services_path}'. Check if it was saved inside the frontend folder."
        )
    return FileResponse(services_path)

@app.get("/about")
async def serve_about_page():
    return FileResponse(FRONTEND_DIR / "about.html")

@app.get("/blogs")
async def serve_blogs_page():
    return FileResponse(FRONTEND_DIR / "blogs.html")

@app.get("/contact")
async def serve_contact_page():
    return FileResponse(FRONTEND_DIR / "contact.html")

@app.get("/upload")
async def serve_upload_page():
    upload_path = FRONTEND_DIR / "upload.html"
    if not upload_path.exists():
        raise HTTPException(status_code=404, detail="upload.html not found")
    return FileResponse(upload_path)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)