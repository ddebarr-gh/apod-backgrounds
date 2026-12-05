#!/usr/bin/env python3
"""Create NASA APOD backgrounds using Python 3.10+ and Pillow.

    uv run apod_backgrounds.py
    uv run apod_backgrounds.py --date 2026-12-03
    uv run apod_backgrounds.py --set-wallpaper
    uv run apod_backgrounds.py --update-zoom

Install ffmpeg for direct video frames and yt-dlp for supported embeds.
Import meeting-background.jpg as a custom background in either Zoom or Teams.
"""
# On macOS, install the optional video tools with `brew install ffmpeg yt-dlp`.
# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=10.1"]
# ///

import argparse
import fcntl
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

try:
    from PIL import Image, ImageCms, ImageEnhance, ImageFilter, ImageOps
except ImportError:
    raise SystemExit("Install Pillow, or run this script with uv run.") from None

BASIC = "https://science.nasa.gov/wp-json/wp/v2/apod-basic"
RSS = "https://science.nasa.gov/feed/apod-basic/"
ARCHIVE = "https://apod.nasa.gov/apod/"
WALLPAPER = (2880, 1864)
MEETING = (1920, 1080)
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm", ".m3u8", ".ogv"}
AGENT = "APODBackgrounds/1.0 (personal desktop backgrounds)"
NETWORK_ERRORS = (OSError, ValueError, HTTPException)
MEDIA_ERRORS = (*NETWORK_ERRORS, Image.DecompressionBombError,
                Image.DecompressionBombWarning, subprocess.SubprocessError)


@dataclass
class APOD:
    day: date
    title: str
    page: str
    credit: str
    videos: list[str]
    direct_videos: set[str]
    images: list[str]
    is_video: bool


class APODMarkup(HTMLParser):
    """Read the featured media and Open Graph image from NASA's Basic HTML."""

    def __init__(self, markup):
        super().__init__()
        self.images = []
        self.posters = []
        self.videos = []
        self.direct_videos = []
        self.center_count = 0
        self.in_first_center = False
        self.in_video = False
        self.feed(markup)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        src = attrs.get("src") or attrs.get("data-src") or ""
        href = attrs.get("href") or ""
        if tag == "center":
            self.center_count += 1
            self.in_first_center = self.center_count == 1
        if tag == "video":
            self.in_video = True

        if tag == "meta" and attrs.get("property") in {"og:image", "og:image:secure_url"}:
            self.posters.append(attrs.get("content"))

        if tag in {"video", "source"} and attrs.get("poster"):
            self.posters.append(attrs["poster"])
        if tag in {"iframe", "video", "embed"}:
            self.videos.append(src)
        if tag == "video":
            self.direct_videos.append(src)
        if tag == "source" and (
            self.in_video or (attrs.get("type") or "").startswith("video/")
            or extension(src) in VIDEO_EXT
        ):
            self.videos.append(src)
            self.direct_videos.append(src)
        if self.in_first_center:
            if tag == "img":
                self.images.append(src)
            if tag == "a" and extension(href) in IMAGE_EXT:
                self.images.append(href)
            if tag == "a" and extension(href) in VIDEO_EXT:
                self.videos.append(href)

    def handle_endtag(self, tag):
        if tag == "center":
            self.in_first_center = False
        if tag == "video":
            self.in_video = False


def extension(url):
    return Path(urlsplit(url).path).suffix.lower()


def web_urls(base, values):
    urls = {}
    for value in values:
        if isinstance(value, str) and value.strip():
            url = urljoin(base, unescape(value.strip()))
            parts = urlsplit(url)
            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username:
                urls[url] = None
    return list(urls)


def fetch(url, limit, *, attempts=2, referer=None):
    headers = {"User-Agent": AGENT}
    if referer:
        headers["Referer"] = referer
    for attempt in range(attempts):
        try:
            with urlopen(Request(url, headers=headers), timeout=10) as response:
                deadline = time.monotonic() + 20
                buffer = bytearray()
                while len(buffer) <= limit:
                    if time.monotonic() > deadline:
                        raise TimeoutError("response took too long")
                    chunk = response.read1(min(65536, limit + 1 - len(buffer)))
                    if not chunk:
                        return bytes(buffer)
                    buffer.extend(chunk)
                raise ValueError("response exceeded the download limit")
        except HTTPError as error:
            error.close()
            if error.code not in {408, 429, 500, 502, 503, 504} or attempt == attempts - 1:
                raise
        except (OSError, HTTPException):
            if attempt == attempts - 1:
                raise
        time.sleep(0.7)


