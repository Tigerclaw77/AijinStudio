# AijinStudio/proxy/server.py
from __future__ import annotations

import os, hashlib, re, time, json, shutil
from pathlib import Path
from functools import lru_cache
from typing import List, Optional, Literal
from math import gcd
from zipfile import ZipFile, ZIP_DEFLATED
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from PIL import Image

# ---------- Paths ----------
HERE = Path(__file__).resolve().parent
COMFY_ROOT = (HERE.parent / "ComfyUI").resolve()
OUTPUT_ROOT = (COMFY_ROOT / "output").resolve()

CACHE_DIR = (HERE / ".cache" / "thumbs").resolve(); CACHE_DIR.mkdir(parents=True, exist_ok=True)
APPROVED_DIR = (OUTPUT_ROOT / "_approved").resolve();  APPROVED_DIR.mkdir(parents=True, exist_ok=True)
TRASH_DIR    = (OUTPUT_ROOT / "_trash").resolve();     TRASH_DIR.mkdir(parents=True, exist_ok=True)
COLLECTIONS_DIR = (OUTPUT_ROOT / "_collections").resolve(); COLLECTIONS_DIR.mkdir(parents=True, exist_ok=True)

# Exports live outside ComfyUI so they’re easy to find/deliver
EXPORTS_DIR = (HERE.parent / "exports").resolve(); EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

