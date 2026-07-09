# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "mcp[cli]>=1.2.0",
#     "httpx>=0.27",
# ]
# ///
"""same.energy MCP server — CLIP-based visual/vibe image search.

Reverse-engineered from the same.energy web app (no official API, no auth):
- GET  https://imageapi.same.energy/search?text=...&i=id1,id2&n=N  (NDJSON stream)
- GET  https://imageapi.same.energy/image_info?i=id1,id2
- GET  https://imageapi.same.energy/image?id=...                    (full-size file)
- PUT  https://imageapi.same.energy/upload?length=SIZE              (raw bytes -> sha1 id)
- CDN  https://blobcdn.same.energy/thumbnails/blobs/{prefix}/{sha1[:2]}/{sha1[2:4]}/{sha1}
"""

import json
import sys
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

API = "https://imageapi.same.energy"
CDN = "https://blobcdn.same.energy"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "same-energy"

mcp = FastMCP(
    "same-energy",
    instructions=(
        "same.energy visual search (CLIP-based — queries are semantic/vibe, not "
        "keyword: 'moody brutalist concrete at dusk' works better than 'building'). "
        "search() takes text and/or image ids; chain it: search -> pick ids -> "
        "search(image_ids=...) to walk the vibe space. search_by_local_image() "
        "finds images similar to a local file. Results include thumb/full URLs; "
        "use download_images() to save full-size files locally for viewing."
    ),
)


def _thumb_url(img: dict) -> str:
    sha1, prefix = img.get("sha1", ""), img.get("prefix")
    if prefix is None:
        return f"{API}/thumbnail?id={img.get('id')}"
    if prefix == "s6":
        return f"{CDN}/{prefix}/{sha1[:2]}/{sha1[2:4]}/{sha1}"
    return f"{CDN}/thumbnails/blobs/{prefix}/{sha1[:2]}/{sha1[2:4]}/{sha1}"


def _compact(img: dict) -> dict:
    meta = img.get("metadata") or {}
    out = {
        "id": img.get("id"),
        "size": f"{img.get('width')}x{img.get('height')}",
        "thumb": _thumb_url(img),
        "full": f"{API}/image?id={img.get('id')}",
    }
    for k in ("title", "caption", "source", "post_url", "original_url"):
        if meta.get(k):
            out[k] = meta[k]
    if meta.get("nsfw"):
        out["nsfw"] = True
    return out


async def _ndjson_final(client: httpx.AsyncClient, method: str, url: str, **kw) -> dict:
    """same.energy streams NDJSON progress lines; return the terminal payload."""
    r = await client.request(method, url, **kw)
    r.raise_for_status()
    last = None
    for line in r.text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("kind") == "error":
            raise RuntimeError(f"same.energy error: {obj.get('message')}")
        if obj.get("kind") in ("success", None) and "payload" in obj:
            last = obj["payload"]
    if last is None:
        raise RuntimeError(f"No success payload in response: {r.text[:300]}")
    return last


async def _search(text: str, image_ids: str, n: int, nsfw: bool) -> dict:
    params = []
    ids = ",".join(i.strip() for i in image_ids.split(",") if i.strip()) if image_ids else ""
    if ids:
        params.append(("i", ids))
    if text.strip():
        params.append(("text", text.strip()))
    if not params:
        return {"error": "Provide text and/or image_ids."}
    if nsfw:
        params.append(("nsfw", "1"))
    params.append(("n", str(n)))
    async with httpx.AsyncClient(timeout=60, headers=UA) as client:
        payload = await _ndjson_final(client, "GET", f"{API}/search", params=params)
    images = payload.get("images", [])
    return {"count": len(images), "images": [_compact(i) for i in images]}


@mcp.tool()
async def search(text: str = "", image_ids: str = "", n: int = 30, nsfw: bool = False) -> dict:
    """Search same.energy by vibe. text: semantic description (CLIP — describe
    mood/style/subject, e.g. 'grainy 35mm alpine hikers at golden hour').
    image_ids: comma-separated ids to find visually similar images (from earlier
    results or upload). Text and ids can be combined to steer similarity."""
    return await _search(text, image_ids, n, nsfw)