def parse_entry(item):
    day = date.fromisoformat(item["date"])
    archive_page = urljoin(ARCHIVE, day.strftime("ap%y%m%d.html"))
    page = item.get("permalink") or archive_page
    markup = APODMarkup(item.get("basic_html") or "")
    media_type = (item.get("media_type") or "").lower()
    is_video = media_type in {"video", "iframe", "embed"}
    image_urls = [item.get("hdurl"), *markup.images, item.get("thumbnail_url"), *markup.posters]
    credit = item.get("credit") or item.get("copyright") or ""
    credit = " ".join(unescape(re.sub(r"<[^>]+>", " ", credit)).split())
    video_urls = web_urls(page, markup.videos)
    return APOD(day, unescape(item.get("title") or "Astronomy Picture of the Day"),
                page, credit, video_urls, set(web_urls(page, markup.direct_videos)),
                web_urls(page, image_urls),
                is_video or (media_type != "image" and bool(video_urls)))


def rss_items(requested):
    url = RSS
    if requested:
        url += "?" + urlencode({"year": requested.year, "month": requested.month})
    feed = ElementTree.fromstring(fetch(url, 6_000_000))
    for item in feed.findall("./channel/item"):
        fields = {tag.tag.rsplit("}", 1)[-1]: tag.text for tag in item}
        try:
            published = parsedate_to_datetime(fields["pubDate"])
            day = published.astimezone(ZoneInfo("America/New_York")).date()
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if not requested or day == requested:
            yield {"date": day.isoformat(), "title": fields.get("title"),
                   "permalink": fields.get("link"), "hdurl": fields.get("hdurl"),
                   "credit": fields.get("credit"), "copyright": fields.get("copyright"),
                   "basic_html": fields.get("encoded") or fields.get("description")}


def entries(requested):
    route = f"/{requested:%y%m%d}" if requested else "?per_page=7"
    try:
        payload = json.loads(fetch(BASIC + route, 6_000_000))
        items = payload if isinstance(payload, list) else [payload]
    except NETWORK_ERRORS as error:
        logging.warning("NASA Science feed unavailable (%s).", error)
        items = []
    if parsed := usable_entries(items, requested):
        return parsed
    try:
        return usable_entries(rss_items(requested), requested)
    except (*NETWORK_ERRORS, ElementTree.ParseError) as error:
        logging.warning("NASA Science RSS unavailable (%s).", error)
        return []


def usable_entries(items, requested):
    parsed = []
    for item in items:
        try:
            entry = parse_entry(item)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if (not requested or entry.day == requested) and (entry.images or entry.videos):
            parsed.append(entry)
    return sorted(parsed, key=lambda entry: entry.day, reverse=True)[:7]


def decode_image(data):
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as original:
            if min(original.size) < 144:
                raise ValueError("image is too small")
            image = ImageOps.exif_transpose(original)
    if "A" in image.getbands() or "transparency" in image.info:
        foreground = image.convert("RGBA")
        background = Image.new("RGBA", image.size, (0, 0, 0, 255))
        image = Image.alpha_composite(background, foreground).convert("RGB")
    profile = image.info.get("icc_profile")
    if profile:
        try:
            return ImageCms.profileToProfile(
                image, io.BytesIO(profile), ImageCms.createProfile("sRGB"), outputMode="RGB"
            )
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    return image.convert("RGB")


def download_image(url, page):
    return decode_image(fetch(url, 64_000_000, referer=page))


