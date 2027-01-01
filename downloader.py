import os
import re
import uuid
import socket
import asyncio
import logging
import tempfile
import ipaddress
import urllib.parse
from pathlib import Path
from typing import List, Dict, Optional, Tuple
import requests
from PIL import Image
import yt_dlp
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB

from config import DOWNLOAD_DIR, AUDIO_QUALITY, MAX_FILE_SIZE_BYTES, REQUEST_TIMEOUT
from state_machine import DownloadJobFSM, DownloadJobState

logger = logging.getLogger(__name__)

MAX_THUMBNAIL_BYTES = 10 * 1024 * 1024  # 10 MB cap for thumbnail downloads

ALLOWED_MUSIC_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "soundcloud.com",
    "www.soundcloud.com",
    "m.soundcloud.com",
    "on.soundcloud.com",
    "open.spotify.com",
    "spotify.link",
    "spotify.app.link",
    "spoti.fi",
})


def is_safe_public_url(url: str) -> bool:
    """Validates that a URL uses http/https and resolves only to public IP addresses."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addrinfo = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        if not addrinfo:
            return False
        for entry in addrinfo:
            ip_str = entry[4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False
        return True
    except Exception:
        return False


def is_allowed_music_url(url: str) -> bool:
    """Validates that a user-supplied URL is on an allowed music platform and resolves publicly."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if hostname not in ALLOWED_MUSIC_HOSTS:
            return False
        return is_safe_public_url(url.strip())
    except Exception:
        return False


def _sanitize_id(raw_id: Optional[str]) -> str:
    """Sanitizes a video/track ID for safe filename construction."""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", str(raw_id or "track"))
    return safe[:64] or "track"

# Regex patterns for cleaning YouTube video titles
NOISE_PATTERNS = [
    r"\s*[\(\[]\s*official\s+video\s*[\)\]]",
    r"\s*[\(\[]\s*official\s+music\s+video\s*[\)\]]",
    r"\s*[\(\[]\s*official\s+audio\s*[\)\]]",
    r"\s*[\(\[]\s*official\s*[\)\]]",
    r"\s*[\(\[]\s*lyrics?\s*[\)\]]",
    r"\s*[\(\[]\s*lyric\s+video\s*[\)\]]",
    r"\s*[\(\[]\s*visualizer\s*[\)\]]",
    r"\s*[\(\[]\s*audio\s*[\)\]]",
    r"\s*[\(\[]\s*4k\s*[\)\]]",
    r"\s*[\(\[]\s*hd\s*[\)\]]",
    r"\s*[\(\[]\s*hq\s*[\)\]]",
    r"\s*[\(\[]\s*remastered\s*[\)\]]",
]


def clean_title_and_artist(raw_title: str, uploader: str = "") -> Tuple[str, str]:
    """
    Cleans junk from video titles and splits into (clean_title, artist).
    """
    cleaned = raw_title
    for pat in NOISE_PATTERNS:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" -|[]()")

    # Check for "Artist - Title" format
    if " - " in cleaned:
        parts = cleaned.split(" - ", 1)
        artist = parts[0].strip()
        title = parts[1].strip()
        return title, artist
    elif " – " in cleaned:  # en-dash
        parts = cleaned.split(" – ", 1)
        artist = parts[0].strip()
        title = parts[1].strip()
        return title, artist
    elif " — " in cleaned:  # em-dash
        parts = cleaned.split(" — ", 1)
        artist = parts[0].strip()
        title = parts[1].strip()
        return title, artist

    # Fallback: title is the cleaned text, artist is uploader
    return cleaned, uploader.replace(" - Topic", "").strip()


