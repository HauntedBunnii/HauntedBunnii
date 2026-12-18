import base64
import hashlib
import http.client
import ipaddress
import socket
import tempfile
from io import BytesIO
from html.parser import HTMLParser
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BROKER = "https://hauntedbunnii-studio-publisher.lucovitchh.chatgpt.site"
AUDIENCE = "https://hauntedbunnii-private-editor.limberivy4.chatgpt.site/publish/github-actions"
SHA = re.compile(r"[a-f0-9]{40}\Z")
JOB = re.compile(r"[a-f0-9-]{36}\Z")
MAX_HTML = 10 * 1024 * 1024

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

client = urllib.request.build_opener(NoRedirect)

def request(url, headers=None, body=None, limit=16384):
    req = urllib.request.Request(url, data=body, headers={"User-Agent":"HauntedBunnii-Studio-Publisher/1.0 (GitHub Actions)", **(headers or {})})
    try:
        with client.open(req, timeout=42) as r:
            content = r.read(limit + 1)
            if len(content) > limit:
                raise RuntimeError("Studio response exceeded its allowed size")
            return r.status, content
    except urllib.error.HTTPError as error:
        body = error.read(1600).decode("utf-8", errors="ignore").lower()
        if error.code in (401, 403, 503):
            kind = error.headers.get("Content-Type", "").split(";")[0]
            challenge = error.headers.get("cf-mitigated", "").lower() == "challenge" or "just a moment" in body
            gate = "log in to access" in body or "sign in required" in body
            if not re.fullmatch(r"[a-z0-9/+.\-]{0,80}", kind):
                kind = "unknown"
            print(f"HTTP {error.code}; content type={kind or 'unknown'}; interactive challenge={challenge}; sign-in gate={gate}")
        return error.code, b""