def youtube_id(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    segments = parts.path.strip("/").split("/")
    candidate = ""
    if host == "youtu.be":
        candidate = segments[0]
    elif host in {"youtube.com", "m.youtube.com", "youtube-nocookie.com"}:
        if segments[0] == "watch":
            candidate = parse_qs(parts.query).get("v", [""])[0]
        elif len(segments) > 1 and segments[0] in {"embed", "shorts", "live", "v"}:
            candidate = segments[1]
    return candidate if re.fullmatch(r"[\w-]{11}", candidate, re.ASCII) else ""


def video_input(url, page, direct):
    headers = {"Referer": page, "User-Agent": AGENT}
    if direct or extension(url) in VIDEO_EXT:
        return url, None, headers
    if not shutil.which("yt-dlp"):
        raise ValueError("yt-dlp is unavailable for the embedded video")
    if code := youtube_id(url):
        url = f"https://www.youtube.com/watch?v={code}"
    response = subprocess.run(
        ["yt-dlp", "--ignore-config", "--no-playlist", "--no-warnings",
         "--socket-timeout", "8", "--extractor-retries", "1",
         "--referer", page, "--dump-single-json", "-f",
         "bv[protocol=https][height<=1440]/b[protocol=https][height<=1440]",
         "--", url],
        capture_output=True, check=True, timeout=35,
    )
    info = json.loads(response.stdout)
    urls = web_urls(url, [info.get("url")])
    if not urls:
        raise ValueError("the player did not provide a readable video stream")
    headers.update(info.get("http_headers") or {})
    return urls[0], info.get("duration"), headers


def frame_from_video(url, page, direct):
    if not shutil.which("ffmpeg"):
        raise ValueError("ffmpeg is unavailable for frame extraction")
    stream, duration, headers = video_input(url, page, direct)
    header_text = "".join(
        f"{name}: {value}\r\n" for name, value in headers.items()
        if name.lower() in {"accept", "accept-language", "origin", "referer", "user-agent"}
        and "\r" not in value and "\n" not in value
    )
    network = ["-rw_timeout", "8000000", "-headers", header_text,
               "-protocol_whitelist", "http,https,tcp,tls,crypto"]
    if not duration and shutil.which("ffprobe"):
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", *network, "-show_entries", "format=duration",
                 "-of", "csv=p=0", stream],
                capture_output=True, check=True, timeout=12,
            )
            duration = float(result.stdout.strip())
        except (ValueError, subprocess.SubprocessError):
            pass
    if isinstance(duration, (float, int)) and math.isfinite(duration) and duration > 0:
        timestamps = (duration * 0.40, duration * 0.15, 0)
    else:
        timestamps = (5, 0)
    for seconds in timestamps:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *network,
             "-ss", f"{seconds:.3f}", "-i", stream, "-map", "0:v:0", "-an",
             "-vf", "scale='min(2560,iw)':-2,thumbnail=12",
             "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"],
            capture_output=True, timeout=22,
        )
        if result.returncode or not result.stdout:
            continue
        frame = decode_image(result.stdout)
        low, high = frame.convert("L").getextrema()
        if high - low > 14:
            return frame
    raise ValueError("the video did not yield a usable still")


def video_posters(url):
    if code := youtube_id(url):
        return [
            f"https://i.ytimg.com/vi/{code}/maxresdefault.jpg",
            f"https://i.ytimg.com/vi/{code}/hqdefault.jpg",
        ]
    host = urlsplit(url).hostname
    if host in {"vimeo.com", "www.vimeo.com", "player.vimeo.com"}:
        endpoint = "https://vimeo.com/api/oembed.json?" + urlencode({"url": url})
        try:
            thumbnail = json.loads(fetch(endpoint, 250_000)).get("thumbnail_url")
            return web_urls(url, [thumbnail])
        except (*NETWORK_ERRORS, AttributeError):
            pass
    return []


def media(entry):
    if entry.is_video:
        for url in entry.videos[:3]:
            try:
                return frame_from_video(url, entry.page, url in entry.direct_videos), "video frame", url
            except MEDIA_ERRORS as error:
                # Extractor errors can contain expiring stream URLs.
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                logging.info("Frame extraction unavailable for %s (%s).", entry.day, reason)
        posters = [image for url in entry.videos[:3] for image in video_posters(url)]
        candidates = list(dict.fromkeys([*posters, *entry.images]))
        kind = "video thumbnail"
    else:
        candidates = entry.images
        kind = "image"
    for url in candidates[:8]:
        try:
            return download_image(url, entry.page), kind, url
        except MEDIA_ERRORS as error:
            logging.info("APOD image unavailable from %s (%s).",
                         urlsplit(url).hostname, type(error).__name__)
    raise ValueError(f"No usable media for the {entry.day} APOD.")


