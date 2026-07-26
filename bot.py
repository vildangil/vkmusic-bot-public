#!/usr/bin/env python3
import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import FSInputFile
from vk_api import VkApi
from vk_api.audio import VkAudio, scrap_ids

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
COOKIES_FILE = BASE_DIR / "vk_cookies.json"
SOCKS5_PROXY = "socks5://127.0.0.1:1080"  # set to None to disable proxy
TRACKS_PER_USER_PAGE = 50
KEEP_MSG_IDS = set(cfg.get("keep_msg_ids", []))  # message IDs never to delete (configure in config.json)
LOCAL_DIR = os.path.expanduser("~/vkmusic-local")  # set to None to disable local saves

def load_config():
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {}

def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=4, ensure_ascii=False))

cfg = load_config()
known_tracks = set(cfg.get("known_tracks", []))
channel_msg_ids = cfg.get("channel_msg_ids", {})


def make_vk():
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9",
    })
    try:
        data = json.loads(COOKIES_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as e:
        print(f"Cookie error: {e}")
    else:
        for c in data:
            sess.cookies.set(
                c.get("name"), c.get("value"),
                domain=c.get("domain", ""),
                path=c.get("path", "/"),
                secure=c.get("secure", False),
            )
        print(f"Loaded {len(data)} cookies")

    vk = VkApi(session=sess)

    original_method = vk.method
    def patched_method(method, values=None):
        if method == "users.get":
            r = sess.get("https://vk.ru/feed", timeout=30)
            m = re.search(r'"id":(\d+)', r.text)
            if m:
                user_id = int(m.group(1))
                print(f"User ID from page: {user_id}")
                return [{"id": user_id}]
            return [{"id": 0}]
        return original_method(method, values)

    vk.method = patched_method
    vk_audio = VkAudio(vk)
    return vk_audio


def fetch_metadata(vk_audio):
    user_id = vk_audio.user_id
    http = vk_audio._vk.http
    http.get("https://m.vk.ru/", timeout=15)

    tracks = []
    offset = 0

    while True:
        r = http.post(
            "https://m.vk.ru/audio",
            data={
                "act": "load_section",
                "owner_id": user_id,
                "playlist_id": -1,
                "offset": offset,
                "type": "playlist",
                "access_hash": "",
                "is_loading_all": 1,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
            allow_redirects=False,
            timeout=30,
        )
        r.raise_for_status()
        resp = r.json()
        section_data = resp.get("data", [[]])[0]
        if not section_data:
            break

        track_list = section_data.get("list", [])
        if not track_list:
            break

        ids = scrap_ids(track_list)
        if not ids:
            break

        for i, t in enumerate(track_list):
            tid = f"{t[1]}_{t[0]}"
            tracks.append({
                "id": tid,
                "title": html.unescape(t[3]),
                "artist": html.unescape(t[4]),
                "duration": t[5],
                "reload_key": "_".join(ids[i]),
            })

        offset += TRACKS_PER_USER_PAGE
        if not section_data.get("hasMore"):
            break

    print(f"Total tracks: {len(tracks)}")
    return tracks, user_id


def get_track_url(http, reload_key, user_id):
    r = http.post(
        "https://m.vk.ru/audio",
        data={"act": "reload_audio", "ids": reload_key},
        headers={"X-Requested-With": "XMLHttpRequest"},
        timeout=15,
    ).json()
    if r.get("data") and r["data"][0]:
        audio = r["data"][0][0]
        link = audio[2]
        if "audio_api_unavailable" in link:
            from vk_api.audio import decode_audio_url
            link = decode_audio_url(link, user_id)
        return link
    return None


def track_info(t):
    return f"{t['artist']} - {t['title']}"

async def sync(vk_audio, bot):
    global known_tracks, channel_msg_ids
    http = vk_audio._vk.http

    tracks, user_id = fetch_metadata(vk_audio)
    tracks.reverse()
    current_ids = {t["id"] for t in tracks}
    new_ids = current_ids - known_tracks
    removed_ids = known_tracks - current_ids

    # Normalize old channel_msg_ids to dict format
    changed = False
    for k, v in list(channel_msg_ids.items()):
        if not isinstance(v, dict):
            channel_msg_ids[k] = {"msg_id": v}
            changed = True
    if changed:
        cfg["channel_msg_ids"] = channel_msg_ids
        save_config(cfg)

    # Clean removed tracks
    for tid in removed_ids:
        entry = channel_msg_ids.pop(tid, {})
        msg_id = entry.get("msg_id") if isinstance(entry, dict) else entry
        if msg_id and msg_id not in KEEP_MSG_IDS:
            try:
                await bot.delete_message(cfg["channel_id"], msg_id)
                print(f"Deleted removed track: {tid} (msg {msg_id})")
            except Exception:
                pass
        known_tracks.discard(tid)
    if removed_ids:
        cfg["known_tracks"] = list(known_tracks)
        cfg["channel_msg_ids"] = channel_msg_ids
        save_config(cfg)

    # Check for tracks that changed content (VK reuses IDs)
    for t in tracks:
        tid = t["id"]
        entry = channel_msg_ids.get(tid)
        if entry and isinstance(entry, dict):
            old_info = entry.get("info")
            new_info = track_info(t)
            if old_info is None:
                entry["info"] = new_info
            elif old_info != new_info:
                old_mid = entry.get("msg_id")
                if old_mid and old_mid not in KEEP_MSG_IDS:
                    try:
                        await bot.delete_message(cfg["channel_id"], old_mid)
                        print(f"Content changed for {tid}: \"{old_info}\" -> \"{new_info}\"")
                    except Exception:
                        pass
                entry["info"] = new_info
                if old_mid:
                    new_ids.add(tid)

    for t in tracks:
        tid = t["id"]
        if tid in new_ids:
            print(f"Processing: {track_info(t)} ({tid})")
            try:
                url = get_track_url(http, t["reload_key"], user_id)
            except Exception as e:
                print(f"URL fetch failed for {t['title']}: {type(e).__name__}: {e}")
                continue
            if url:
                t["url"] = url
                try:
                    msg = await download_and_send(bot, t)
                    if msg:
                        channel_msg_ids[tid] = {"msg_id": msg.message_id, "info": track_info(t)}
                        known_tracks.add(tid)
                        cfg["known_tracks"] = list(known_tracks)
                        cfg["channel_msg_ids"] = channel_msg_ids
                        save_config(cfg)
                    await asyncio.sleep(10)
                except Exception as e:
                    print(f"Send failed for {t['title']}: {type(e).__name__}: {e}")
            else:
                print(f"No URL for {t['title']}")


async def download_and_send(bot, track):
    tmpdir = tempfile.mkdtemp()
    try:
        safe = lambda s: "".join(c if c.isalnum() or c in " ._-" else "_" for c in s)
        fname = f"{safe(track['artist'])} - {safe(track['title'])}.mp3"
        path = os.path.join(tmpdir, fname)
        outtmpl = path.rsplit(".", 1)[0] + ".%(ext)s"
        r = subprocess.run(
            ["yt-dlp", "-f", "0", "-o", outtmpl, "--no-update", "--no-warnings", track["url"]],
            capture_output=True, timeout=120,
        )
        if r.returncode != 0:
            print(f"Download failed for {track['title']}: {r.stderr.decode()[:200] if r.stderr else ''}")
            return None

        mp4_path = path.rsplit(".", 1)[0] + ".mp4"
        mp3_path = mp4_path.replace(".mp4", ".mp3")

        if not os.path.exists(mp4_path):
            print(f"mp4 not found for {track['title']}")
            return None

        r2 = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", mp4_path,
             "-codec:a", "libmp3lame", "-q:a", "2", mp3_path],
            capture_output=True, timeout=120,
        )
        if r2.returncode != 0 or not os.path.exists(mp3_path) or os.path.getsize(mp3_path) < 1000:
            print(f"Convert failed for {track['title']}: {r2.stderr.decode()[:200] if r2.stderr else ''}")
            return None

        os.remove(mp4_path)
        path = mp3_path
        audio = FSInputFile(path)
        caption = f"{track['artist']} \u2014 {track['title']}"
        msg = await bot.send_audio(
            cfg["channel_id"], audio=audio, caption=caption,
            title=track["title"], performer=track["artist"],
            duration=track["duration"],
        )
        if LOCAL_DIR:
            os.makedirs(LOCAL_DIR, exist_ok=True)
            dest = os.path.join(LOCAL_DIR, os.path.basename(path))
            if not os.path.exists(dest):
                shutil.copy2(path, dest)
                print(f"Saved local copy: {dest}")
        return msg
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def main():
    session = AiohttpSession(proxy=SOCKS5_PROXY, timeout=120) if SOCKS5_PROXY else AiohttpSession(timeout=120)
    bot = Bot(token=cfg["token"], session=session)
    vk_audio = make_vk()
    interval = cfg.get("interval_minutes", 20) * 60

    while True:
        try:
            await sync(vk_audio, bot)
        except Exception as e:
            print(f"Sync error: {e}")
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