def format_duration(seconds: Optional[int]) -> str:
    """Formats duration in seconds to mm:ss or hh:mm:ss"""
    if not seconds:
        return "00:00"
    seconds = int(seconds)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _safe_get_following_redirects(url: str, timeout: int = 10, max_redirects: int = 5):
    """Fetches a URL while validating every redirect target against is_safe_public_url BEFORE requesting it."""
    current_url = url
    for _ in range(max_redirects + 1):
        if not is_safe_public_url(current_url):
            logger.warning("Blocked unsafe thumbnail URL or redirect target")
            return None
        resp = requests.get(current_url, timeout=timeout, stream=True, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location")
            resp.close()
            if not location:
                return None
            current_url = urllib.parse.urljoin(current_url, location)
            continue
        return resp
    logger.warning("Too many redirects while fetching thumbnail")
    return None


def process_thumbnail(thumb_url_or_path: str, output_path: str) -> bool:
    """
    Downloads or converts any image (WEBP, PNG, JPG) to a standardized RGB JPEG.
    """
    tmp_path = None
    try:
        if thumb_url_or_path.startswith("http://") or thumb_url_or_path.startswith("https://"):
            resp = _safe_get_following_redirects(thumb_url_or_path, timeout=10)
            if resp is None:
                return False
            with resp:
                if resp.status_code != 200:
                    return False
                parent_dir = os.path.dirname(os.path.abspath(output_path)) or "."
                fd, tmp_path = tempfile.mkstemp(prefix=".thumb_", suffix=".tmp", dir=parent_dir)
                total_bytes = 0
                with os.fdopen(fd, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > MAX_THUMBNAIL_BYTES:
                            logger.warning("Thumbnail exceeded max size limit")
                            return False
                        f.write(chunk)
            source_path = tmp_path
        else:
            if not os.path.exists(thumb_url_or_path):
                return False
            source_path = thumb_url_or_path

        with Image.open(source_path) as img:
            # Convert to RGB and resize to standard square cover art if desired
            rgb_img = img.convert("RGB")
            # Resize to max 600x600 keeping aspect ratio
            rgb_img.thumbnail((600, 600), Image.Resampling.LANCZOS)
            rgb_img.save(output_path, "JPEG", quality=90)

        return True
    except Exception as e:
        logger.warning(f"Error processing thumbnail: {e}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class MusicDownloader:
    @staticmethod
    def search(query: str, limit: int = 10) -> List[Dict]:
        """
        Searches YouTube / YouTube Music for tracks matching query.
        Returns a list of track metadata dicts.
        """
        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "extract_flat": True,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": REQUEST_TIMEOUT,
            "extractor_args": {
                "youtube": {
                    "player_client": ["android", "ios", "mweb"]
                }
            },
        }

        # If query doesn't look like a URL, use ytsearch
        search_target = query
        if not (query.startswith("http://") or query.startswith("https://")):
            search_target = f"ytsearch{limit}:{query}"

        results = []
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(search_target, download=False)
                if not info:
                    return []

                entries = info.get("entries", []) if "entries" in info else [info]

                for entry in entries:
                    if not entry:
                        continue
                    
                    video_id = entry.get("id")
                    raw_title = entry.get("title", "Unknown Title")
                    uploader = entry.get("uploader", "") or entry.get("channel", "")
                    duration = entry.get("duration", 0)

                    # Skip ultra-long streams/videos (e.g. over 2 hours) to avoid overloading
                    if duration and duration > 7200:
                        continue

                    title, artist = clean_title_and_artist(raw_title, uploader)

                    # Extract best thumbnail
                    thumb = entry.get("thumbnail")
                    if not thumb and entry.get("thumbnails"):
                        thumb = entry["thumbnails"][-1].get("url")

                    results.append({
                        "id": video_id,
                        "title": title,
                        "artist": artist,
                        "raw_title": raw_title,
                        "duration": duration,
                        "duration_str": format_duration(duration),
                        "thumbnail": thumb or "",
                        "url": entry.get("url") or f"https://www.youtube.com/watch?v={video_id}",
                    })

                    if len(results) >= limit:
                        break

        except Exception as e:
            print(f"Error searching with yt-dlp: {e}")

        return results

    @staticmethod
    async def search_async(query: str, limit: int = 10) -> List[Dict]:
        """Runs search in a thread pool to prevent blocking asyncio loop"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, MusicDownloader.search, query, limit)

    @staticmethod
    def download_track(
        url_or_id: str,
        custom_metadata: Optional[Dict] = None,
        progress_hook = None
    ) -> Optional[Dict]:
        """
        Downloads the track, extracts high-quality MP3 (320kbps),
        embeds ID3 metadata and album art.
        """
        task_id = str(uuid.uuid4())[:8]
        fsm = DownloadJobFSM(task_id)
        output_template = str(DOWNLOAD_DIR / f"{task_id}_%(id)s.%(ext)s")

        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "noplaylist": True,
            "writethumbnail": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 5,
            "fragment_retries": 5,
            "socket_timeout": REQUEST_TIMEOUT,
            "max_filesize": MAX_FILE_SIZE_BYTES * 2,
            "extractor_args": {
                "youtube": {
                    "player_client": ["android", "ios", "mweb"]
                }
            },
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": AUDIO_QUALITY,
                }
            ],
        }

        if progress_hook:
            ydl_opts["progress_hooks"] = [progress_hook]

        try:
            target_url = url_or_id.strip()
            if target_url.startswith("http://") or target_url.startswith("https://"):
                if not is_allowed_music_url(target_url):
                    fsm.transition_to(DownloadJobState.FAILED, "blocked disallowed URL")
                    logger.warning("Blocked disallowed download URL")
                    return None
                fsm.transition_to(DownloadJobState.EXTRACTING_AUDIO, "direct URL download")
            elif target_url.startswith("ytsearch"):
                fsm.transition_to(DownloadJobState.SEARCHING, "ytsearch query")
            elif re.match(r"^[a-zA-Z0-9_-]{11}$", target_url):
                target_url = f"https://www.youtube.com/watch?v={target_url}"
                fsm.transition_to(DownloadJobState.EXTRACTING_AUDIO, "video ID download")
            else:
                target_url = f"ytsearch1:{target_url}"
                fsm.transition_to(DownloadJobState.SEARCHING, "search query download")

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=True)
                if not info:
                    fsm.transition_to(DownloadJobState.FAILED, "no info returned")
                    MusicDownloader.cleanup(task_id)
                    return None

                if fsm.current_state == DownloadJobState.SEARCHING:
                    fsm.transition_to(DownloadJobState.EXTRACTING_AUDIO, "search resolved")

                # If result is from ytsearch or playlist, extract the first entry
                if "entries" in info and info["entries"]:
                    entry = info["entries"][0]
                else:
                    entry = info

                if not entry:
                    fsm.transition_to(DownloadJobState.FAILED, "empty entry")
                    MusicDownloader.cleanup(task_id)
                    return None

                safe_video_id = _sanitize_id(entry.get("id"))
                raw_title = entry.get("title", "Unknown")
                uploader = entry.get("uploader", "") or entry.get("channel", "")
                duration = entry.get("duration", 0)

                # Locate extracted MP3 file safely within DOWNLOAD_DIR
                download_root = DOWNLOAD_DIR.resolve()
                mp3_path = (DOWNLOAD_DIR / f"{task_id}_{safe_video_id}.mp3").resolve()
                if not mp3_path.is_relative_to(download_root) or not mp3_path.exists():
                    # Check wildcard match in download dir
                    matches = [
                        p.resolve() for p in DOWNLOAD_DIR.glob(f"{task_id}_*.mp3")
                        if p.resolve().is_relative_to(download_root)
                    ]
                    if matches:
                        mp3_path = matches[0]
                    else:
                        fsm.transition_to(DownloadJobState.FAILED, "MP3 not found")
                        logger.warning("MP3 file not found after extraction")
                        MusicDownloader.cleanup(task_id)
                        return None

                fsm.transition_to(DownloadJobState.TAGGING_METADATA, "embedding ID3 tags")

                # Clean Title & Artist or use custom metadata (e.g. from Spotify)
                if custom_metadata:
                    title = custom_metadata.get("title") or raw_title
                    artist = custom_metadata.get("artist") or uploader
                    album = custom_metadata.get("album") or ""
                    thumb_source = custom_metadata.get("image_url") or entry.get("thumbnail")
                else:
                    title, artist = clean_title_and_artist(raw_title, uploader)
                    album = entry.get("album", "") or ""
                    thumb_source = entry.get("thumbnail")

                # Prepare thumbnail
                thumb_path = (DOWNLOAD_DIR / f"{task_id}_{safe_video_id}_thumb.jpg").resolve()
                has_thumb = False
                if thumb_path.is_relative_to(download_root):
                    if thumb_source:
                        has_thumb = process_thumbnail(thumb_source, str(thumb_path))

                    # If remote thumbnail failed, check if yt-dlp saved one locally
                    if not has_thumb:
                        for local_thumb in DOWNLOAD_DIR.glob(f"{task_id}_*"):
                            if local_thumb.suffix.lower() in [".webp", ".png", ".jpg", ".jpeg"] and local_thumb.resolve() != thumb_path:
                                if process_thumbnail(str(local_thumb), str(thumb_path)):
                                    has_thumb = True
                                    break

                # Inject ID3 tags into MP3
                try:
                    audio = MP3(str(mp3_path), ID3=ID3)
                    try:
                        audio.add_tags()
                    except Exception:
                        pass

                    audio.tags.add(TIT2(encoding=3, text=title))
                    audio.tags.add(TPE1(encoding=3, text=artist))
                    if album:
                        audio.tags.add(TALB(encoding=3, text=album))

                    if has_thumb and thumb_path.exists():
                        with open(thumb_path, "rb") as tf:
                            audio.tags.add(
                                APIC(
                                    encoding=3,
                                    mime="image/jpeg",
                                    type=3,  # Cover front
                                    desc="Cover",
                                    data=tf.read()
                                )
                            )
                    audio.save()
                except Exception as tag_err:
                    logger.warning(f"Error tagging MP3: {tag_err}")

                file_size = mp3_path.stat().st_size

                return {
                    "audio_path": str(mp3_path),
                    "thumb_path": str(thumb_path) if has_thumb and thumb_path.exists() else None,
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "duration": duration,
                    "duration_str": format_duration(duration),
                    "file_size": file_size,
                    "task_id": task_id,
                    "fsm": fsm,
                }

        except Exception as e:
            if fsm.current_state not in (DownloadJobState.COMPLETED, DownloadJobState.FAILED):
                fsm.transition_to(DownloadJobState.FAILED, str(e))
            logger.error(f"Error downloading track: {e}")
            MusicDownloader.cleanup(task_id)
            return None

    @staticmethod
    async def download_track_async(
        url_or_id: str,
        custom_metadata: Optional[Dict] = None
    ) -> Optional[Dict]:
        """Runs track download asynchronously in executor thread"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, MusicDownloader.download_track, url_or_id, custom_metadata
        )

    @staticmethod
    def cleanup(task_id: str):
        """Removes all temporary files generated for a download task"""
        try:
            for file_path in DOWNLOAD_DIR.glob(f"{task_id}_*"):
                try:
                    if file_path.is_file():
                        file_path.unlink()
                except Exception:
                    pass
        except Exception as e:
            print(f"Error cleaning up task {task_id}: {e}")