def composition(image, size):
    # Limit the crop on square or tall APODs. Use the source itself to fill the edges.
    ratio = (image.width / image.height) / (size[0] / size[1])
    if min(ratio, 1 / ratio) >= 0.82:
        return ImageOps.fit(image, size, Image.Resampling.LANCZOS)
    small = ImageOps.fit(image, (480, round(480 * size[1] / size[0])),
                         Image.Resampling.LANCZOS)
    backdrop = ImageEnhance.Brightness(small.filter(ImageFilter.GaussianBlur(18))).enhance(0.52)
    backdrop = backdrop.resize(size, Image.Resampling.BICUBIC)
    foreground = ImageOps.contain(image, size, Image.Resampling.LANCZOS)
    backdrop.paste(foreground, ((size[0] - foreground.width) // 2,
                                (size[1] - foreground.height) // 2))
    return backdrop


def cached(folder, wallpaper_size):
    try:
        metadata = json.loads((folder / "source.json").read_text(encoding="utf-8"))
        if metadata.get("wallpaper_size") != list(wallpaper_size):
            return None
        for filename in ("wallpaper.jpg", "meeting-background.jpg"):
            digest = hashlib.sha256((folder / filename).read_bytes()).hexdigest()
            if digest != metadata["sha256"].get(filename):
                return None
        return metadata
    except (OSError, KeyError, ValueError, AttributeError):
        return None


def render(folder, entry, wallpaper_size):
    image, kind, source = media(entry)
    metadata = {"date": entry.day.isoformat(), "title": entry.title, "credit": entry.credit,
                "apod_url": entry.page, "source_url": source, "media_used": kind,
                "wallpaper_size": list(wallpaper_size), "sha256": {}}
    with tempfile.TemporaryDirectory(prefix=".apod-", dir=folder.parent) as temp:
        staging = Path(temp)
        for filename, size in (("wallpaper.jpg", wallpaper_size), ("meeting-background.jpg", MEETING)):
            output = staging / filename
            composition(image, size).save(output, quality=94, optimize=True, subsampling=0)
            metadata["sha256"][filename] = hashlib.sha256(output.read_bytes()).hexdigest()
        (staging / "source.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8")
        if folder.exists():
            # Publish metadata last so the cache detects an interrupted update.
            for filename in ("wallpaper.jpg", "meeting-background.jpg", "source.json"):
                (staging / filename).replace(folder / filename)
        else:
            staging.rename(folder)
    return metadata


def make_backgrounds(root, requested, wallpaper_size, refresh=False):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".apod.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if requested and not refresh:
            existing = root / requested.isoformat()
            if metadata := cached(existing, wallpaper_size):
                return existing, metadata
        for entry in entries(requested):
            folder = root / entry.day.isoformat()
            previous = cached(folder, wallpaper_size)
            if previous and not refresh:
                return folder, previous
            try:
                return folder, render(folder, entry, wallpaper_size)
            except ValueError as error:
                logging.warning("%s", error)
                if previous:
                    return folder, previous
        if requested:
            folder = root / requested.isoformat()
            if metadata := cached(folder, wallpaper_size):
                return folder, metadata
        else:
            for folder in sorted(root.iterdir(), reverse=True):
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", folder.name):
                    if metadata := cached(folder, wallpaper_size):
                        logging.warning("Using cached APOD from %s.", folder.name)
                        return folder, metadata
    raise ValueError("No usable APOD was found. Check your connection or try another date.")


def set_wallpaper(path):
    if os.sys.platform != "darwin":
        raise ValueError("--set-wallpaper requires macOS")
    path = path.resolve(strict=True)
    # A new path prevents macOS from reusing a cached rendition after a refresh.
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    desktop_image = path.with_name(f".macos-wallpaper-{digest}.jpg")
    if not desktop_image.exists():
        with tempfile.TemporaryDirectory(prefix=".apod-wallpaper-", dir=path.parent) as temp:
            staged = Path(temp) / desktop_image.name
            shutil.copyfile(path, staged)
            staged.replace(desktop_image)

    # AppKit can report the selected URL while macOS still displays the old image.
    script = """
on run argv
    set imagePath to item 1 of argv
    tell application "System Events"
        set displayCount to count of desktops
        if displayCount is 0 then error "No active desktop"
        repeat with desktopIndex from 1 to displayCount
            set picture of desktop desktopIndex to imagePath
        end repeat
        repeat 10 times
            set reportedPictures to get picture of every desktop
            set readBack to my wallpaperSelection(reportedPictures, imagePath, displayCount)
            if readBack is "selected" then return readBack
            delay 0.25
        end repeat
    end tell
    if readBack is "unavailable" then return readBack
    error "System Events reported a different wallpaper after the change"
end run

on wallpaperSelection(reportedPictures, imagePath, displayCount)
    if class of reportedPictures is not list then return "unavailable"
    set pathsMissing to (count of reportedPictures) is not displayCount
    repeat with reportedPicture in reportedPictures
        set currentPath to contents of reportedPicture
        if currentPath is missing value then
            set pathsMissing to true
        else
            if class of currentPath is not text then set currentPath to POSIX path of currentPath
            if currentPath is not imagePath then return "different"
        end if
    end repeat
    if pathsMissing then return "unavailable"
    return "selected"
end wallpaperSelection
"""
    command = ["/usr/bin/osascript", "-l", "AppleScript", "-e", script, str(desktop_image)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired as error:
        raise ValueError("System Events timed out. Check for a macOS Automation prompt "
                         "in your desktop session.") from error
    if result.returncode == 0:
        selection = result.stdout.strip()
        if selection in {"selected", "unavailable"}:
            return selection == "selected"
    detail = result.stderr.strip() or "System Events returned no wallpaper selection"
    if "-1743" in detail:
        raise ValueError("Allow your terminal app to control System Events in "
                         "System Settings → Privacy & Security → Automation, then retry.")
    raise ValueError(f"Could not confirm the macOS wallpaper selection. ({detail})")


def latest_zoom_background(folder):
    if not folder.is_dir():
        return None
    guid = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
    backgrounds = (
        path for path in folder.iterdir()
        if guid.fullmatch(path.stem.strip("{}")) and not path.is_symlink() and path.is_file()
    )
    return max(backgrounds, key=lambda path: (path.stat().st_birthtime, path.name), default=None)


def update_zoom_background(image_path, folder):
    if os.sys.platform != "darwin":
        raise ValueError("--update-zoom requires macOS")
    target = latest_zoom_background(folder)
    if target is None:
        logging.warning("No Zoom custom background found. Import and select an APOD image in Zoom first.")
        return None

    zoom = subprocess.run(["/usr/bin/pgrep", "-x", "zoom.us"], capture_output=True, text=True)
    if zoom.returncode == 0:
        logging.warning("Zoom is running. Quit it before updating its custom background.")
        return None
    if zoom.returncode != 1:
        raise ValueError("Could not check whether Zoom is running.")

    try:
        with Image.open(target) as current:
            image_format = current.format
    except OSError:
        image_format = None
    if image_format not in {"JPEG", "PNG"}:
        logging.warning("The newest Zoom custom background is not a JPEG or PNG. Import an APOD image first.")
        return None

    with tempfile.TemporaryDirectory(prefix=".apod-zoom-", dir=folder) as temp:
        replacement = Path(temp) / target.name
        if image_format == "JPEG":
            shutil.copyfile(image_path, replacement)
        else:
            with Image.open(image_path) as image:
                image.save(replacement, format="PNG")
        if replacement.read_bytes() == target.read_bytes():
            return target
        shutil.copymode(target, replacement)
        replacement.replace(target)
    return target


def parse_size(value):
    match = re.fullmatch(r"(\d{3,4})[xX](\d{3,4})", value)
    if match:
        width, height = map(int, match.groups())
        if 600 <= width <= 7680 and 450 <= height <= 7680:
            return width, height
    raise argparse.ArgumentTypeError("use WIDTHxHEIGHT between 600x450 and 7680x7680")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, help="APOD date in YYYY-MM-DD format")
    parser.add_argument("--output", type=Path, default=Path.home() / "Pictures" / "APOD",
                        help="output folder (default: ~/Pictures/APOD)")
    parser.add_argument("--wallpaper-size", type=parse_size, default=WALLPAPER,
                        help="WIDTHxHEIGHT (default: 2880x1864)")
    parser.add_argument("--set-wallpaper", action="store_true",
                        help="apply the wallpaper to active macOS displays")
    parser.add_argument("--update-zoom", action="store_true",
                        help="update the newest Zoom custom background while Zoom is closed")
    parser.add_argument("--refresh", action="store_true",
                        help="fetch and render again even if the date is already cached")
    parser.add_argument("--verbose", action="store_true", help="show individual media failures")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s: %(message)s")
    root = args.output.expanduser().resolve()
    if args.wallpaper_size != WALLPAPER:
        width, height = args.wallpaper_size
        root /= f"{width}x{height}"
    try:
        folder, metadata = make_backgrounds(root, args.date, args.wallpaper_size, args.refresh)
        print(f"APOD {metadata['date']} — {metadata['title']} ({metadata['media_used']})")
        print(folder / "wallpaper.jpg")
        print(folder / "meeting-background.jpg")
        if args.set_wallpaper:
            if set_wallpaper(folder / "wallpaper.jpg"):
                print("System Events reports the APOD image is selected for the desktop.")
            else:
                print("System Events accepted the wallpaper request. "
                      "The wallpaper path was unavailable for one or more desktops.")
        if args.update_zoom:
            zoom_folder = Path.home() / "Library/Application Support/zoom.us/data/VirtualBkgnd_Custom"
            target = update_zoom_background(folder / "meeting-background.jpg", zoom_folder)
            if target is not None:
                print(f"Zoom background ready: {target.name}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logging.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