@mcp.tool()
async def search_by_local_image(file_path: str, text: str = "", n: int = 30, nsfw: bool = False) -> dict:
    """Upload a local image and find same.energy images that look like it.
    Optional text steers the similarity (e.g. 'but as architecture'). Returns
    the uploaded image's id (reusable in search) plus the matches."""
    fp = Path(file_path).expanduser()
    if not fp.exists():
        return {"error": f"File not found: {fp}"}
    data = fp.read_bytes()
    if len(data) > 20_000_000:
        return {"error": f"File too large ({len(data)} bytes) — resize below 20MB first."}
    async with httpx.AsyncClient(timeout=120, headers=UA) as client:
        payload = await _ndjson_final(
            client, "PUT", f"{API}/upload?length={len(data)}", content=data
        )
    uploaded_id = payload.get("id")
    if not uploaded_id:
        return {"error": f"Upload returned no id: {payload}"}
    result = await _search(text, uploaded_id, n, nsfw)
    result["uploaded_id"] = uploaded_id
    return result


@mcp.tool()
async def image_info(image_ids: str) -> dict:
    """Full metadata for specific image ids (comma-separated): dimensions,
    title/caption, source platform, post_url, original_url, tags."""
    ids = ",".join(i.strip() for i in image_ids.split(",") if i.strip())
    async with httpx.AsyncClient(timeout=30, headers=UA) as client:
        payload = await _ndjson_final(client, "GET", f"{API}/image_info", params={"i": ids})
    return {"images": payload.get("images", [])}


def _sniff_ext(head: bytes) -> str:
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"GIF8"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return ".img"


@mcp.tool()
async def download_images(image_ids: str, dest_dir: str = "", thumbnails: bool = False) -> dict:
    """Download full-size images (or thumbnails) for the given comma-separated
    ids. Default dest: ~/Downloads/same-energy/. Returns saved file paths —
    Read them to actually view the images."""
    ids = [i.strip() for i in image_ids.split(",") if i.strip()]
    if not ids:
        return {"error": "No image ids given."}
    dest = Path(dest_dir).expanduser() if dest_dir else DEFAULT_DOWNLOAD_DIR
    dest.mkdir(parents=True, exist_ok=True)
    saved, errors = [], []
    async with httpx.AsyncClient(timeout=120, headers=UA, follow_redirects=True) as client:
        infos = {}
        if thumbnails:
            try:
                payload = await _ndjson_final(
                    client, "GET", f"{API}/image_info", params={"i": ",".join(ids)}
                )
                infos = {img["id"]: img for img in payload.get("images", [])}
            except (httpx.HTTPError, RuntimeError):
                pass
        for iid in ids:
            url = _thumb_url(infos[iid]) if thumbnails and iid in infos else f"{API}/image?id={iid}"
            try:
                r = await client.get(url)
                r.raise_for_status()
            except httpx.HTTPError as e:
                errors.append({"id": iid, "error": str(e)})
                continue
            suffix = "-thumb" if thumbnails else ""
            target = dest / f"{iid}{suffix}{_sniff_ext(r.content[:16])}"
            target.write_bytes(r.content)
            saved.append({"id": iid, "path": str(target), "bytes": len(r.content)})
    out: dict = {"saved": saved}
    if errors:
        out["errors"] = errors
    return out


def _selftest() -> int:
    with httpx.Client(timeout=60, headers=UA) as client:
        r = client.get(f"{API}/search", params={"text": "misty forest road", "n": "3"})
        lines = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        final = [l for l in lines if l.get("kind") == "success"]
        if not final:
            print(f"FAIL: no success payload — {r.text[:200]}")
            return 1
        imgs = final[0]["payload"]["images"]
        print(f"text search: HTTP {r.status_code}, {len(imgs)} images, first id {imgs[0]['id']}")
        r2 = client.get(f"{API}/search", params={"i": imgs[0]["id"], "n": "2"})
        ok2 = any(json.loads(l).get("kind") == "success" for l in r2.text.splitlines() if l.strip())
        print(f"similarity search: HTTP {r2.status_code}, success={ok2}")
        t = client.get(_thumb_url(imgs[0]))
        print(f"thumbnail CDN: HTTP {t.status_code}, {len(t.content)} bytes")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    mcp.run()