# ---------- App ----------
app = FastAPI(title="AijinStudio ComfyUI Proxy", version="1.5.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

# Serve UI and exported files
UI_DIR = (HERE.parent / "ui").resolve()
if UI_DIR.exists():
    app.mount("/viewer", StaticFiles(directory=str(UI_DIR), html=True), name="viewer")
app.mount("/exports", StaticFiles(directory=str(EXPORTS_DIR), html=False), name="exports")

@app.get("/favicon.ico", include_in_schema=False)
def favicon(): return Response(status_code=204)

# ---------- Helpers ----------
def is_image(p: Path) -> bool:
    return p.is_file() and p.suffix.lower() in IMG_EXTS

def rel_to_output(p: Path) -> str:
    rp = p.resolve()
    try:
        rr = rp.relative_to(OUTPUT_ROOT)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid path")
    return rr.as_posix()

def sanitize_collection(name: str) -> str:
    n = name.strip().lower().replace(" ", "-")
    n = re.sub(r"[^a-z0-9\-_]", "", n)
    if not n:
        raise HTTPException(status_code=400, detail="Bad collection name")
    return n

def iter_active_files() -> list[Path]:
    files = []
    if OUTPUT_ROOT.exists():
        for p in OUTPUT_ROOT.rglob("*"):
            if not is_image(p):
                continue
            rel = p.resolve().relative_to(OUTPUT_ROOT)
            # Hide any folder that starts with "_" from Active view
            if any(part.startswith("_") for part in rel.parts):
                continue
            files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files

def iter_dir_files(root: Path) -> list[Path]:
    files = []
    if root.exists():
        for p in root.rglob("*"):
            if is_image(p):
                files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files

# --- AR helpers ---
AR_TOL = 0.02
def _ratio(w:int, h:int) -> float: return w / h if h else 0
def _near(a:float, b:float, t:float=AR_TOL) -> bool: return abs(a-b) <= t*max(b, 1e-9)

@lru_cache(maxsize=4096)
def get_size(relpath: str):
    p = (OUTPUT_ROOT / relpath).resolve()
    with Image.open(p) as im:
        return im.width, im.height

def classify_ar(w:int, h:int) -> str:
    if w == 0 or h == 0: return "unknown"
    if _near(_ratio(w,h), 1.0): return "square"
    return "landscape" if w > h else "portrait"

def ratio_label(w:int, h:int) -> str:
    if w == 0 or h == 0: return ""
    g = gcd(w, h); a, b = w//g, h//g
    common = [(1,1),(4,5),(3,4),(2,3),(9,16),(16,9),(3,2),(5,4)]
    r = _ratio(w,h)
    for x,y in common:
        if _near(r, x/y) or _near(1/r, x/y):
            return f"{x}:{y}" if w>=h else f"{y}:{x}"
    return f"{a}:{b}"

def ar_matches(w:int,h:int, ar: Optional[str], min_ar: Optional[float], max_ar: Optional[float]) -> bool:
    if w==0 or h==0: return False
    r = _ratio(w,h)
    if ar:
        key = ar.lower()
        if key in ("portrait","tall"): return r < 1
        if key == "landscape": return r > 1
        try:
            target = (lambda k: float(k.split(":")[0])/float(k.split(":")[1]))(key) if ":" in key else float(key)
        except:
            return False
        return _near(r, target)
    if min_ar is not None and r < min_ar: return False
    if max_ar is not None and r > max_ar: return False
    return True

# ---------- Models ----------
class ImageItem(BaseModel):
    path: str
    url: str
    thumb: str
    mtime: float
    size: int
    width: int
    height: int
    aspect: str
    ar_label: str

class ImagesResponse(BaseModel):
    count: int
    items: List[ImageItem]

class CollectionsResponse(BaseModel):
    collections: List[dict]  # {name, count}

# ---------- Routes: core ----------
@app.get("/health")
def health():
    return {"status":"ok","root":str(OUTPUT_ROOT)}

@app.get("/collections", response_model=CollectionsResponse)
def list_collections():
    cols = []
    if COLLECTIONS_DIR.exists():
        for d in sorted([d for d in COLLECTIONS_DIR.iterdir() if d.is_dir()], key=lambda x: x.name):
            # recursive count (so subfolders are reflected)
            cnt = sum(1 for p in d.rglob("*") if is_image(p))
            cols.append({"name": d.name, "count": cnt})
    return {"collections": cols}

# ---- Collections metadata (optional) ----
class CollectionMetaBody(BaseModel):
    name: str
    meta: dict

@app.post("/collections/meta")
def write_collection_meta(body: CollectionMetaBody):
    col = sanitize_collection(body.name)
    d = (COLLECTIONS_DIR / col).resolve()
    if not d.exists():
        raise HTTPException(status_code=404, detail="Collection not found")
    (d / ".aijin.json").write_text(json.dumps(body.meta, indent=2), encoding="utf-8")
    return {"ok": True}

class CreateCollectionBody(BaseModel):
    name: str

@app.post("/collections")
def create_collection(body: CreateCollectionBody):
    name = sanitize_collection(body.name)
    target = (COLLECTIONS_DIR / name).resolve()
    target.mkdir(parents=True, exist_ok=True)
    return {"created": name}

@app.get("/images", response_model=ImagesResponse)
def images(
    limit: int = Query(200, ge=1, le=2000),
    ar: Optional[str] = Query(None),
    min_ar: Optional[float] = Query(None),
    max_ar: Optional[float] = Query(None),
    scope: Literal["active","approved","trash","collection"] = Query("active"),
    collection: Optional[str] = Query(None, description="required when scope=collection"),
):
    # Pick files by scope
    if scope == "active":
        paths = iter_active_files()
    elif scope == "approved":
        paths = iter_dir_files(APPROVED_DIR)
    elif scope == "trash":
        paths = iter_dir_files(TRASH_DIR)
    elif scope == "collection":
        if not collection:
            return ImagesResponse(count=0, items=[])
        col_dir = (COLLECTIONS_DIR / sanitize_collection(collection)).resolve()
        paths = iter_dir_files(col_dir)
    else:
        paths = []

    items: List[ImageItem] = []
    for p in paths:
        rel = rel_to_output(p)
        try:
            w,h = get_size(rel)
        except Exception:
            continue
        if not ar_matches(w,h, ar, min_ar, max_ar):
            continue
        st = p.stat()
        items.append(ImageItem(
            path=rel,
            url=f"/file/{rel}",
            thumb=f"/thumb/{rel}",
            mtime=st.st_mtime,
            size=st.st_size,
            width=w, height=h,
            aspect=classify_ar(w,h),
            ar_label=ratio_label(w,h),
        ))
        if len(items) >= limit:
            break
    return ImagesResponse(count=len(items), items=items)

@app.get("/file/{relpath:path}")
def file(relpath: str):
    full = (OUTPUT_ROOT / relpath).resolve()
    if not full.exists() or not is_image(full):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(str(full))

@app.get("/thumb/{relpath:path}")
def thumb(relpath: str, max_edge: int = 512):
    src = (OUTPUT_ROOT / relpath).resolve()
    if not src.exists() or not is_image(src):
        raise HTTPException(status_code=404, detail="Not found")
    key = hashlib.sha1((str(src)+f"@{max_edge}").encode()).hexdigest()+".webp"
    out = CACHE_DIR / key
    if out.exists():
        return FileResponse(str(out), media_type="image/webp")
    with Image.open(src) as im:
        im.thumbnail((max_edge,max_edge))
        im.save(out, "WEBP", quality=85)
    return FileResponse(str(out), media_type="image/webp")

# ----- Moves -----
class MoveBody(BaseModel):
    paths: List[str]           # relative to OUTPUT_ROOT
    target: Literal["approved","trash","active","collection"]
    collection_name: Optional[str] = None   # required if target=="collection"

def unique_dest(base: Path, name: str) -> Path:
    out = base / name
    stem, ext = out.stem, out.suffix
    i = 1
    while out.exists():
        out = base / f"{stem}-{i}{ext}"
        i += 1
    return out

@app.post("/move")
def move(body: MoveBody):
    if body.target == "collection":
        col = sanitize_collection(body.collection_name or "")
        dest_root = (COLLECTIONS_DIR / col).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
    elif body.target == "approved":
        dest_root = APPROVED_DIR
    elif body.target == "trash":
        dest_root = TRASH_DIR
    elif body.target == "active":
        dest_root = OUTPUT_ROOT
    else:
        raise HTTPException(status_code=400, detail="Bad target")

    moved = []
    for rel in body.paths:
        src = (OUTPUT_ROOT / rel).resolve()
        if not src.exists() or not src.is_file():
            continue
        out = unique_dest(dest_root, src.name)
        src.replace(out)
        moved.append(rel)

    return {"count": len(moved), "moved": moved, "target": body.target}

# ----- Copy -----
class CopyBody(BaseModel):
    paths: List[str]
    target: Literal["active","approved","collection"]
    collection_name: Optional[str] = None

@app.post("/copy")
def copy_files(body: CopyBody):
    if body.target == "collection":
        col = sanitize_collection(body.collection_name or "")
        dest_root = (COLLECTIONS_DIR / col).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
    elif body.target == "approved":
        dest_root = APPROVED_DIR
    elif body.target == "active":
        dest_root = OUTPUT_ROOT
    else:
        raise HTTPException(status_code=400, detail="Bad target")

    copied = []
    for rel in body.paths:
        src = (OUTPUT_ROOT / rel).resolve()
        if not src.exists() or not src.is_file():
            continue
        out = unique_dest(dest_root, src.name)
        shutil.copy2(src, out)
        copied.append(rel)
    return {"count": len(copied), "target": body.target}

# ----- Export & Purge -----
class ExportBody(BaseModel):
    scope: Literal["approved","collection","trash"] = "approved"
    collection_name: Optional[str] = None  # required if scope=collection
    label: Optional[str] = None
    remove_after: bool = False             # clear the bin after export?

@app.post("/export")
def export_zip(body: ExportBody):
    # Source directory
    if body.scope == "approved":
        src_dir = APPROVED_DIR
        disp_name = "approved"
    elif body.scope == "trash":
        src_dir = TRASH_DIR
        disp_name = "trash"
    elif body.scope == "collection":
        col = sanitize_collection(body.collection_name or "")
        src_dir = (COLLECTIONS_DIR / col).resolve()
        if not src_dir.exists():
            raise HTTPException(status_code=400, detail="Collection missing")
        disp_name = f"collection-{col}"
    else:
        raise HTTPException(status_code=400, detail="Bad scope")

    files = [p for p in src_dir.rglob("*") if is_image(p)]
    if not files:
        raise HTTPException(status_code=400, detail="Nothing to export")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    label = body.label or f"{disp_name}-{stamp}"
    outdir = (EXPORTS_DIR / disp_name).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    zpath = outdir / f"{label}.zip"

    with ZipFile(zpath, "w", ZIP_DEFLATED) as z:
        for p in files:
            # keep any subfolder structure inside the zip
            arc = p.relative_to(src_dir).as_posix()
            z.write(p, arcname=arc)

    if body.remove_after:
        for p in files:
            try:
                p.unlink()
            except:
                pass

    # Served via /exports mount
    rel_url = f"/exports/{disp_name}/{zpath.name}"
    return {"url": rel_url, "count": len(files), "label": label}

class PurgeBody(BaseModel):
    scope: Literal["trash","approved","collection"] = "trash"
    collection_name: Optional[str] = None
    older_than_days: Optional[int] = None  # if None => purge all

@app.post("/purge")
def purge_bin(body: PurgeBody):
    if body.scope == "approved":
        root = APPROVED_DIR
    elif body.scope == "trash":
        root = TRASH_DIR
    elif body.scope == "collection":
        col = sanitize_collection(body.collection_name or "")
        root = (COLLECTIONS_DIR / col).resolve()
        if not root.exists():
            raise HTTPException(status_code=400, detail="Collection missing")
    else:
        raise HTTPException(status_code=400, detail="Bad scope")

    cutoff = None
    if body.older_than_days is not None:
        cutoff = time.time() - body.older_than_days * 86400

    deleted = 0
    for p in list(root.rglob("*")):
        if not (p.is_file() and is_image(p)):
            continue
        if cutoff and p.stat().st_mtime >= cutoff:
            continue
        try:
            p.unlink()
            deleted += 1
        except:
            pass
    return {"deleted": deleted, "scope": body.scope}

if __name__=="__main__":
    import uvicorn
    uvicorn.run(
        "proxy.server:app",
        host="127.0.0.1",
        port=int(os.getenv("PORT", "5173")),
        reload=True,
    )