def get_token():
    target = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    u = urllib.parse.urlsplit(target)
    if u.scheme != "https" or not u.hostname or not u.hostname.endswith(".actions.githubusercontent.com") or u.username or u.password:
        raise RuntimeError("Unexpected GitHub identity endpoint")
    query = urllib.parse.parse_qsl(u.query) + [("audience", AUDIENCE)]
    url = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(query), ""))
    code, raw = request(url, {"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    if code != 200:
        raise RuntimeError(f"GitHub identity service returned HTTP {code}")
    token = json.loads(raw)["value"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{30,12000}", token):
        raise RuntimeError("Invalid GitHub identity token")
    return token

def studio(token, path, payload=None, limit=16384):
    if path not in ("/health", "/job", "/file", "/result"):
        raise RuntimeError("Unexpected Studio route")
    head = {"Authorization": "Bearer " + token}
    if payload is not None:
        head["Content-Type"] = "application/json"
    return request(BROKER + path, head, None if payload is None else json.dumps(payload).encode(), limit)

def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()

def output(**data):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        for name, value in data.items():
            if "\n" in value or "\r" in value:
                raise RuntimeError("Invalid output")
            f.write(f"{name}={value}\n")

def check_html(data):
    contents = data.decode("utf-8")
    if not contents.lstrip().lower().startswith("<!doctype html") or not all(x in contents for x in ("</html>", 'id="streams"', 'id="hb-announcements"')):
        raise RuntimeError("The source is not the expected HauntedBunnii website")

def finish(token, job, state, commit=None):
    if not JOB.fullmatch(job) or (state == "published" and (not commit or not SHA.fullmatch(commit))):
        raise RuntimeError("Invalid Studio result")
    code, _ = studio(token, "/result", {"id": job, "state": state, "commit": commit})
    if code not in (200, 204):
        raise RuntimeError(f"Studio could not record the result (HTTP {code})")

ICON_FILES = {
    180: "hauntedbunnii-touch.png",
    192: "hauntedbunnii-icon-192.png",
    512: "hauntedbunnii-icon-512.png",
}
MAX_PROFILE = 10 * 1024 * 1024

class ProfileImage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, fields):
        attrs = dict(fields)
        if tag == "img" and "profile" in (attrs.get("class") or "").split():
            self.sources.append(attrs.get("src"))


def download_profile(url):
    for _ in range(4):
        u = urllib.parse.urlsplit(url)
        if (u.scheme != "https" or not u.hostname or u.username or u.password
                or u.port not in (None, 443) or not re.fullmatch(r"[A-Za-z0-9.-]+", u.hostname)):
            raise RuntimeError("The profile picture must use a public HTTPS image URL")
        addresses = {v[4][0] for v in socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
            raise RuntimeError("The profile picture URL must resolve to a public address")
        addr = sorted(addresses, key=lambda a: (":" in a, a))[0]
        connection = http.client.HTTPSConnection(u.hostname, timeout=8)
        connection._create_connection = lambda address, timeout=None, source_address=None: socket.create_connection(
            (addr, 443), timeout, source_address
        )
        try:
            path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
            connection.request("GET", path, headers={"User-Agent": "HauntedBunnii icon publisher"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urllib.parse.urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise RuntimeError("The profile picture URL did not return an image")
            data = response.read(MAX_PROFILE + 1)
            if len(data) > MAX_PROFILE:
                raise RuntimeError("The profile picture is larger than 10 MB")
            return data
        finally:
            connection.close()
    raise RuntimeError("The profile picture link redirected too many times")


def profile_bytes(root, src):
    if src.startswith("data:"):
        match = re.fullmatch(r"data:image/(?:png|jpeg|webp|gif);base64,([a-zA-Z0-9+/=]+)", src)
        if not match:
            raise RuntimeError("The uploaded profile picture has an unsupported format")
        data = base64.b64decode(match[1], validate=True)
    elif src.startswith("https://"):
        data = download_profile(src)
    else:
        u = urllib.parse.urlsplit(src)
        p = (root / urllib.parse.unquote(u.path)).resolve()
        if u.scheme or u.netloc or not p.is_relative_to(root.resolve()) or not p.is_file():
            raise RuntimeError("The site's profile picture was not found")
        if p.stat().st_size > MAX_PROFILE:
            raise RuntimeError("The profile picture is larger than 10 MB")
        data = p.read_bytes()
    if not data or len(data) > MAX_PROFILE:
        raise RuntimeError("The profile picture is empty or larger than 10 MB")
    return data


def profile_format(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise RuntimeError("The profile picture must be PNG, JPEG, WebP or GIF")


def sync_profile_icons(root):
    page = root / "index.html"
    html = page.read_text(encoding="utf-8")
    parser = ProfileImage()
    parser.feed(html)
    if len(parser.sources) != 1 or not parser.sources[0]:
        raise RuntimeError("Could not find exactly one website profile picture")
    source = profile_bytes(root, parser.sources[0])
    kind = profile_format(source)
    revision = hashlib.sha256(source).hexdigest()[:20]
    with tempfile.TemporaryDirectory(prefix="hb-image-") as deps:
        try:
            from PIL import Image, ImageOps
        except ImportError:
            clean_env = {"PATH": os.environ["PATH"], "HOME": deps, "PIP_CONFIG_FILE": os.devnull}
            subprocess.run(
                [sys.executable, "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
                 "--no-deps", "--only-binary=:all:", "--index-url", "https://pypi.org/simple",
                 "--target", deps, "Pillow==13.0.0"],
                check=True, timeout=60, env=clean_env
            )
            sys.path.insert(0, deps)
            from PIL import Image, ImageOps
        with Image.open(BytesIO(source), formats=[kind.upper()]) as image:
            if image.width > 8192 or image.height > 8192 or image.width * image.height > 24_000_000:
                raise RuntimeError("The profile picture is too large to resize")
            picture = ImageOps.exif_transpose(image).convert("RGBA")
            for size, name in ICON_FILES.items():
                icon = ImageOps.fit(picture, (size, size), method=Image.Resampling.LANCZOS)
                icon.info.clear()
                icon.save(root / name, format="PNG")
    manifest_path = root / "hauntedbunnii.webmanifest"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for icon in manifest["icons"]:
        original = icon["src"].split("?", 1)[0]
        if Path(original).name in ICON_FILES.values():
            icon["src"] = original + "?v=" + revision
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    touch = r'(\bhref="(?:\./)?hauntedbunnii-touch\.png)(?:\?[^"]*)?(")'
    updated, count = re.subn(touch, lambda m: m[1] + "?v=" + revision + m[2], html)
    if count != 1:
        raise RuntimeError("Could not find the home-screen icon in the website layout")
    page.write_text(updated, encoding="utf-8")
    print("Home-screen icons synced to the website profile picture.")


def package():
    root = Path("_studio_pages")
    root.mkdir()
    for name in subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0"):
        if not name:
            continue
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or any(x.startswith(".") for x in path.parts):
            continue
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Unexpected site file type")
        out = root / path
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, out)
    sync_profile_icons(root)

def prepare(token):
    code, body = studio(token, "/job")
    job_id = ""
    packaged = False
    if code == 200:
        data = json.loads(body)
        job_id, base, expected = (data[n] for n in ("id", "base", "result"))
        if not JOB.fullmatch(job_id) or not all(SHA.fullmatch(x) for x in (base, expected)):
            raise RuntimeError("Invalid Studio job")
        current = git("hash-object", "index.html")
        if current not in (base, expected):
            finish(token, job_id, "conflict")
            job_id = ""
        elif current != expected:
            code, html = studio(token, "/file", limit=MAX_HTML)
            if code != 200:
                raise RuntimeError(f"Could not get the approved page (HTTP {code})")
            check_html(html)
            Path("index.html").write_bytes(html)
            if git("hash-object", "index.html") != expected:
                raise RuntimeError("The downloaded page does not match the user's approved draft")
            package()
            packaged = True
            git("add", "--", "index.html")
            if git("diff", "--cached", "--name-only") != "index.html":
                raise RuntimeError("Refusing to commit any file other than index.html")
            git("-c", "user.name=HauntedBunnii Studio", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-m", "Publish approved HauntedBunnii Studio edit")
            git("push", "origin", "HEAD:refs/heads/main")
    elif code != 204:
        raise RuntimeError(f"Could not check Studio for a queued edit (HTTP {code})")
    publish = bool(job_id) or os.environ["GITHUB_EVENT_NAME"] in ("workflow_dispatch", "push")
    if publish and not packaged:
        check_html(Path("index.html").read_bytes())
        package()
    output(publish="true" if publish else "false", job_id=job_id, commit=git("rev-parse", "HEAD"))

if __name__ == "__main__":
    mode = sys.argv[1]
    token = get_token()
    if mode == "verify":
        code, result = studio(token, "/health")
        if code != 200 or json.loads(result).get("ready") is not True:
            raise RuntimeError(f"Studio bridge did not verify (HTTP {code})")
        check_html(Path("index.html").read_bytes())
        print("Studio bridge and current site verified. Nothing was published.")
    elif mode == "prepare":
        prepare(token)
    elif mode == "confirm":
        finish(token, os.environ["STUDIO_JOB_ID"], "published", os.environ["STUDIO_GIT_COMMIT"])
