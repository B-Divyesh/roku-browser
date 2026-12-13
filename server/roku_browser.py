#!/usr/bin/env python3
"""Renders web pages in a hidden Brave and serves them to the Roku "Browser" channel.

A Roku can't run a browser engine, so the browsing happens here: the channel shows
JPEG frames of the page, draws its own cursor, and sends clicks, scrolls and typing
back. Videos found on a page are handed to the Roku's native player (or the YouTube
app), so they play smoothly with sound.
"""
import asyncio
import base64
import contextlib
import ctypes
import hashlib
import html
import io
import math
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import sqlite3
import time
from array import array
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlparse

import aiohttp
import yarl
from aiohttp import web
from PIL import Image, ImageChops

CONFIG_PATH = Path.home() / ".config/roku/config.json"
DATA = Path.home() / ".local/share/roku-browser"
DEFAULTS = {
    "roku": "",                 # Roku IP for ECP hand-offs; learned from the channel if empty
    "port": 8765,
    "discovery_port": 8766,
    "home": "start",            # "start" is the built-in TV start page
    "search": "https://search.brave.com/search?q={}",
    "zoom": 1.0,                # 100%: pages 1280 px wide, one page pixel per pixel of the TV picture
    "idle_close_minutes": 15,
    "browser": "",              # empty: the first of BROWSERS that's installed
}
# Where words typed in the address bar go; chosen from the TV's top bar.
ENGINES = {
    "Brave": "https://search.brave.com/search?q={}",
    "DuckDuckGo": "https://duckduckgo.com/?q={}",
    "Google": "https://www.google.com/search?q={}",
    "Bing": "https://www.bing.com/search?q={}",
    "Startpage": "https://www.startpage.com/do/search?query={}",
    "Ecosia": "https://www.ecosia.org/search?q={}",
    "Yandex": "https://yandex.com/search/?text={}",
}
BROWSERS = ("brave", "brave-browser", "chromium", "chromium-browser", "google-chrome-stable", "google-chrome")
W, H = 1280, 720
CAPTURE_INTERVAL = 0.15         # seconds between full-size captures
JPEG_QUALITY = 88               # re-encoded with full colour detail so coloured text stays crisp
ZOOMS = (0.8, 0.9, 1.0, 1.1, 1.25, 1.5)
YOUTUBE_APP = "837"

log = logging.getLogger("roku-browser")

KEYS = {
    "Enter": dict(key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r"),
    "Backspace": dict(key="Backspace", code="Backspace", windowsVirtualKeyCode=8),
    "Tab": dict(key="Tab", code="Tab", windowsVirtualKeyCode=9),
    "Escape": dict(key="Escape", code="Escape", windowsVirtualKeyCode=27),
    "ArrowUp": dict(key="ArrowUp", code="ArrowUp", windowsVirtualKeyCode=38),
    "ArrowDown": dict(key="ArrowDown", code="ArrowDown", windowsVirtualKeyCode=40),
    "ArrowLeft": dict(key="ArrowLeft", code="ArrowLeft", windowsVirtualKeyCode=37),
    "ArrowRight": dict(key="ArrowRight", code="ArrowRight", windowsVirtualKeyCode=39),
    "Space": dict(key=" ", code="Space", windowsVirtualKeyCode=32, text=" "),
    "a": dict(key="a", code="KeyA", windowsVirtualKeyCode=65),
}

# What players' hidden playlists come as; the text itself shows whether one is.
VAGUE_MIME = ("text/plain", "application/octet-stream", "binary/octet-stream", "", "application/x-unknown")
MEDIA_MIME = {
    "application/vnd.apple.mpegurl": "hls", "application/x-mpegurl": "hls",
    "audio/mpegurl": "hls", "audio/x-mpegurl": "hls", "application/dash+xml": "dash",
}
EXT_FORMAT = {".m3u8": "hls", ".mpd": "dash", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mp4",
              ".mkv": "mkv", ".mp3": "mp3", ".m4a": "mp4", ".ts": "mp4"}

# Outlines of what can be clicked, so the channel can highlight targets under its cursor.
CLICKABLE_JS = r"""(() => {
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary, label[for], [role=button],' +
              '[role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch], [role=option], [onclick],' +
              '[contenteditable=""], [contenteditable=true]';
  const vw = innerWidth, vh = innerHeight, out = [];
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6 || r.bottom <= 0 || r.right <= 0 || r.top >= vh || r.left >= vw) continue;
    if (r.width * r.height > vw * vh * 0.45) continue;
    const cx = Math.min(Math.max(r.left + r.width / 2, 0), vw - 1), cy = Math.min(Math.max(r.top + r.height / 2, 0), vh - 1);
    const hit = document.elementFromPoint(cx, cy);
    if (!hit || (hit !== el && !el.contains(hit) && !hit.contains(el))) continue;
    out.push([r.left, r.top, r.width, r.height]);
    if (out.length >= 300) break;
  }
  const doc = document.scrollingElement || document.documentElement;
  return {links: out, y: doc.scrollTop, max: Math.max(0, doc.scrollHeight - innerHeight)};
})()"""

# Runs in every page and frame: reports a video or audio element starting to play, so its
# stream can go to the TV's own player. The page itself only reaches the TV as pictures,
# a few a second and silent, which is fine for reading and hopeless for watching.
MEDIA_BINDING = "__rokuBrowserMedia"
MEDIA_JS = r"""(() => {
  if (window.__rokuBrowserWatching) return;
  window.__rokuBrowserWatching = true;
  const report = v => {
    if (typeof __rokuBrowserMedia !== 'function') return;
    window.__rokuBrowserPlaying = v;
    const r = v.getBoundingClientRect();
    __rokuBrowserMedia(JSON.stringify({
      src: v.currentSrc || v.src || '', time: v.currentTime,
      duration: isFinite(v.duration) ? v.duration : -1, muted: v.muted || v.volume === 0,
      video: v.tagName === 'VIDEO', area: (r.width * r.height) / (innerWidth * innerHeight || 1)}));
  };
  document.addEventListener('playing', e => {
    if (e.target instanceof HTMLMediaElement) report(e.target);
  }, true);
  // Players that start muted (as autoplay must) and are unmuted by the viewer.
  document.addEventListener('volumechange', e => {
    const v = e.target;
    if (v instanceof HTMLMediaElement && !v.paused && !v.muted && v.volume > 0) report(v);
  }, true);
  // Players built as web components keep their <video> in a shadow root, whose media
  // events never reach the document; they all start it with play(), though.
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    if (!this.__rokuBrowserHooked) {
      this.__rokuBrowserHooked = true;
      if (this.getRootNode() !== document) {
        this.addEventListener('playing', () => report(this));
        this.addEventListener('volumechange', () => { if (!this.paused && !this.muted) report(this); });
      }
    }
    return play.apply(this, arguments);
  };
})()"""

# The video now playing, also when the player sits in a frame of the same site inside the
# one its events came from (such frames share that frame's session; the script runs in the
# outer one). Frames of other sites can't be looked into and are skipped.
PLAYING_JS = r"""(function find(w) {
  try { if (w.__rokuBrowserPlaying) return w.__rokuBrowserPlaying; } catch (e) { return null; }
  for (let i = 0; i < w.frames.length; i++) { const v = find(w.frames[i]); if (v) return v; }
  return null;
})(window)"""

# The subtitles on the video now playing: the lines of its showing (or, for players that
# draw subtitles themselves, hidden) text track, leaving out tracks of data such as ad
# markers. null when there are none.
SUBTITLES_JS = r"""(() => {
  const v = """ + PLAYING_JS + r""";
  if (!v) return null;
  const looksLikeText = t => {
    const c = t.cues && t.cues[Math.floor(t.cues.length / 2)];
    return c && typeof c.text === 'string' && !/^\s*[{[]/.test(c.text);
  };
  const tracks = [...v.textTracks].filter(t => t.mode !== 'disabled' && t.cues && t.cues.length >= 5 && looksLikeText(t));
  const rank = t => (t.mode === 'showing' ? 2 : 0) + (t.kind === 'subtitles' || t.kind === 'captions' ? 1 : 0);
  tracks.sort((a, b) => rank(b) - rank(a));
  const t = tracks[0];
  if (!t) return null;
  return {label: t.label, language: t.language, cues: [...t.cues].map(c => [c.startTime, c.endTime, c.text])};
})()"""

# Sites built on one big film catalogue (today's 123Movies, MovieBox and their copies) keep
# each dubbed version of a film as a film of its own. The page's data lists them, but on
# the web nothing offers them, so this puts the choice under the player: plain links, which
# the TV's cursor can click like any other. Same episode, in the other language.
DUBS_JS = r"""(() => {
  if (window !== top || window.__rokuBrowserDubs) return;
  window.__rokuBrowserDubs = true;
  // Its own kind of element: a page that builds itself over the markup it was sent
  // (as these do) takes a plain <div> found in its way for one of its own.
  const ROW = 'roku-browser-dubs';
  const nuxt = () => { try { return typeof useNuxtApp === 'function' ? useNuxtApp() : null; } catch (e) { return null; } };
  const stores = () => {
    const out = [];
    const app = nuxt();
    if (app) out.push(app.payload);
    try { out.push(document.getElementById('__nuxt').__vue_app__.config.globalProperties.$nuxt.payload); } catch (e) {}
    out.push(window.__NUXT__);
    return out.filter(Boolean);
  };
  // Each version's address ends in a code of its own; the words before it vary.
  const code = path => String(path || '').split('-').pop();
  const isHere = (v, id, slug) => v && (String(v.subjectId) === id || (slug && code(v.detailPath) === code(slug)));
  // The film's versions: a "dubs" list that has the film on this page in it.
  const versions = () => {
    const id = new URLSearchParams(location.search).get('id');
    const slug = location.pathname.split('/').pop();
    const seen = new Set();
    let found = null, budget = 30000;
    const walk = (o, depth) => {
      if (found || !o || typeof o !== 'object' || depth > 9 || seen.has(o) || --budget < 0) return;
      seen.add(o);
      const d = o.dubs;
      if (Array.isArray(d) && d.length > 1 &&
          d.some(x => isHere(x, id, slug))) {
        found = d;
        return;
      }
      for (const k in o) { try { walk(o[k], depth + 1); } catch (e) {} }
    };
    for (const s of stores()) walk(s, 0);
    return found;
  };
  const episode = () => {
    for (const s of stores()) {
      const p = s.state && s.state.$sdata;
      if (p && Number(p.curSe) > 0 && Number(p.curEp) > 0) return p;
    }
    return null;
  };
  const languages = (() => { try { return new Intl.DisplayNames(['en'], {type: 'language'}); } catch (e) { return null; } })();
  const name = v => {
    if (v.original) {
      let lang = '';
      try { lang = languages && v.lanCode ? languages.of(v.lanCode) : ''; } catch (e) {}
      return lang && lang !== v.lanCode ? lang + ' (original)' : 'Original';
    }
    const label = String(v.lanName || v.lanCode || '?').replace(/\s*dub(bed)?$/i, '');
    // Some come as bare codes ("esla", "ptbr"): named properly where the browser knows them.
    if (/^[a-z]{2,5}$/.test(label)) {
      const code = {esla: 'es-419', ptbr: 'pt-BR'}[label] ||
                   (label.length === 4 ? label.slice(0, 2) + '-' + label.slice(2).toUpperCase() : label);
      try {
        const named = languages && languages.of(code);
        if (named && named !== code) return named;
      } catch (e) {}
    }
    return label;
  };
  const build = all => {
    const id = new URLSearchParams(location.search).get('id');
    const slug = location.pathname.split('/').pop();
    const here = all.find(v => isHere(v, id, slug));
    // Dubbed versions only: the "sub" ones have the original sound.
    const list = all.filter(v => v && (v.original || v === here || (v.type !== undefined ? v.type === 0 : /dub/i.test(v.lanName || ''))));
    if (list.length < 2) return null;
    const ep = episode();
    const row = document.createElement(ROW);
    row.id = ROW;
    row.dataset.url = location.href;
    row.style.cssText = 'display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:12px 0;padding:12px 16px;' +
      'border-radius:8px;background:#1f1f1f;font:600 15px/1.2 system-ui,sans-serif;color:#fff';
    const label = document.createElement('span');
    label.textContent = 'Audio';
    label.style.cssText = 'color:#9a9a9a;margin-right:6px';
    row.append(label);
    for (const v of list) {
      const current = v === here;
      const pill = document.createElement(current ? 'span' : 'a');
      pill.textContent = name(v);
      pill.style.cssText = 'padding:8px 14px;border-radius:999px;text-decoration:none;color:#fff;' +
        (current ? 'background:rgba(229,9,20,.18);border:1px solid #e50914' : 'background:rgba(255,255,255,.1);border:1px solid transparent');
      if (!current) {
        const u = new URL(location.href);
        if (here && here.detailPath && v.detailPath && code(slug) === code(here.detailPath))
          u.pathname = u.pathname.replace(/[^/]*$/, v.detailPath);
        u.searchParams.set('id', v.subjectId);
        if (ep && u.searchParams.has('detailEp')) {
          u.searchParams.set('detailSe', ep.curSe);
          u.searchParams.set('detailEp', ep.curEp);
        }
        pill.href = u.href;
      } else {
        pill.setAttribute('aria-current', 'true');
      }
      row.append(pill);
    }
    return row;
  };
  // Below the player and the episode list beside it.
  const anchor = () => {
    const box = document.querySelector('.player-container');
    if (box) return box;
    let a = document.querySelector('video');
    while (a && a.parentElement && a.parentElement !== document.body) {
      const p = a.parentElement, cs = getComputedStyle(p);
      const sideBySide = cs.display.includes('flex') && !cs.flexDirection.startsWith('column');
      if (!sideBySide && p.getBoundingClientRect().height > a.getBoundingClientRect().height + 40) break;
      a = p;
    }
    return a;
  };
  let url = '', tries = 0;
  const tick = () => {
    if (location.href !== url) { url = location.href; tries = 0; }
    const app = nuxt();
    if (app && app.isHydrating) return;
    const old = document.getElementById(ROW);
    if (old && old.tagName === ROW.toUpperCase() && old.dataset.url === url) return;
    if (old) old.remove();
    if (tries++ > 20) return;
    const all = versions(), at = all && anchor();
    const row = at && build(all);
    if (row) { at.after(row); tries = 0; }
  };
  // Once the page has loaded and finished building itself.
  const start = () => {
    if (!window.__NUXT__ && !document.getElementById('__nuxt') && !document.getElementById('__NUXT_DATA__')) return;
    setInterval(tick, 1500);
  };
  if (document.readyState === 'complete') start();
  else addEventListener('load', start, {once: true});
})()"""

def parse_subtitles(text):
    """Cues from an SRT or WebVTT file, as (start, end, text) in seconds."""
    stamp = r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})"
    seconds = lambda h, m, s, ms: int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.strip().split("\n")
        for i, line in enumerate(lines):
            m = re.match(stamp + r"\s*-->\s*" + stamp, line.strip())
            if m:
                g = m.groups()
                body = "\n".join(lines[i + 1:]).strip()
                if body:
                    cues.append((seconds(*g[:4]), seconds(*g[4:]), body))
                break
    return cues


def pictures(cues):
    """A .vtt of preview pictures for a seek bar ("thumbs.jpg#xywh=0,0,160,90"), not words."""
    images = sum(1 for _, _, text in cues if re.search(r"#xywh=|\.(jpe?g|png|webp|gif)(\?|#|$)", text.strip(), re.I))
    return images > len(cues) / 2


# Lines that subtitle sites add to the film's own: their name and address, "subtitles by".
ADVERT = re.compile(r"opensubtitles|osdb\.link|subscene|addic7ed|podnapisi|\byts\.|\byify\b|"
                    r"subtitles? (?:by|downloaded|ripped|synced|provided|edited)|\bsync(?:ed)? (?:and|&) correct|"
                    r"advertise your product|become vip member|watch (?:online|free) movies|"
                    r"\bwww\.[a-z0-9-]+\.[a-z]{2,}|https?://", re.I)


def shifted(cues, points):
    """Cues moved to where they are spoken, by `points`: (film time, seconds to move) as
    measured against the sound. With two, the move follows the line through them (a file
    made for a copy that runs at another speed drifts as the film goes on)."""
    if not points:
        return cues
    (t1, o1), (t2, o2) = points[0], points[-1]
    move = (lambda t: o1) if t2 == t1 else (lambda t: o1 + (o2 - o1) * (t - t1) / (t2 - t1))
    return [(start + move(start), end + move(start), text) for start, end, text in cues]


def sync_fit(points):
    """From measured (film time, move) points: how to move the subtitles. One move for all
    while they agree (within 0.6 s); a drift only when three or more lie on one line, since
    a single odd measure is likelier than a film running at another speed. Nothing when the
    move is too small to matter."""
    moves = sorted(m for _, m in points)
    if moves[-1] - moves[0] > 0.6 and len(points) >= 3:
        n = len(points)
        mt, mm = sum(t for t, _ in points) / n, sum(m for _, m in points) / n
        slope = sum((t - mt) * (m - mm) for t, m in points) / sum((t - mt) ** 2 for t, _ in points)
        if all(abs(mm + slope * (t - mt) - m) <= 0.4 for t, m in points):
            first, last = points[0][0], points[-1][0]
            return [(first, round(mm + slope * (first - mt), 2)), (last, round(mm + slope * (last - mt), 2))]
    move = moves[len(moves) // 2] if moves[-1] - moves[0] <= 0.6 or len(points) >= 3 else points[0][1]
    return [(points[0][0], move)] if abs(move) >= 0.5 else []


def speech_energy(raw, rate=8000, step=0.05):
    """From mono 16-bit sound (voice band only): per `step` seconds, how far its loudness
    stands above the 6 s around it. Speech comes and goes; music and noise mostly carry on."""
    a = array("h")
    a.frombytes(raw[: len(raw) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    n = int(rate * step)
    e = [math.log10(1e-3 + sum(x * x for x in a[i:i + n]) / n) for i in range(0, len(a) - n + 1, n)]
    k, pre = int(3 / step), [0.0]
    for v in e:
        pre.append(pre[-1] + v)
    out = []
    for i, v in enumerate(e):
        lo, hi = max(0, i - k), min(len(e), i + k)
        out.append(v - (pre[hi] - pre[lo]) / (hi - lo))
    return out


def subtitle_shift(energy, spans, step=0.05, reach=90.0):
    """How far subtitle `spans` ((start, end), on the same clock as `energy`) should move to
    sit on the speech: the move, its correlation, and the best correlation more than 2 s
    away from it (a clear answer stands well above that). Each try costs only a sum per
    line, from running totals."""
    n = len(energy)
    if n < 200:
        return None
    pre = [0.0]
    for v in energy:
        pre.append(pre[-1] + v)
    mean = pre[-1] / n
    sx = math.sqrt(sum((v - mean) ** 2 for v in energy))
    merged = []
    for a, b in sorted((a, b) for a, b in spans if b > -reach and a < n * step + reach):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if not merged or not sx:
        return None
    scores, tries = [], int(reach / step)
    for j in range(-tries, tries + 1):
        d, total, k = j * step, 0.0, 0
        for a, b in merged:
            lo = min(n, max(0, round((a + d) / step)))
            hi = min(n, max(0, round((b + d) / step)))
            if hi > lo:
                total += pre[hi] - pre[lo]
                k += hi - lo
        r = (total - k * mean) / (sx * math.sqrt(k - k * k / n)) if 0 < k < n else 0.0
        scores.append((r, round(d, 2)))
    r, d = max(scores)
    runner_up = max((x for x, y in scores if abs(y - d) > 2), default=0.0)
    return d, r, runner_up


def retime(cues, offset):
    """Cues for a copy of the video that starts `offset` seconds into it, as plain text
    lines (markup such as <i> and {\\an8} taken out, and line breaks written as <br> or
    \\N made real ones): the TV draws them itself. A player showing a second language
    holds every cue twice when both are the same; the TV shows one line at a time, so
    the repeat goes."""
    out, seen = [], set()
    for start, end, text in cues:
        text = re.sub(r"<br\s*/?>|\\[Nn]", "\n", text, flags=re.I)
        text = html.unescape(re.sub(r"<[^>]*>|\{[^}]*\}", "", text))
        text = "\n".join(line.strip() for line in text.split("\n") if line.strip())
        if (start, end, text) in seen or ADVERT.search(text):
            continue
        seen.add((start, end, text))
        if end > offset and text:
            out.append([round(max(0.0, start - offset), 2), round(end - offset, 2), text])
    return out


# Lite mode's pages, compiled from the rendered page by the laptop's browser.
LITE_COMPILE_JS = (Path(__file__).parent / "lite_compile.js").read_text()

# Describes the focused field after a click, so the channel can pop up its keyboard.
FOCUSED_FIELD_JS = r"""(() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  if (!e) return null;
  // Focus inside a frame from another site: the server asks that frame instead.
  if (e.tagName === 'IFRAME') return {frame: true};
  if (window !== top && !document.hasFocus()) return null;
  const type = (e.type || '').toLowerCase();
  const nonText = ['button','submit','checkbox','radio','range','color','file','image','reset','hidden'];
  const editable = e.isContentEditable || e.tagName === 'TEXTAREA' ||
                   (e.tagName === 'INPUT' && !nonText.includes(type));
  if (!editable || e.disabled || e.readOnly) return null;
  const label = e.getAttribute('aria-label') || e.placeholder || e.name || '';
  // Google, Bing and Yandex search boxes are one-row textareas where Enter searches.
  const search = e.getAttribute('role') === 'combobox' || !!e.closest('[role=search]') ||
                 ['search', 'go', 'send'].includes(e.enterKeyHint);
  return {kind: e.isContentEditable ? 'text' : (type || 'text'),
          value: e.isContentEditable ? e.innerText : (e.value || ''),
          label: label.slice(0, 80),
          multiline: (e.tagName === 'TEXTAREA' || e.isContentEditable) && !search};
})()"""

# The page shown on launch and by "Start page": big targets for a remote-driven cursor.
START_HTML = """<!doctype html>
<html lang="en-GB"><head><meta charset="utf-8"><meta name="referrer" content="no-referrer"><title>Start</title>
<style>
:root { --base:#1a141b; --surface:#251d26; --raised:#2f2530; --line:#3b2f3a; --text:#f0e4d4; --muted:#b5a698; --amber:#e89b5e; }
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; color: var(--text); font-family: Inter, system-ui, sans-serif;
  background: radial-gradient(900px 480px at 50% -12%, #43291f 0%, var(--base) 62%) fixed, var(--base); }
main { max-width: 880px; margin: 0 auto; padding: 30px 28px 24px; }
.clock { font-size: 54px; font-weight: 600; letter-spacing: -1.5px; line-height: 1; }
.date { color: var(--muted); font-size: 17px; margin-top: 8px; }
form { margin: 22px 0 26px; position: relative; }
form svg { position: absolute; left: 22px; top: 50%; transform: translateY(-50%); }
input { width: 100%; font: 500 21px Inter, system-ui, sans-serif; color: var(--text); padding: 17px 24px 17px 58px;
  border-radius: 999px; border: 1px solid var(--line); background: var(--surface); outline: none; }
input::placeholder { color: var(--muted); }
input:hover, input:focus { border-color: var(--amber); box-shadow: 0 0 0 4px rgba(232,155,94,.18); }
h2 { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .1em; margin: 0 0 14px 4px; }
.grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }
a.tile { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 16px 8px 14px; border-radius: 20px;
  background: var(--surface); border: 1px solid var(--line); color: var(--text); text-decoration: none; font-size: 15px; font-weight: 500;
  transition: background .12s, border-color .12s, transform .12s; }
a.tile:hover { background: var(--raised); border-color: var(--amber); transform: translateY(-2px); }
.icon { width: 54px; height: 54px; border-radius: 14px; background: #f6efe6; display: grid; place-items: center; }
.icon img { width: 34px; height: 34px; }
.head { display: flex; align-items: baseline; justify-content: space-between; margin: 24px 4px 12px; }
.head h2 { margin: 0; }
.head a { color: var(--amber); font-size: 15px; font-weight: 600; text-decoration: none; padding: 4px 10px; border-radius: 999px; }
.head a:hover { background: var(--raised); }
.recent { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 14px; }
a.page { display: flex; align-items: center; gap: 12px; min-width: 0; padding: 9px 14px; border-radius: 16px;
  background: var(--surface); border: 1px solid var(--line); color: var(--text); text-decoration: none; }
a.page:hover { background: var(--raised); border-color: var(--amber); }
.letter { flex: none; width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center;
  font-size: 16px; font-weight: 700; color: #fff; }
.page span:last-child { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; font-size: 15px; font-weight: 500; }
.tip { margin-top: 20px; text-align: center; color: var(--muted); font-size: 14px; }
.tip b { color: var(--text); font-weight: 600; }
</style></head>
<body><main>
  <div class="clock" id="clock"></div>
  <div class="date" id="date"></div>
  <form id="f" autocomplete="off">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#e89b5e" stroke-width="2.4" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/></svg>
    <input id="q" type="search" placeholder="Search or enter address" aria-label="Search or enter address">
  </form>
  <h2>Favourites</h2>
  <div class="grid">%TILES%</div>
  %RECENT%
  <p class="tip">Press <b>Play/Pause</b> to search from any page, <b>&#x2731;</b> for the menu, and <b>Back</b> to go back.</p>
</main>
<script>
const SEARCH = %SEARCH%;
function tick() {
  const d = new Date();
  document.getElementById('clock').textContent = d.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
  document.getElementById('date').textContent = d.toLocaleDateString('en-GB', {weekday: 'long', day: 'numeric', month: 'long'});
}
tick(); setInterval(tick, 15000);
document.getElementById('f').addEventListener('submit', e => {
  e.preventDefault();
  const q = document.getElementById('q').value.trim();
  if (!q) return;
  location.href = /^[a-z][a-z0-9+.-]*:\\/\\//i.test(q) ? q
    : (!/\\s/.test(q) && /^[^\\s\\/]+\\.[a-z]{2,}(:\\d+)?(\\/.*)?$/i.test(q)) ? 'https://' + q
    : SEARCH.replace('{}', encodeURIComponent(q));
});
</script></body></html>"""
FAVOURITES = [
    ("YouTube", "https://www.youtube.com"), ("BBC News", "https://www.bbc.co.uk/news"),
    ("BBC Sport", "https://www.bbc.co.uk/sport"), ("BBC Weather", "https://www.bbc.co.uk/weather"),
    ("Wikipedia", "https://en.wikipedia.org"), ("Reddit", "https://www.reddit.com"),
    ("Twitch", "https://www.twitch.tv"), ("Google Maps", "https://www.google.com/maps"),
]
HISTORY_HTML = """<!doctype html>
<html lang="en-GB"><head><meta charset="utf-8"><meta name="referrer" content="no-referrer"><title>History</title>
<style>
:root { --base:#1a141b; --surface:#251d26; --raised:#2f2530; --line:#3b2f3a; --text:#f0e4d4; --muted:#b5a698; --amber:#e89b5e; }
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; color: var(--text); font-family: Inter, system-ui, sans-serif;
  background: radial-gradient(900px 480px at 50% -12%, #43291f 0%, var(--base) 62%) fixed, var(--base); }
main { max-width: 880px; margin: 0 auto; padding: 30px 28px 48px; }
header { display: flex; align-items: center; gap: 16px; }
h1 { flex: 1; margin: 0; font-size: 44px; font-weight: 600; letter-spacing: -1.2px; }
button { font: 600 16px Inter, system-ui, sans-serif; color: var(--text); background: var(--surface);
  border: 1px solid var(--line); border-radius: 999px; padding: 13px 24px; cursor: pointer; }
button:hover { border-color: var(--amber); }
button.armed { background: var(--amber); border-color: var(--amber); color: var(--base); }
form { margin: 22px 0 6px; position: relative; }
form svg { position: absolute; left: 22px; top: 50%; transform: translateY(-50%); }
input { width: 100%; font: 500 20px Inter, system-ui, sans-serif; color: var(--text); padding: 15px 24px 15px 58px;
  border-radius: 999px; border: 1px solid var(--line); background: var(--surface); outline: none; }
input::placeholder { color: var(--muted); }
input:hover, input:focus { border-color: var(--amber); box-shadow: 0 0 0 4px rgba(232,155,94,.18); }
h2 { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .1em; margin: 26px 0 6px 16px; }
a.row { display: flex; align-items: center; gap: 16px; padding: 9px 16px; border-radius: 16px; color: var(--text); text-decoration: none; }
a.row:hover { background: var(--raised); box-shadow: inset 0 0 0 1px var(--amber); }
.letter { flex: none; width: 38px; height: 38px; border-radius: 11px; display: grid; place-items: center;
  font-size: 17px; font-weight: 700; color: #fff; }
.text { flex: 1; min-width: 0; }
.title, .host { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.title { font-size: 18px; font-weight: 500; }
.host { font-size: 14px; color: var(--muted); margin-top: 2px; }
.time { flex: none; font-size: 15px; color: var(--muted); font-variant-numeric: tabular-nums; }
.empty { text-align: center; color: var(--muted); margin-top: 64px; font-size: 17px; }
</style></head>
<body><main>
  <header><h1>History</h1><button id="clear" type="button">Clear history</button></header>
  <form id="f" autocomplete="off">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#e89b5e" stroke-width="2.4" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/></svg>
    <input id="q" type="search" placeholder="Search your history" aria-label="Search your history">
  </form>
  <div id="list"></div>
  <p class="empty" id="empty"></p>
</main>
<script>
const ENTRIES = %ENTRIES%, TOKEN = %TOKEN%;
const list = document.getElementById('list'), q = document.getElementById('q');
const empty = document.getElementById('empty'), clear = document.getElementById('clear');
const hostOf = u => { try { return new URL(u).hostname.replace(/^www\\./, ''); } catch (e) { return u; } };
const hue = s => { let h = 0; for (const c of s) h = (h * 31 + c.codePointAt(0)) % 360; return h; };
// The site's own name: wikipedia in en.wikipedia.org, bbc in bbc.co.uk.
const siteName = host => {
  const p = host.split('.');
  if (p.length < 2) return host;
  const short = p.length > 2 && p[p.length - 1].length === 2 && /^(co|com|org|net|ac|gov|edu|ltd|plc|me)$/.test(p[p.length - 2]);
  return p[p.length - (short ? 3 : 2)];
};
function day(t) {
  const d = new Date(t * 1000), today = new Date();
  today.setHours(0, 0, 0, 0);
  const ago = Math.round((today - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
  if (ago <= 0) return 'Today';
  if (ago === 1) return 'Yesterday';
  return d.toLocaleDateString('en-GB', {weekday: 'long', day: 'numeric', month: 'long',
    year: d.getFullYear() === today.getFullYear() ? undefined : 'numeric'});
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
// Titles come from websites, so they only ever go in as text.
function render() {
  const words = q.value.trim().toLowerCase();
  list.textContent = '';
  let heading = null, shown = 0;
  for (const e of ENTRIES) {
    if (words && !(e.title + ' ' + e.url).toLowerCase().includes(words)) continue;
    const label = day(e.t);
    if (label !== heading) { list.append(el('h2', '', label)); heading = label; }
    const host = hostOf(e.url), name = siteName(host), a = el('a', 'row');
    const letter = el('span', 'letter', (name[0] || '?').toUpperCase());
    a.href = e.url;
    letter.style.background = `hsl(${hue(name)} 42% 40%)`;
    const text = el('span', 'text');
    text.append(el('div', 'title', e.title || host), el('div', 'host', host));
    a.append(letter, text, el('span', 'time', new Date(e.t * 1000).toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'})));
    list.append(a);
    shown++;
  }
  empty.textContent = shown ? '' : words ? 'Nothing in your history matches \\u201c' + q.value.trim() + '\\u201d.'
    : 'Pages you visit will be listed here.';
  clear.hidden = !ENTRIES.length;
}
q.addEventListener('input', render);
document.getElementById('f').addEventListener('submit', e => e.preventDefault());
// Two presses, since a dialog can't ask on the TV.
let armed = 0;
clear.addEventListener('click', async () => {
  if (Date.now() - armed > 5000) {
    armed = Date.now();
    clear.textContent = 'Press again to clear';
    clear.classList.add('armed');
    setTimeout(() => { if (Date.now() - armed >= 5000) { clear.textContent = 'Clear history'; clear.classList.remove('armed'); } }, 5050);
    return;
  }
  const r = await fetch('/history/clear', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                           body: JSON.stringify({token: TOKEN})});
  if (r.ok) { ENTRIES.length = 0; q.value = ''; render(); }
});
render();
</script></body></html>"""
HISTORY_DAYS = 90
HISTORY_MAX = 3000
# Brave's own record of the same pages, wiped (when it isn't running) on Clear history.
BRAVE_HISTORY = ("History", "History-journal", "Visited Links", "Top Sites", "Top Sites-journal")


def site_name(host):
    """The site's own name, for its letter badge: wikipedia in en.wikipedia.org, bbc in
    bbc.co.uk. The history page works it out the same way."""
    p = host.split(".")
    if len(p) < 2:
        return host
    short = len(p) > 2 and len(p[-1]) == 2 and p[-2] in ("co", "com", "org", "net", "ac", "gov", "edu", "ltd", "plc", "me")
    return p[-3 if short else -2]


def letter_hue(name):
    h = 0
    for c in name:
        h = (h * 31 + ord(c)) % 360
    return h


class History:
    """Pages the full browser showed, newest first, one entry per address: going back to
    a page moves it to the top. Kept in this laptop's private data (mode 600), for 90 days."""

    def __init__(self, path):
        self.path = path
        self.entries = []               # {"url", "title", "t"}
        self.last = None                # (tab, time) the newest entry was added
        self.saver = None
        try:
            data = json.loads(path.read_text())
            self.entries = [e for e in data.get("entries", [])
                            if isinstance(e, dict) and str(e.get("url", "")).startswith(("http://", "https://"))]
        except FileNotFoundError:
            self.entries = self.from_brave(DATA / "profile")
            if self.entries:
                log.info("history: %d pages brought over from the browser's own history", len(self.entries))
                self.save()
        except (ValueError, AttributeError):
            pass
        self._trim()

    @classmethod
    def from_brave(cls, profile):
        """The pages visited before this list existed, from Brave's own database (read
        from a private copy: Brave keeps the file locked while it runs)."""
        source = profile / "Default" / "History"
        if not source.exists():
            return []
        copy = DATA / "history-import.tmp"
        try:
            with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(source.read_bytes())
            db = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
            try:
                rows = db.execute("SELECT url, title, last_visit_time FROM urls WHERE hidden = 0 "
                                  "ORDER BY last_visit_time DESC LIMIT ?", (HISTORY_MAX * 2,)).fetchall()
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            return []
        finally:
            copy.unlink(missing_ok=True)
        entries, seen = [], set()
        for url, title, t in rows:
            if not url.startswith(("http://", "https://")) or url.startswith("http://127.0.0.1"):
                continue
            key = cls.key(url)
            if key in seen:
                continue
            seen.add(key)
            entries.append({"url": url, "title": cls.clean_title(url, title or ""),
                            "t": round(t / 1e6 - 11644473600)})   # Brave counts microseconds from 1601
        return entries

    @staticmethod
    def clean_title(url, title):
        bare = re.sub(r"^https?://", "", url).rstrip("/")
        return "" if title.rstrip("/") in (url, bare) else title

    @staticmethod
    def key(url):
        return url.split("#", 1)[0]

    def visit(self, url, title, tab=None):
        if not url.startswith(("http://", "https://")):
            return
        title = self.clean_title(url, title)   # the browser shows the address until a page names itself
        key, top, now = self.key(url), (self.entries[0] if self.entries else None), time.time()
        if top and self.key(top["url"]) == key:
            if (title and title != top["title"]) or url != top["url"]:
                top["title"] = title or top["title"]
                top["url"] = url
                self._save_soon()
            return
        if top and not top["title"] and self.last and self.last[0] == tab and now - self.last[1] < 3:
            self.entries.pop(0)         # a redirect on the way here, not a page anyone saw
        self.entries = [e for e in self.entries if self.key(e["url"]) != key]
        self.entries.insert(0, {"url": url, "title": title, "t": round(now)})
        self.last = (tab, now)
        self._trim()
        self._save_soon()

    def recent(self, n):
        return [e for e in self.entries if e["title"]][:n]

    def clear(self):
        self.entries, self.last = [], None
        self.save()
        flag = DATA / "wipe-brave-history"
        flag.touch()
        os.chmod(flag, 0o600)

    def _trim(self):
        oldest = time.time() - HISTORY_DAYS * 86400
        self.entries = [e for e in self.entries[:HISTORY_MAX] if e.get("t", 0) >= oldest]

    def _save_soon(self):
        if self.saver is None:
            self.saver = asyncio.get_running_loop().call_later(2, self.save)

    def save(self):
        if self.saver is not None:
            self.saver.cancel()
            self.saver = None
        tmp = self.path.with_name(self.path.name + ".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"entries": self.entries}, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    @staticmethod
    def wipe_brave(profile):
        """Brave keeps its own list of the same pages; Clear history takes that too, at the
        next start, since Brave holds the files open while it runs."""
        flag = DATA / "wipe-brave-history"
        if flag.exists():
            for name in BRAVE_HISTORY:
                (profile / "Default" / name).unlink(missing_ok=True)
            flag.unlink(missing_ok=True)


class CDPError(Exception):
    pass


def load_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    except FileNotFoundError:
        pass
    if not cfg["browser"]:
        cfg["browser"] = next((b for b in BROWSERS if shutil.which(b)), "")
    if not cfg["browser"]:
        raise SystemExit("No Chromium-based browser found; install Brave, Chromium or Google Chrome.")
    return cfg


def save_setting(key, value):
    """Changes one setting in config.json, which stays private: it also holds the
    developer password."""
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (FileNotFoundError, ValueError):
        data = {}
    data[key] = value
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def local_ip_for(remote):
    """The address of this machine on the route to `remote`."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((remote, 9))
        return s.getsockname()[0]


def shrink_image(data, width):
    """A page image at the width Lite mode shows it, as JPEG (or PNG where it's see-through):
    quick for a Roku to decode, whatever the site sent (WebP, AVIF, huge photos)."""
    with Image.open(io.BytesIO(data)) as im:
        im.seek(0)
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        if im.width > width:
            im.thumbnail((width, width * 4))
        out = io.BytesIO()
        if im.mode == "RGBA" and im.getextrema()[3][0] < 255:
            im.save(out, "PNG")
            return out.getvalue(), "image/png"
        im.convert("RGB").save(out, "JPEG", quality=82)
        return out.getvalue(), "image/jpeg"


class FrameCoder:
    """Turns screenshots into what the TV loads: a full picture (the base), or just the
    rectangle that changed since the base (a patch) when that's small, so a hovered link
    or a typed letter costs the Roku a few kilobytes instead of a whole screen. While the
    page is moving, bases go out quickly at lower quality; once it rests, sharpen() sends
    the same picture again at full quality, so text being read stays crisp.

    Patches are always against the base, never against each other, so the TV can skip
    any number of frames and still only ever needs the base plus the latest patch."""

    PATCH_AREA = 0.3                # beyond this share of the screen, a new base is quicker
    KEEP = 4                        # recent frames kept, so a request for one finds it

    def __init__(self):
        self.base = None            # (frame number, image) the TV is building on
        self.sharp = True           # the base went out at full quality
        self.latest = None          # the newest screenshot, decoded
        self.bases = {}             # frame number -> JPEG
        self.patches = {}           # frame number -> ((x, y, w, h), JPEG)

    def add(self, png, n, fast):
        """Takes screenshot number n. Returns "base", "patch", or None if nothing changed."""
        img = Image.open(io.BytesIO(png)).convert("RGB")
        self.latest = img
        if self.base is not None and self.base[1].size == img.size:
            box = ImageChops.difference(self.base[1], img).getbbox()
            if box is None:
                return "base"           # back to exactly the base: the patch goes
            x0, y0 = box[0] // 16 * 16, box[1] // 16 * 16
            x1, y1 = min(img.width, -(-box[2] // 16) * 16), min(img.height, -(-box[3] // 16) * 16)
            if (x1 - x0) * (y1 - y0) <= self.PATCH_AREA * img.width * img.height:
                self._keep(self.patches, n, ((x0, y0, x1 - x0, y1 - y0),
                                             self._jpeg(img.crop((x0, y0, x1, y1)), sharp=True)))
                return "patch"
        self._set_base(n, img, sharp=not fast)
        return "base"

    def sharpen(self, n):
        """The resting page as a full-quality base, if the last one went out fast."""
        if self.sharp or self.latest is None:
            return False
        self._set_base(n, self.latest, sharp=True)
        return True

    def _set_base(self, n, img, sharp):
        self.base, self.sharp = (n, img), sharp
        self._keep(self.bases, n, self._jpeg(img, sharp))

    def _keep(self, store, n, item):
        store[n] = item
        while len(store) > self.KEEP:
            store.pop(next(iter(store)))

    @staticmethod
    def _jpeg(img, sharp):
        out = io.BytesIO()
        if sharp:   # full colour detail, so coloured text stays crisp
            img.save(out, "JPEG", quality=JPEG_QUALITY, subsampling=0)
        else:       # about a third the time and size, for pictures on screen a moment
            img.save(out, "JPEG", quality=72, subsampling=2)
        return out.getvalue()


def die_with_parent():
    """Runs in the browser's child process: if this service dies, so does the browser."""
    ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def kill_stale_browser(profile):
    """A browser left over from a crash holds the profile; a new one would just hand off to it."""
    try:
        pid = int(os.readlink(profile / "SingletonLock").rsplit("-", 1)[1])
    except (OSError, ValueError, IndexError):
        return
    try:
        if str(profile) in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace"):
            log.info("stopping leftover browser %d", pid)
            os.kill(pid, signal.SIGTERM)
            time.sleep(1)
    except (OSError, ProcessLookupError):
        pass


def youtube_id(url):
    u = urlparse(url)
    host = (u.hostname or "").removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        return u.path.strip("/").split("/")[0] or None
    if host.endswith("youtube.com"):
        if u.path == "/watch":
            return parse_qs(u.query).get("v", [None])[0]
        m = re.match(r"^/(?:shorts|live|embed)/([\w-]{6,})", u.path)
        return m and m.group(1)
    return None


def dailymotion_id(url):
    u = urlparse(url)
    host = (u.hostname or "").removeprefix("www.")
    if host == "dai.ly":
        return u.path.strip("/").split("/")[0] or None
    if host.endswith("dailymotion.com"):
        m = re.match(r"^/(?:embed/)?video/([a-z0-9]+)", u.path)
        return m.group(1) if m else parse_qs(u.query).get("video", [None])[0]
    return None


def hls_choice(text, base):
    """From an HLS master playlist: the best picture up to 1080p (H.264 if there's a
    choice) and its stereo AAC soundtrack when that's a separate playlist. Fed the whole
    master, ffmpeg reads every variant and falls far behind real time."""
    def attrs(line):
        return {k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1])}
    lines = [ln.strip() for ln in text.splitlines()]
    variants, audio = [], {}
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            uri = next((ln for ln in lines[i + 1:] if ln and not ln.startswith("#")), None)
            if uri:
                variants.append((attrs(line), urljoin(base, uri)))
        elif line.startswith("#EXT-X-MEDIA:"):
            a = attrs(line)
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                audio.setdefault(a.get("GROUP-ID"), []).append(a)
    if not variants:
        return base, None

    def score(v):
        a = v[0]
        height = int((a.get("RESOLUTION", "0x0").split("x") + ["0"])[1] or 0)
        codecs = a.get("CODECS", "")
        return (height <= 1080, "mp4a" in codecs or "AUDIO" not in a, "avc1" in codecs,
                height if height <= 1080 else -height, int(a.get("BANDWIDTH", 0)))
    best, uri = max(variants, key=score)
    group = audio.get(best.get("AUDIO"))
    if not group:
        return uri, None
    track = max(group, key=lambda a: (a.get("DEFAULT") == "YES", a.get("LANGUAGE", "").startswith("en")))
    return uri, urljoin(base, track["URI"])


def carry_query(child, parent):
    """A variant of a tokened master playlist, with the master's token if it has none."""
    c, p = urlparse(child), urlparse(parent)
    if c.query or not p.query or c.netloc != p.netloc:
        return child
    return child + "?" + p.query


def with_query(text, url):
    """A media playlist with every part (segments, keys, init sections) made absolute and
    given the playlist's own query when it has none."""
    def fix(uri):
        full = urljoin(url, uri)
        return carry_query(full, url)
    out = []
    for line in text.splitlines():
        if line and not line.startswith("#"):
            line = fix(line.strip())
        elif line.startswith(("#EXT-X-KEY", "#EXT-X-MAP", "#EXT-X-SESSION-KEY")):
            line = re.sub(r'URI="([^"]+)"', lambda mm: f'URI="{fix(mm.group(1))}"', line)
        out.append(line)
    return "\n".join(out) + "\n"


MEDIA_PARTS = {".ts", ".m2t", ".m2ts", ".mts", ".mpegts", ".mpg", ".mpeg", ".m4s", ".mp4", ".m4v", ".m4a",
               ".mov", ".cmfv", ".cmfa", ".fmp4", ".aac", ".ac3", ".ec3", ".eac3", ".mp3", ".vtt", ".webvtt"}


def disguised(uri):
    """A playlist part not named as media (page-3.html, 1YpVj….jpg): players that hide
    their stream dress the parts up as something else, sometimes a real picture with the
    video after it. ffmpeg refuses those names and can't see past a picture."""
    return Path(urlparse(uri).path).suffix.lower() not in MEDIA_PARTS


def media_start(data, final=False):
    """Where the video starts in a part that may come after a disguise: the first MPEG-TS
    packet (0x47 every 188 bytes, 8 packets running) or fragmented-MP4 box. None while
    more data is needed to tell; at the end (`final`), 0 if nothing was found."""
    if data[:1] == b"\x47" and all(data[k * 188:k * 188 + 1] in (b"\x47", b"") for k in range(8)):
        return 0
    at = data.find(b"\x47")
    while at != -1:
        run = [data[at + k * 188:at + k * 188 + 1] for k in range(8)]
        if all(x == b"\x47" for x in run):
            return at
        if b"" in run and all(x in (b"\x47", b"") for x in run) and not final:
            return None             # might be the start; wait for more
        at = data.find(b"\x47", at + 1)
    for box in (b"ftyp", b"styp", b"moof"):
        at = data.find(box)
        if at >= 4 and 8 <= int.from_bytes(data[at - 4:at], "big") < 1 << 26:
            return at - 4
    return 0 if final else None


def format_for(path_or_url):
    return EXT_FORMAT.get(Path(urlparse(str(path_or_url)).path).suffix.lower())


class Browser:
    def __init__(self, cfg):
        self.cfg = cfg
        saved = self._saved()
        self.zoom = saved.get("zoom", cfg["zoom"])
        if saved.get("v") != 2 and self.zoom == 1.25:
            self.zoom = cfg["zoom"]     # 125% was the default before v1.3.1; it made pages look zoomed in
        self.scale = 1.0                # TV pixels per channel coordinate: 1.5 on 1080p Rokus
        self.http = None                # aiohttp session for ECP and Roku checks
        self.proc = None
        self.cdp = None                 # aiohttp session owning the CDP websocket
        self.ws = None
        self.msg_id = 0
        self.pending = {}
        self.lock = asyncio.Lock()
        self.ua = None
        self.tabs = []                  # page target ids, last one is shown
        self.sessions = {}              # target id -> CDP session id
        self.info = {}                  # target id -> {"url", "title"}
        self.history = {}               # target id -> navigation history
        self.media = {}                 # target id -> playable streams seen on the page
        self.frames = {}                # session of an embedded frame -> its page's target id
        self.private_contexts = set()   # browser contexts whose tabs never reach the TV
        self.listeners = {}             # session -> callback(method, params), for those tabs
        self.request_headers = {}       # (session, request id) -> headers that matter for replaying it
        self.maybe_lists = {}           # (session, request id) -> (target, url): text that may be a playlist
        self.relays = {}                # name -> playlist, parts and headers this laptop serves to ffmpeg (see _relay)
        self.last_click = 0.0           # videos only go to the TV's player when the user started them
        self.handoff = None             # the page video now playing in the TV's player
        self.declined = set()           # page videos the viewer came back from (Back)
        self.handing = asyncio.Lock()   # pages often announce "playing" twice at once
        self.playing = None             # (target, session, details) of the media last started
        self.no_handoff = set()         # streams the TV's player couldn't play
        self.synced = {}                # (stream, subtitles) -> how to move them onto the speech
        self.loading = set()
        self.frame_no = 0
        self.coder = FrameCoder()
        self.base_no = 0                # frame number of the TV's current full picture
        self.patch = None               # (x, y, w, h) of the current frame's patch, if it's one
        self.scroll_id = 0              # the TV numbers its scrolls; the last one dispatched
        self.scroll_y = (0, 0)          # (position, furthest) of the page's scroll, in TV pixels
        self.frame_scroll = 0           # ...and the last one the current frame includes
        self.last_input = 0.0           # scrolling, typing: frames go out fast meanwhile
        self.asked = False              # the viewer has clicked, typed or gone somewhere
        self.png = b""
        self.links = []                 # clickable rects for the current frame, in 1280x720 coordinates
        self.state_ver = 0
        self.action = None              # one-shot instruction for the channel
        self.changed = asyncio.Condition()
        self.dirty = False
        self.capturing = False
        self.shot_lock = asyncio.Lock()  # mouse events wait while a screenshot is taken
        self.last_capture = 0.0
        self.paused = False
        self.stopping = False
        self.last_activity = time.monotonic()
        self.roku_ip = cfg.get("roku") or ""
        self.roku_cache = {}
        self.files = {}                 # token -> local file being played on the TV
        self.boot = secrets.token_hex(3)  # lets the channel tell frames from a previous run apart
        self.visits = History(DATA / "history.json")
        self.history_token = secrets.token_urlsafe(16)  # only the history page itself may clear it

    # ---- lifecycle -------------------------------------------------------

    @property
    def running(self):
        return self.ws is not None and not self.ws.closed

    @property
    def active(self):
        return self.tabs[-1] if self.tabs else None

    async def ensure(self):
        self.last_activity = time.monotonic()
        async with self.lock:
            if not self.running:
                await self._start()
        if self.paused:
            await self._resume()

    async def _start(self):
        profile = DATA / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        port_file = profile / "DevToolsActivePort"
        port_file.unlink(missing_ok=True)
        kill_stale_browser(profile)
        History.wipe_brave(profile)
        # Brave would reopen every old tab; we restore just the last page ourselves.
        shutil.rmtree(profile / "Default" / "Sessions", ignore_errors=True)
        args = [
            self.cfg["browser"], "--headless", f"--user-data-dir={profile}",
            "--remote-debugging-port=0", "--password-store=basic", "--no-first-run",
            "--no-default-browser-check", "--mute-audio", "--disable-smooth-scrolling",
            "--hide-scrollbars", f"--window-size={W},{H}", "about:blank",
        ]
        log.info("starting %s", self.cfg["browser"])
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            preexec_fn=die_with_parent)
        for _ in range(100):
            if port_file.exists() and len(port_file.read_text().splitlines()) >= 2:
                break
            await asyncio.sleep(0.1)
        else:
            self.proc.kill()
            raise CDPError("browser did not start")
        port, path = port_file.read_text().splitlines()[:2]
        self.cdp = aiohttp.ClientSession()
        self.ws = await self.cdp.ws_connect(f"ws://127.0.0.1:{port}{path}", max_msg_size=0)
        asyncio.create_task(self._reader())
        self.tabs, self.sessions, self.info, self.history, self.media = [], {}, {}, {}, {}
        self.loading.clear()
        version = await self.call("Browser.getVersion")
        self.ua = version["userAgent"].replace("HeadlessChrome", "Chrome")
        self.major = re.search(r"Chrome/(\d+)", self.ua).group(1)
        await self.call("Browser.setDownloadBehavior", {"behavior": "deny"})
        await self.call("Target.setDiscoverTargets", {"discover": True})
        for _ in range(50):
            if self.active and self.active in self.sessions:
                break
            await asyncio.sleep(0.1)
        self.paused = False
        await self.navigate(self._saved_url() or self.home_url())

    async def stop(self):
        if not self.running:
            return
        log.info("closing browser")
        self.stopping = True
        self._save_session()
        try:
            await self.call("Browser.close", timeout=3)
        except Exception:
            pass
        if self.proc:
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        await self.ws.close()
        await self.cdp.close()
        self.stopping = False

    async def pause(self):
        """Stop capturing while nobody is watching."""
        if self.running and not self.paused and self.active:
            self.paused = True
            try:
                await self.page("Page.stopScreencast")
            except Exception:
                pass

    async def _resume(self):
        self.paused = False
        if self.active:
            await self._start_screencast(self.active)

    def _saved(self):
        try:
            return json.loads((DATA / "session.json").read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _saved_url(self):
        return self._saved().get("url")

    def _save_session(self):
        url = self.info.get(self.active, {}).get("url", "") or self._saved_url() or ""
        if url.startswith(("http://", "https://")):
            # Private, like the browser profile: the last page visited is browsing history.
            path = DATA / "session.json"
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump({"url": url, "zoom": self.zoom, "v": 2}, f)
            os.chmod(path, 0o600)

    # ---- CDP plumbing ----------------------------------------------------

    async def call(self, method, params=None, session=None, timeout=15):
        if not self.running:
            raise CDPError("browser not running")
        self.msg_id += 1
        mid = self.msg_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = asyncio.get_running_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send_str(json.dumps(msg))
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(mid, None)

    async def page(self, method, params=None, **kw):
        return await self.call(method, params, self.sessions[self.active], **kw)

    async def _reader(self):
        ws = self.ws
        try:
            async for m in ws:
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                d = json.loads(m.data)
                if "id" in d:
                    fut = self.pending.get(d["id"])
                    if fut and not fut.done():
                        if "error" in d:
                            fut.set_exception(CDPError(d["error"].get("message")))
                        else:
                            fut.set_result(d.get("result", {}))
                else:
                    try:
                        self._event(d.get("method"), d.get("params", {}), d.get("sessionId"))
                    except Exception:
                        log.exception("handling %s", d.get("method"))
        finally:
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(CDPError("browser closed"))
            log.info("browser connection closed")

    def _target_for(self, session):
        for tid, sid in self.sessions.items():
            if sid == session:
                return tid
        return None

    def _event(self, method, p, session):
        """Runs inside the reader, so anything that calls CDP goes in a task."""
        if session in self.listeners:
            self.listeners[session](method, p)
            return
        if method == "Target.targetCreated":
            t = p["targetInfo"]
            if t.get("browserContextId") in self.private_contexts:
                return
            if t["type"] == "page" and not t["url"].startswith(("chrome-extension:", "brave:", "chrome:")):
                self.info[t["targetId"]] = {"url": t["url"], "title": t["title"]}
                asyncio.create_task(self._adopt(t["targetId"]))
        elif method == "Target.targetDestroyed":
            asyncio.create_task(self._forget(p["targetId"]))
        elif method == "Target.targetInfoChanged":
            t = p["targetInfo"]
            if t["targetId"] in self.info:
                self.info[t["targetId"]] = {"url": t["url"], "title": t["title"]}
                self._note_visit(t["targetId"])
                if t["targetId"] == self.active:
                    self._save_session()
                    self.bump()
            return
        if method == "Target.attachedToTarget":
            owner = self._target_for(session) or self.frames.get(session)
            if owner and p["targetInfo"]["type"] == "iframe":
                self.frames[p["sessionId"]] = owner
                asyncio.create_task(self._watch(p["sessionId"]))
            return
        if method == "Target.detachedFromTarget":
            self.frames.pop(p.get("sessionId"), None)
            return
        tid = self._target_for(session) if session else None
        if tid is None:
            # An embedded frame: only its streams and its playing media matter.
            tid = self.frames.get(session)
            if tid is None or method not in ("Network.requestWillBeSent", "Network.responseReceived",
                                             "Network.loadingFinished", "Runtime.bindingCalled"):
                return
        if method == "Network.loadingFinished":
            maybe = self.maybe_lists.pop((session, p["requestId"]), None)
            if maybe and p.get("encodedDataLength", 0) < 4 << 20:
                asyncio.create_task(self._sniff_body(maybe[0], session, p["requestId"], maybe[1]))
            return
        if method == "Network.requestWillBeSent":
            h = {k.lower(): v for k, v in p["request"].get("headers", {}).items()}
            keep = {k: h[k] for k in ("referer", "origin", "user-agent") if k in h}
            if keep:
                self.request_headers[(session, p["requestId"])] = keep
                while len(self.request_headers) > 500:
                    self.request_headers.pop(next(iter(self.request_headers)))
            return
        if method == "Runtime.bindingCalled":
            if p.get("name") == MEDIA_BINDING and tid == self.active:
                try:
                    asyncio.create_task(self._media_playing(tid, session, json.loads(p.get("payload", "{}"))))
                except ValueError:
                    pass
            return
        if method == "Page.screencastFrame":
            asyncio.create_task(self._ack(session, p["sessionId"]))
            if tid == self.active:
                self.mark_dirty()
        elif method == "Page.frameStartedLoading" and p["frameId"] == tid:
            self.loading.add(tid)
            self.bump()
        elif method == "Page.frameStoppedLoading" and p["frameId"] == tid:
            self.loading.discard(tid)
            self.bump()
            self.recapture()
            asyncio.create_task(self.refresh_info(tid))
        elif method == "Page.domContentEventFired":
            asyncio.create_task(self.refresh_info(tid))
        elif method == "Page.frameNavigated" and not p["frame"].get("parentId"):
            self.media[tid] = []
            asyncio.create_task(self._refresh_history(tid))
        elif method == "Page.navigatedWithinDocument":
            asyncio.create_task(self._refresh_history(tid))
            asyncio.create_task(self.refresh_info(tid))
        elif method == "Page.javascriptDialogOpening":
            asyncio.create_task(self.call("Page.handleJavaScriptDialog",
                                          {"accept": True, "promptText": p.get("defaultPrompt", "")}, session))
            if p.get("message") and p["type"] != "beforeunload":
                self.notify_tv(p["message"][:160])
        elif method == "Network.responseReceived":
            self._sniff(tid, session, p)
        elif method == "Inspector.targetCrashed":
            asyncio.create_task(self.call("Page.reload", {}, session))

    async def _ack(self, session, frame_session):
        # Holding the ack throttles the change signal; full captures happen separately.
        await asyncio.sleep(0.1)
        try:
            await self.call("Page.screencastFrameAck", {"sessionId": frame_session}, session)
        except Exception:
            pass

    async def _adopt(self, tid):
        try:
            r = await self.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
        except CDPError:
            return
        sid = r["sessionId"]
        self.sessions[tid] = sid
        for method, params in (
            ("Page.enable", {}),
            ("Emulation.setDeviceMetricsOverride", self.metrics()),
            ("Emulation.setScrollbarsHidden", {"hidden": True}),
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ):
            try:
                await self.call(method, params, sid)
            except CDPError as e:
                log.debug("%s: %s", method, e)
        await self._watch(sid)
        await self._activate(tid)

    async def _watch(self, sid):
        """For a page and every frame embedded in it: our user agent, network events (to
        find video streams) and the play reporter. Frames from other sites are separate
        targets, and video players very often are one."""
        # Chrome adds the binding to documents still to come (the page after every
        # navigation) only with Runtime switched on; without it, the binding stayed on
        # the blank page a tab starts as, and players in the page itself never reported.
        try:
            for method, params in (
                ("Page.enable", {}),
                ("Runtime.enable", {}),
                ("Network.enable", {}),
                ("Emulation.setUserAgentOverride", {
                    "userAgent": self.ua, "acceptLanguage": "en-GB,en", "platform": "Linux",
                    "userAgentMetadata": {
                        "brands": [{"brand": "Chromium", "version": self.major},
                                   {"brand": "Brave", "version": self.major},
                                   {"brand": "Not_A Brand", "version": "24"}],
                        "fullVersion": self.major, "platform": "Linux", "platformVersion": "",
                        "architecture": "x86", "model": "", "mobile": False}}),
                ("Runtime.addBinding", {"name": MEDIA_BINDING}),
                ("Page.addScriptToEvaluateOnNewDocument", {"source": MEDIA_JS}),
                ("Runtime.evaluate", {"expression": MEDIA_JS}),
                ("Page.addScriptToEvaluateOnNewDocument", {"source": DUBS_JS}),
                ("Runtime.evaluate", {"expression": DUBS_JS}),
                ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True,
                                          "filter": [{"type": "iframe"}]}),
            ):
                try:
                    await self.call(method, params, sid)
                except (CDPError, asyncio.TimeoutError) as e:
                    log.debug("%s: %s", method, e)
        finally:
            if sid in self.frames:
                # Harmless if the frame wasn't waiting; never leave one paused.
                try:
                    await self.call("Runtime.runIfWaitingForDebugger", {}, sid)
                except (CDPError, asyncio.TimeoutError):
                    pass

    async def _activate(self, tid):
        old = self.active
        if old and old != tid and old in self.sessions:
            try:
                await self.call("Page.stopScreencast", {}, self.sessions[old])
            except CDPError:
                pass
        if tid in self.tabs:
            self.tabs.remove(tid)
        self.tabs.append(tid)
        await self._refresh_history(tid)
        if not self.paused:
            await self._start_screencast(tid)
        self.bump()

    async def _start_screencast(self, tid):
        if tid not in self.sessions:
            return                      # closed meanwhile
        try:
            await self.call("Page.startScreencast",
                            {"format": "jpeg", "quality": 10, "maxWidth": 160, "maxHeight": 90},
                            self.sessions[tid])
        except CDPError as e:
            log.debug("screencast: %s", e)
        self.mark_dirty()

    async def _forget(self, tid):
        was_active = tid == self.active
        for d in (self.sessions, self.info, self.history, self.media):
            d.pop(tid, None)
        self.loading.discard(tid)
        if tid in self.tabs:
            self.tabs.remove(tid)
        if was_active:
            if self.tabs:
                await self._activate(self.tabs[-1])
            elif self.running and not self.stopping:
                try:
                    await self.call("Target.createTarget", {"url": self.home_url()})
                except CDPError as e:
                    log.debug("reopening a tab: %s", e)

    async def refresh_info(self, tid):
        """The browser only reports a page's title when navigation starts, so ask for it."""
        try:
            t = (await self.call("Target.getTargetInfo", {"targetId": tid}))["targetInfo"]
        except CDPError:
            return
        new = {"url": t["url"], "title": t["title"]}
        if tid in self.info and self.info[tid] != new:
            self.info[tid] = new
            self._note_visit(tid)
            if tid == self.active:
                self._save_session()
                self.bump()
        await self._refresh_history(tid, only_if_changed=True)

    def _note_visit(self, tid):
        info = self.info.get(tid)
        if info and not info["url"].startswith(self.own_url()):
            self.visits.visit(info["url"], info["title"], tid)

    async def _refresh_history(self, tid, only_if_changed=False):
        try:
            hist = await self.call("Page.getNavigationHistory", {}, self.sessions[tid])
        except (CDPError, KeyError):
            return
        changed = self.history.get(tid) != hist
        self.history[tid] = hist
        if tid == self.active and (changed or not only_if_changed):
            self.bump()

    # ---- frames and state ------------------------------------------------

    def recapture(self):
        """Extra captures shortly after a change, in case the change signal was missed."""
        async def later():
            for delay in (0.4, 1.0, 2.5):
                await asyncio.sleep(delay)
                self.mark_dirty()
        asyncio.create_task(later())

    def mark_dirty(self):
        self.dirty = True
        if not self.capturing:
            asyncio.create_task(self._capture_loop())

    async def _capture_loop(self):
        self.capturing = True
        try:
            while self.dirty and self.active in self.sessions and not self.paused:
                wait = self.last_capture + CAPTURE_INTERVAL - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self.dirty = False
                scrolled = self.scroll_id
                try:
                    links = await self.page("Runtime.evaluate", {"expression": CLICKABLE_JS, "returnByValue": True})
                    async with self.shot_lock:
                        r = await self.page("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True},
                                            timeout=5)
                except (CDPError, KeyError, asyncio.TimeoutError) as e:
                    log.debug("capture: %s", e)
                    break
                self.last_capture = time.monotonic()
                png = base64.b64decode(r["data"])
                found = links.get("result", {}).get("value") or {}
                z = self.zoom
                self.scroll_y = (round(found.get("y", 0) * z), round(found.get("max", 0) * z))
                if png == self.png and scrolled != self.frame_scroll:
                    # A scroll that changed nothing (the page's end): the TV still has to
                    # hear it's done, or it keeps the picture slid.
                    self.frame_scroll = scrolled
                    self.bump()
                if png != self.png:
                    self.png = png
                    fast = time.monotonic() - self.last_input < 0.6
                    kind = await asyncio.to_thread(self.coder.add, png, self.frame_no + 1, fast)
                    if kind is None:
                        continue
                    self.frame_no += 1
                    self.frame_scroll = scrolled
                    if kind == "base":
                        self.base_no = self.coder.base[0]
                        self.patch = None
                        if fast:
                            asyncio.create_task(self._sharpen_later())
                    else:
                        self.patch = self.coder.patches[self.frame_no][0]
                    self.links = [[round(v * z) for v in rect] for rect in found.get("links", [])]
                    log.debug("frame %d captured (%s)", self.frame_no, kind)
                    await self._wake()
        finally:
            self.capturing = False

    async def _sharpen_later(self):
        """Once the page has rested a moment, send it again at full quality."""
        await asyncio.sleep(0.7)
        if time.monotonic() - self.last_input < 0.6 or self.capturing:
            return                      # still moving; a later frame will try again
        if await asyncio.to_thread(self.coder.sharpen, self.frame_no + 1):
            self.frame_no += 1
            self.base_no, self.patch = self.frame_no, None
            await self._wake()

    async def _wake(self):
        async with self.changed:
            self.changed.notify_all()

    def bump(self):
        self.state_ver += 1
        asyncio.create_task(self._wake())

    def tell(self, **fields):
        """A one-shot instruction for the channel, collected with its next look at the state.
        One not yet collected is added to, never replaced: a film sent while the TV slept
        under its screensaver used to be lost to the subtitle update that followed it."""
        pending = dict(self.action or {})
        if "cues" in fields and "play" in pending and "play" not in fields:
            pending["play"] = {**pending["play"], "cues": fields.pop("cues")}
        self.action = {**pending, **fields, "id": secrets.randbelow(1 << 30)}
        self.bump()

    def notify_tv(self, text):
        self.tell(notice=text)

    def snapshot(self, take_action=False):
        tid = self.active
        info = self.info.get(tid, {})
        url, title = info.get("url", ""), info.get("title", "")
        host = (urlparse(url).hostname or "").removeprefix("www.")
        if url.startswith(self.start_url()):
            title, host = "Start", ""
        elif url.startswith(self.history_url()):
            title, host = "History", ""
        if not title or title in (url, host) or title.startswith(host + "/"):
            title = ""
        label = "  ·  ".join(x for x in (title, host) if x) or "Loading…"
        s = {
            "frame": self.frame_no, "base": self.base_no, "si": self.frame_scroll,
            "sy": self.scroll_y[0], "smax": self.scroll_y[1],
            "sv": self.state_ver, "boot": self.boot,
            "url": url, "title": title, "host": host, "label": label,
            "loading": tid in self.loading,
            "back": self._history_step(-1) is not None or len(self.tabs) > 1,
            "fwd": self._history_step(1) is not None,
            "tabs": len(self.tabs), "zoom": round(self.zoom * 100),
            "video": self._video_label(),
            "engine": next((k for k, v in ENGINES.items() if v == self.cfg["search"]), "Custom"),
        }
        if self.patch:
            s["patch"] = list(self.patch)
        if take_action and self.action:
            s["action"], self.action = self.action, None
        return s

    def with_links(self, s, since):
        if s["frame"] != since:
            s["links"] = self.links
        return s

    def _video_label(self):
        url = self.info.get(self.active, {}).get("url", "")
        if youtube_id(url):
            return "Open in YouTube app"
        if any(m["format"] != "subtitles" for m in self.media.get(self.active, [])):
            return "Play video on TV"
        if shutil.which("yt-dlp") and url.startswith("http") and "google." not in url:
            return "Find video on this page"
        return ""

    # ---- input from the channel -----------------------------------------

    def css(self, q, key):
        return float(q.get(key, 0)) / self.zoom

    @contextlib.asynccontextmanager
    async def pointer(self):
        """Mouse events go between screenshots. To take one, Chromium briefly rescales
        the emulated view, and pointer events sent meanwhile land at 1/zoom of their
        position. A screenshot cut short (by a navigation, say) can leave that scale
        behind; sending the metrics again clears it, and is a no-op otherwise."""
        try:
            await asyncio.wait_for(self.shot_lock.acquire(), 2)
            held = True
        except asyncio.TimeoutError:
            held = False
        try:
            await self.page("Emulation.setDeviceMetricsOverride", self.metrics())
            yield
        finally:
            if held:
                self.shot_lock.release()

    async def mouse(self, kind, x, y, **extra):
        await self.page("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra})

    async def _field_in_frames(self):
        """The text field focused inside one of the page's embedded frames, if any."""
        for sid, tid in list(self.frames.items()):
            if tid != self.active:
                continue
            try:
                r = await self.call("Runtime.evaluate", {"expression": FOCUSED_FIELD_JS, "returnByValue": True},
                                    sid, timeout=2)
            except (CDPError, asyncio.TimeoutError):
                continue
            field = r.get("result", {}).get("value")
            if field and not field.get("frame"):
                return field
        return None

    async def press(self, name, modifiers=0, commands=None):
        k = dict(KEYS[name])
        text = k.pop("text", None)
        down = {"type": "keyDown" if text else "rawKeyDown", "modifiers": modifiers, **k}
        if text:
            down["text"] = down["unmodifiedText"] = text
        if commands:
            down["commands"] = commands
        await self.page("Input.dispatchKeyEvent", down)
        await self.page("Input.dispatchKeyEvent", {"type": "keyUp", "modifiers": modifiers, **k})

    async def type_text(self, text, enter=False, replace=True):
        if replace:
            await self.press("a", modifiers=2, commands=["selectAll"])
            if not text:
                await self.press("Backspace")
        if text:
            await self.page("Input.insertText", {"text": text})
        if enter:
            await self.press("Enter")

    def own_url(self):
        return f"http://127.0.0.1:{self.cfg['port']}/"

    def start_url(self):
        return self.own_url() + "start"

    def history_url(self):
        return self.own_url() + "history"

    def home_url(self):
        return self.start_url() if self.cfg["home"] == "start" else self.cfg["home"]

    def to_url(self, q):
        q = q.strip()
        if re.match(r"^[a-z][a-z0-9+.-]*://", q, re.I) or q.startswith("about:"):
            return q
        if " " not in q:
            if re.match(r"^(localhost|\d{1,3}(\.\d{1,3}){3})(:\d+)?(/.*)?$", q):
                return "http://" + q
            if re.match(r"^[^\s/]+\.[a-z]{2,}(:\d+)?(/.*)?$", q, re.I):
                return "https://" + q
        return self.cfg["search"].format(quote(q))

    async def navigate(self, q):
        await self.page("Page.navigate", {"url": self.to_url(q)})

    def metrics(self):
        """Page width shrinks as text grows; frames always come out at the TV's own resolution."""
        z = self.zoom
        return {"width": round(W / z), "height": round(H / z), "deviceScaleFactor": z * self.scale, "mobile": False}

    async def apply_metrics(self):
        for sid in list(self.sessions.values()):
            await self.call("Emulation.setDeviceMetricsOverride", self.metrics(), sid)
        self.mark_dirty()
        self.bump()

    async def set_zoom(self, z):
        self.zoom = z
        self._save_session()
        await self.apply_metrics()

    async def set_scale(self, ui_width):
        scale = 1.5 if ui_width >= 1920 else 1.0
        if scale != self.scale:
            self.scale = scale
            if self.running:
                await self.apply_metrics()

    def _history_step(self, direction):
        """The nearest real page back (-1) or forward (+1); the blank page the browser starts on doesn't count."""
        hist = self.history.get(self.active, {})
        entries, i = hist.get("entries", []), hist.get("currentIndex", 0) + direction
        while 0 <= i < len(entries):
            if entries[i]["url"] != "about:blank":
                return entries[i]["id"]
            i += direction
        return None

    async def go_back(self):
        entry = self._history_step(-1)
        if entry is not None:
            await self.page("Page.navigateToHistoryEntry", {"entryId": entry})
            return True
        if len(self.tabs) > 1:
            await self.call("Target.closeTarget", {"targetId": self.active})
            return True
        return False

    async def go_forward(self):
        entry = self._history_step(1)
        if entry is not None:
            await self.page("Page.navigateToHistoryEntry", {"entryId": entry})

    async def handle(self, t, q):
        """One remote-control action from the channel. Coordinates are 1280x720 screen pixels."""
        log.debug("input %s", t)
        if t != "move":
            self.recapture()
        if t in ("scroll", "page", "key", "text", "click", "nav"):
            self.last_input = time.monotonic()
        if t in ("click", "key", "text", "nav", "home", "history", "back", "forward", "reload"):
            self.asked = True
        if t == "move":
            async with self.pointer():
                await self.mouse("mouseMoved", self.css(q, "x"), self.css(q, "y"))
        elif t == "click":
            self.last_click = time.monotonic()
            x, y = self.css(q, "x"), self.css(q, "y")
            async with self.pointer():
                await self.mouse("mouseMoved", x, y)
                await self.mouse("mousePressed", x, y, button="left", buttons=1, clickCount=1)
                await self.mouse("mouseReleased", x, y, button="left", buttons=0, clickCount=1)
            await asyncio.sleep(0.25)
            r = await self.page("Runtime.evaluate", {"expression": FOCUSED_FIELD_JS, "returnByValue": True})
            field = r.get("result", {}).get("value")
            if field and field.get("frame"):
                field = await self._field_in_frames()
            return {"edit": field} if field else {}
        elif t == "scroll":
            async with self.pointer():
                await self.mouse("mouseWheel", self.css(q, "x"), self.css(q, "y"),
                                 deltaX=self.css(q, "dx"), deltaY=self.css(q, "dy"))
            self.scroll_id = int(q.get("sid") or self.scroll_id)
            self.mark_dirty()
        elif t == "page":
            async with self.pointer():
                await self.mouse("mouseWheel", W / self.zoom / 2, H / self.zoom / 2, deltaX=0,
                                 deltaY=int(q.get("dir", 1)) * H / self.zoom * 0.85)
            self.scroll_id = int(q.get("sid") or self.scroll_id)
            self.mark_dirty()
        elif t == "text":
            await self.type_text(q.get("s", ""), enter=q.get("enter") == "1", replace=q.get("replace", "1") == "1")
        elif t == "key":
            self.last_click = time.monotonic()
            await self.press(q.get("k", "Enter"))
        elif t == "nav":
            await self.navigate(q.get("q", ""))
        elif t == "home":
            await self.navigate(self.home_url())
        elif t == "history":
            await self.navigate(self.history_url())
        elif t == "back":
            return {"went": await self.go_back()}
        elif t == "forward":
            await self.go_forward()
        elif t == "reload":
            await self.page("Page.reload", {})
        elif t == "engine":
            if q.get("name") in ENGINES:
                self.cfg["search"] = ENGINES[q["name"]]
                save_setting("search", self.cfg["search"])
                self.bump()
        elif t == "zoom":
            if q.get("z"):              # a size, in percent
                await self.set_zoom(max(0.5, min(int(q["z"]) / 100, 2.0)))
            else:                       # the next of ZOOMS
                i = ZOOMS.index(min(ZOOMS, key=lambda z: abs(z - self.zoom)))
                await self.set_zoom(ZOOMS[(i + 1) % len(ZOOMS)])
        elif t == "closetab":
            if len(self.tabs) > 1:
                await self.call("Target.closeTarget", {"targetId": self.active})
        elif t == "video":
            return await self.hand_off()
        elif t == "restart":
            result = await self.play_from(float(q.get("at") or 0))
            if q.get("tv") and "play" in result:
                self.tell(**result)     # asked from this laptop
                return {}
            return result
        elif t == "videoend":
            await self.video_ended(float(q.get("pos") or 0), q.get("failed") == "1")
        else:
            raise web.HTTPBadRequest(text=f"unknown input {t}")
        return {}

    # ---- video hand-off --------------------------------------------------

    def _sniff(self, tid, session, p):
        r = p["response"]
        url, mime = r["url"], (r.get("mimeType") or "").lower()
        if url.startswith(("blob:", "data:")):
            return
        fmt = MEDIA_MIME.get(mime)
        ext_fmt = format_for(url)
        path = urlparse(url).path.lower()
        if mime in ("text/vtt", "application/x-subrip") or path.endswith((".vtt", ".srt")):
            fmt = "subtitles"
        if not fmt and ext_fmt in ("hls", "dash"):
            fmt = ext_fmt
        if not fmt and p.get("type") == "Media" and (mime.startswith("video/") or ext_fmt):
            fmt = ext_fmt or "mp4"
        if not fmt and p.get("type") in ("XHR", "Fetch") and mime in VAGUE_MIME:
            # Some players hide the playlist: no .m3u8 name, sent as plain text. Its first
            # line gives it away once it has arrived.
            self.maybe_lists[(session, p["requestId"])] = (tid, url)
            while len(self.maybe_lists) > 200:
                self.maybe_lists.pop(next(iter(self.maybe_lists)))
        if fmt:
            self._found(tid, session, p["requestId"], url, fmt)

    def _found(self, tid, session, request_id, url, fmt, body=None):
        found = self.media.setdefault(tid, [])
        if any(m["url"] == url for m in found):
            return
        m = {"url": url, "format": fmt, "session": session, "request": request_id, "seen": time.monotonic(),
             "headers": self.request_headers.get((session, request_id), {})}
        if body is not None:
            m["body"] = body
        found.append(m)
        del found[:-40]
        log.info("found %s stream on page: %s", fmt, url[:120])
        if tid == self.active:
            self.bump()

    async def _sniff_body(self, tid, session, request_id, url):
        try:
            r = await self.call("Network.getResponseBody", {"requestId": request_id}, session, timeout=5)
            body = base64.b64decode(r["body"]).decode(errors="replace") if r.get("base64Encoded") else r["body"]
        except (CDPError, KeyError, ValueError, asyncio.TimeoutError):
            return
        if body.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
            self._found(tid, session, request_id, url, "hls", body)

    async def hand_off(self, session=None, info=None):
        """Plays the page's video in the TV's own player, smooth and with sound, and pauses
        it in the page. YouTube opens in its app; anything else this laptop fetches the
        way the page did and repackages for the Roku."""
        tid = self.active
        page_url = self.info.get(tid, {}).get("url", "")
        vid = youtube_id(page_url)
        if vid:
            await self.ecp(f"launch/{YOUTUBE_APP}?contentId={quote(vid)}&mediaType=movie")
            return {"notice": "Opening in YouTube…"}
        dm = dailymotion_id(page_url)
        if dm:
            return await self.dailymotion_item(dm)
        if info is None and self.playing and self.playing[0] == tid:
            _, session, info = self.playing
        stream = await self._page_stream(tid, session, info)
        if stream:
            subtitles = await self._subtitles(tid, session)
            result = await self._play_on_tv(stream, max(0.0, (info or {}).get("time", 0) - 1), subtitles, session)
            if "play" in result and session:
                try:
                    await self.call("Runtime.evaluate", {
                        "expression": f"(v => v && v.pause())({PLAYING_JS})"}, session)
                except CDPError:
                    pass
            return result
        item = await self.ytdlp(page_url)
        if item:
            return {"play": item}
        return {"notice": "No playable video found on this page"}

    async def _play_on_tv(self, stream, start, subtitles, session):
        """The page's stream for the TV's player from `start`, with its subtitles timed to it."""
        try:
            item, start = await self._replay(stream, start)
        except web.HTTPException:
            self.no_handoff.add(stream["url"])
            return {"notice": "The TV's player couldn't open this video"}
        self.handoff = {"url": stream["url"], "session": session, "start": start, "key": self.remuxer.key,
                        "stream": stream, "subtitles": subtitles, "at": time.monotonic()}
        if subtitles:
            item["cues"] = self._cues(self.handoff)
        log.info("the TV plays it from %.0f s, with %d subtitle lines", start, len(item.get("cues", [])))
        if session:
            asyncio.create_task(self._settle_subtitles(self.handoff))
        asyncio.create_task(self._align_subtitles(self.handoff))
        return {"play": item}

    def _sync_key(self, h):
        cues = h["subtitles"][0]
        if not cues:
            return ""
        return hashlib.sha1(f"{urlparse(h['url'])._replace(query='').geturl()} {len(cues)} "
                            f"{cues[0][0]} {cues[-1][1]}".encode()).hexdigest()[:16]

    def _cues(self, h):
        """The hand-off's subtitles for the TV: moved onto the speech if they've been
        measured against it, and timed from where its copy begins."""
        return retime(shifted(h["subtitles"][0], self.synced.get(self._sync_key(h))), h["start"])

    async def _align_subtitles(self, h):
        """The subtitles a page fetches are often timed for another copy of the film: half a
        minute late, say, because that copy had more before the first scene, or drifting
        because it ran at another speed. Once this laptop has the first minutes of the copy,
        the lines are laid over where people speak (voice-band loudness, matched against the
        lines' timing), and moved if they are clearly elsewhere; later on in the film, a
        second measure catches drift. A pick the evidence doesn't clearly back is left alone."""
        measured = set()
        while self.handoff is h:
            if not h["subtitles"] or self._sync_key(h) in self.synced or self._sync_key(h) in measured:
                if time.monotonic() - h["at"] > 30:
                    return              # the page's choice of subtitles has settled
                await asyncio.sleep(2)
                continue
            subs, sync = h["subtitles"], self._sync_key(h)
            measured.add(sync)
            points = []
            for window in ((0, 420), (1800, 2220), (3600, 4020)):
                found = await self._speech_shift(h, subs[0], *window)
                if self.handoff is not h or h["subtitles"] is not subs:
                    break
                if found is None:
                    if not points:
                        break           # not clear at the start: the lines stay as they are
                    continue
                points.append(found)
                fit, now = sync_fit(points), self.synced.get(sync)
                if now is not None and len(fit) == len(now) and all(
                        abs(a[1] - b[1]) < 0.3 for a, b in zip(fit, now)):
                    continue            # the same within a fraction of a second: no need to resend
                self.synced[sync] = fit
                while len(self.synced) > 50:
                    self.synced.pop(next(iter(self.synced)))
                self.tell(cues=self._cues(h))
                if len(fit) > 1:
                    log.info("the subtitles drift: %+.1f s at %.0f min, %+.1f s at %.0f min; following that",
                             fit[0][1], fit[0][0] / 60, fit[1][1], fit[1][0] / 60)
                elif fit:
                    log.info("moved the subtitles %.1f s %s, onto the speech", abs(fit[0][1]),
                             "earlier" if fit[0][1] < 0 else "later")
                else:
                    log.info("the subtitles are in time with the speech after all; put back")

    async def _speech_shift(self, h, cues, start, end):
        """Where (film time) and by how much the lines between `start` and `end` seconds of
        the TV's copy should move, or None if the copy doesn't get there or it isn't clear."""
        key, run = h["key"], None
        while self.handoff is h and key == self.remuxer.key:
            runs = self.remuxer.timeline(key)
            run = next((r for r in runs if r[0][0] <= start < r[-1][0] + r[-1][1]), None)
            covered = run[-1][0] + run[-1][1] if run else 0
            # Enough of it, from one part (a part that's finished won't grow).
            if run and (covered >= end or self.remuxer.done or run is not runs[-1]) and covered - start >= 150:
                break
            if self.remuxer.done and not run:
                return None
            await asyncio.sleep(3)
        else:
            return None
        files = [(at, path) for at, dur, path in run if at + dur > start and at < end]
        # The TV's clock follows the picture; a copy's sound can begin a little after it
        # (the picture has to start at a keyframe before the asked-for moment, the sound
        # starts at it). So the sound's first moment is placed by the timestamps.
        async def first(path, kind):
            out = await command_output("ffprobe", "-v", "error", "-select_streams", f"{kind}:0", "-read_intervals",
                                       "%+#1", "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path))
            m = re.match(r"\s*(-?\d+(?:\.\d+)?)", out)
            return float(m.group(1)) if m else None
        picture, sound = await first(run[0][2], "v"), await first(files[0][1], "a")
        if picture is None or sound is None:
            return None
        origin = run[0][0] + sound - picture
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-i", "concat:" + "|".join(str(p) for _, p in files),
                "-vn", "-af", "pan=mono|c0=0.5*c0+0.5*c1,highpass=f=250,lowpass=f=3400,aresample=8000:async=1",
                "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                preexec_fn=die_with_parent)
            raw, _ = await proc.communicate()
        except OSError:
            return None
        energy = await asyncio.to_thread(speech_energy, raw)
        length = len(energy) * 0.05
        spans = [(s - h["start"] - origin, e - h["start"] - origin) for s, e, text in cues
                 if e - s < 20 and not ADVERT.search(text)]
        lines = sum(1 for a, _ in spans if 0 <= a < length)
        found = await asyncio.to_thread(subtitle_shift, energy, spans) if lines >= 20 else None
        if not found:
            return None
        move, r, runner_up = found
        sure = r >= 0.15 and r >= 2 * max(runner_up, 0.04)
        log.info("subtitles against the speech, %.0f–%.0f s: best %+.2f s (r=%.2f, next %.2f, %d lines)%s",
                 origin, origin + length, move, r, runner_up, lines, "" if sure else ": not clear, left alone")
        return (h["start"] + origin + length / 2, move) if sure else None

    async def _settle_subtitles(self, h):
        """Players often load subtitles just after the video starts, which is when it goes
        to the TV, and some briefly hold several languages while choosing one. For a
        while, look again, and send the TV whatever they settle on."""
        tid = self.active
        sent = len(h["subtitles"][0]) if h["subtitles"] else 0
        for _ in range(20):
            await asyncio.sleep(1)
            if self.handoff is not h:
                return              # stopped, or replaced by another copy
            subtitles = await self._subtitles(tid, h["session"])
            if subtitles and len(subtitles[0]) != sent:
                sent = len(subtitles[0])
                h["subtitles"] = subtitles
                cues = self._cues(h)
                log.info("the page's subtitles changed: sending %d lines to the TV", len(cues))
                self.tell(cues=cues)

    async def play_from(self, at):
        """The page video on the TV again from `at` seconds: the copy began where the page
        was, so its earlier part isn't there to rewind into."""
        h = self.handoff
        if not h:
            return {}
        subtitles = await self._subtitles(self.active, h["session"]) or h["subtitles"]
        return await self._play_on_tv(h["stream"], max(0.0, at), subtitles, h["session"])

    async def _media_playing(self, tid, session, info):
        """A video (or audio) started in the page. If it's a film, or the viewer started
        it and it isn't an advert, it goes to the TV's player."""
        async with self.handing:
            await self._consider(tid, session, info)

    async def _consider(self, tid, session, info):
        self.playing = (tid, session, info)
        log.info("page media playing: %s (muted=%s, %.0f%% of its frame, %.0f s long, last click %.0f s ago)",
                 (info.get("src") or "?")[:90], info.get("muted"), 100 * info.get("area", 0),
                 info.get("duration", -1), time.monotonic() - self.last_click)
        if self.handoff and time.monotonic() - self.handoff["at"] > 20 and not await self._tv_playing():
            self.handoff = None         # the TV's player was left some other way (Home, say)
        duration, area, src = info.get("duration", -1), info.get("area", 0), info.get("src")
        since_click = time.monotonic() - self.last_click
        # A film or an episode: on a TV it's only worth watching in the TV's player, even if
        # the page started it by itself, muted, as autoplay has to be. Not before the viewer
        # has clicked, typed or gone somewhere, though: a film page reopened when the service
        # starts plays by itself too, and nobody asked for the TV to switch to it.
        feature = duration >= 480 and area >= 0.45 and src not in self.declined and self.asked
        # Anything else once the viewer starts it (a click, or turning the sound on), unless
        # it's a tiny player or a clip short enough to be an advert or a preview.
        chosen = ((since_click <= 15 or (since_click <= 120 and not info.get("muted")))
                  and not (info.get("video") and area < 0.08) and not 0 < duration < 45)
        if self.handoff or self.paused or not (feature or chosen):
            return
        # One the TV's player couldn't play before goes again only when play is pressed,
        # never by itself, so a failure can't repeat in a loop, nor shut out a new try.
        if src in self.no_handoff and since_click > 15:
            return
        result = await self.hand_off(session, info)
        log.info("handing the page's video to the TV: %s", result.get("play", {}).get("url") or result.get("notice"))
        if "play" not in result:
            self.no_handoff.add(info.get("src") or self.info.get(tid, {}).get("url", ""))
        self.tell(**result)
        if "play" in result:
            await self.reclaim_tv()

    async def video_ended(self, pos, failed):
        """The TV's player stopped: the page's video waits, paused, where the TV got to."""
        h, self.handoff = self.handoff, None
        self.remuxer.stop(clean=True)
        if not h:
            return
        if failed:
            self.no_handoff.add(h["url"])
        # Back to the page by choice: it stays there unless the viewer plays it again.
        if self.playing and self.playing[2].get("src"):
            self.declined.add(self.playing[2]["src"])
        if h["session"]:
            js = (f"(v => {{ if (v) {{ v.currentTime = {h['start'] + pos:.2f}; v.pause(); }} }})"
                  f"({PLAYING_JS})")
            try:
                await self.call("Runtime.evaluate", {"expression": js}, h["session"])
            except CDPError:
                pass
        self.recapture()

    async def _tv_playing(self):
        try:
            _, xml = await self.ecp("query/media-player", "GET")
        except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException):
            return False
        return 'id="dev"' in xml and re.search(r'state="(play|buffer|pause)"', xml) is not None

    async def _page_stream(self, tid, session=None, info=None):
        """The stream behind the playing media: its own address or, for players that feed
        it in pieces (a blob: address), the playlist its frame loaded. Players load their
        master playlist and then its variants; adverts come from frames of their own."""
        src = (info or {}).get("src", "")
        found = [m for m in self.media.get(tid, []) if m["format"] != "subtitles"]
        if src.startswith("http"):
            known = next((m for m in found if m["url"] == src), None)
            return known or {"url": src, "format": format_for(src) or "mp4", "session": session, "headers": {}}
        lists = [m for m in found if m["format"] in ("hls", "dash")]
        if session:
            lists = [m for m in lists if m["session"] == session] or lists
        if not lists:
            return None if src else (found[-1] if found else None)
        for m in reversed(lists):
            if m["format"] == "dash" or await self._is_master(m):
                return m
        return lists[-1]

    async def _is_master(self, m):
        if "master" not in m:
            m["master"] = "#EXT-X-STREAM-INF" in await self._body(m)
        return m["master"]

    async def _body(self, m):
        """A playlist's text as the page received it."""
        if "body" not in m:
            m["body"] = ""
            try:
                r = await self.call("Network.getResponseBody", {"requestId": m["request"]}, m["session"])
                m["body"] = base64.b64decode(r["body"]).decode(errors="replace") if r.get("base64Encoded") else r["body"]
            except (CDPError, KeyError, ValueError):
                pass
        return m["body"]

    async def _replay(self, m, start):
        """This laptop fetches the stream as the page did (same referrer, origin, browser
        and cookies) and repackages it as TS segments, whose sound a Roku always plays."""
        h = m.get("headers", {})
        info = self.info.get(self.active, {})
        headers = [f"Referer: {h.get('referer') or info.get('url', '')}"]
        if h.get("origin"):
            headers.append(f"Origin: {h['origin']}")
        try:
            cookies = (await self.page("Network.getCookies", {"urls": [m["url"]]}))["cookies"]
        except CDPError:
            cookies = []
        if cookies:
            headers.append("Cookie: " + "; ".join(f"{c['name']}={c['value']}" for c in cookies))
        url, audio = m["url"], None
        ua = h.get("user-agent") or self.ua
        if m["format"] == "hls":
            text = await self._body(m)
            if text:
                url, audio = hls_choice(text, m["url"])
                url = await self._relay(carry_query(url, m["url"]), headers, ua)
                if audio:
                    audio = await self._relay(carry_query(audio, m["url"]), headers, ua)
        hls = m["format"] == "hls"
        # The copy starts at the keyframe at or before `start`; that's where the TV's
        # timeline begins, for subtitles and for picking up again in the page.
        key = await self.remuxer.start(url, headers=headers, start=start, user_agent=ua, audio=audio, hls=hls)
        start = await self.remuxer.begins(key, start)
        return {"url": f"{self.base_url()}/remux/{key}/index.m3u8", "format": "hls", "headers": [],
                "title": info.get("title", ""), "page": True}, start

    async def _relay(self, url, headers, ua):
        """A VOD playlist ffmpeg can't read as it is, served to it from this laptop instead:
        - parts that need the playlist's own ?token=… (the page's player adds it to each
          request; ffmpeg won't) get it written in;
        - parts disguised as something else (pictures, pages, scripts: a real JPEG with the
          video after it) are fetched through this laptop, which drops whatever comes before
          the video (see relay_part).
        Over HTTP, not as a file, so ffmpeg still sends the page's headers when it fetches
        the parts. Anything else, and every live list, is left to ffmpeg as it is."""
        if urlparse(url).scheme not in ("http", "https"):
            return url
        sent = {"User-Agent": ua or "Mozilla/5.0", **dict(h.split(": ", 1) for h in headers)}
        try:
            async with self.http.get(url, headers=sent, timeout=aiohttp.ClientTimeout(total=15)) as r:
                text = await r.text(errors="replace") if r.status == 200 else ""
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return url
        if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in text:
            return url                  # a live list keeps changing; ffmpeg must read it itself
        rewritten = with_query(text, url)
        name = hashlib.sha1(url.encode()).hexdigest()[:16]
        parts, lines = [], []
        for line in rewritten.splitlines():
            if line and not line.startswith("#") and disguised(line):
                lines.append(f"{self.own_url()}relay/{name}/{len(parts)}.ts")
                parts.append(line)
            else:
                lines.append(line)
        if not parts and (rewritten == text or not urlparse(url).query):
            return url
        self.relays[name] = {"text": "\n".join(lines) + "\n", "parts": parts, "headers": sent}
        while len(self.relays) > 8:
            self.relays.pop(next(iter(self.relays)))
        log.info("relaying %s (%s)", url[:100],
                 f"{len(parts)} parts disguised as {Path(urlparse(parts[0]).path).suffix or 'nothing'}"
                 if parts else "parts need its token")
        return f"{self.own_url()}relay/{name}.m3u8"

    async def _subtitles(self, tid, session):
        """The subtitles of the video now playing, as (cues, label, language): the lines of
        its text track or, for players without one, the subtitle file they fetched."""
        if session:
            try:
                r = await self.call("Runtime.evaluate", {"expression": SUBTITLES_JS, "returnByValue": True},
                                    session, timeout=5)
                got = r.get("result", {}).get("value")
            except (CDPError, asyncio.TimeoutError):
                got = None
            if got and got.get("cues"):
                return [tuple(c) for c in got["cues"]], got.get("label") or "", got.get("language") or ""
        # A player with no text track (JW Player draws its own): a subtitle file it fetched.
        # Not the seek bar's preview pictures, which come as a .vtt too; given a choice,
        # English if it's marked, else the one fetched last, which is the language picked.
        files = [m for m in self.media.get(tid, []) if m["format"] == "subtitles"]
        usable = []
        for m in [m for m in files if m["session"] == session] or files:
            cues = parse_subtitles(await self._body(m))
            if cues and not pictures(cues):
                usable.append((m["url"], cues))
        if usable:
            english = [u for u in usable if re.search(r"(^|[^a-z])(en|eng|english)([^a-z]|$)", u[0].lower())]
            return (english or usable)[-1][1], "", ""
        return None

    async def dailymotion_item(self, video_id):
        """A Dailymotion video as a stream the Roku plays with sound (remuxed here)."""
        try:
            async with self.http.get(f"https://www.dailymotion.com/player/metadata/video/{video_id}",
                                     headers={"User-Agent": ROKU_UA},
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
                meta = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return {"notice": "Dailymotion didn't answer. Try again in a moment."}
        if meta.get("error"):
            return {"notice": (meta["error"].get("title") if isinstance(meta["error"], dict) else None)
                    or "This video can't be played here."}
        master = ((meta.get("qualities") or {}).get("auto") or [{}])[0].get("url")
        if not master:
            return {"notice": "No playable stream for this video."}
        variant = await self.best_variant(master)
        if not shutil.which("ffmpeg"):
            return {"play": {"url": variant, "format": "hls", "headers": [], "title": meta.get("title", "")},
                    "notice": "No sound: install ffmpeg on the laptop for Dailymotion with sound."}
        return {"play": {"url": f"{self.base_url()}/remux?u={quote(variant, safe='')}", "format": "hls",
                         "headers": [], "title": meta.get("title", "")}}

    async def best_variant(self, master):
        """The highest quality up to 1080p from an HLS master playlist."""
        try:
            async with self.http.get(master, headers={"User-Agent": ROKU_UA},
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
                text = await r.text()
                base = str(r.url)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return master
        best, best_h = master, -1
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for i, line in enumerate(lines[:-1]):
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"RESOLUTION=\d+x(\d+)", line)
                h = int(m.group(1)) if m else 0
                if best_h < h <= 1080:
                    best, best_h = urljoin(base, lines[i + 1].split("#")[0]), h
        return best

    async def ytdlp(self, url):
        exe = shutil.which("yt-dlp")
        if not exe or not url.startswith("http"):
            return None
        fmt = ("best[protocol^=http][vcodec!=none][acodec!=none][ext=mp4]/"
               "best[protocol^=m3u8][vcodec!=none][acodec!=none]/best[vcodec!=none][acodec!=none]")
        proc = await asyncio.create_subprocess_exec(
            exe, "-J", "--no-playlist", "-f", fmt, url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 45)
            info = json.loads(out)
        except (asyncio.TimeoutError, ValueError):
            proc.kill()
            return None
        if not info.get("url"):
            return None
        proto = info.get("protocol", "")
        keep = ("user-agent", "referer", "cookie", "origin")
        return {"url": info["url"],
                "format": "hls" if "m3u8" in proto else "dash" if "dash" in proto else "mp4",
                "headers": [f"{k}: {v}" for k, v in (info.get("http_headers") or {}).items() if k.lower() in keep],
                "title": info.get("title", "")}

    # ---- Roku control ----------------------------------------------------

    async def ecp(self, path, method="POST"):
        if not self.roku_ip:
            raise web.HTTPServiceUnavailable(text="Roku address unknown; set \"roku\" in config.json")
        # Sent exactly as given: the Roku answers 404 to an input whose parameters have
        # bare ":" and "/", which is what aiohttp would otherwise turn "%3A%2F" back into.
        url = yarl.URL(f"http://{self.roku_ip}:8060/{path}", encoded=True)
        async with self.http.request(method, url, timeout=aiohttp.ClientTimeout(total=5)) as r:
            return r.status, await r.text()

    def base_url(self):
        return f"http://{local_ip_for(self.roku_ip or '192.168.0.1')}:{self.cfg['port']}"

    async def show_on_tv(self, action=None):
        """Put the Browser channel on screen, optionally with something for it to do."""
        if action:
            self.tell(**action)
        _, active = await self.ecp("query/active-app", "GET")
        if 'id="dev"' not in active:
            await self.ecp(f"launch/dev?server={quote(self.base_url(), safe='')}")
        else:
            await self.reclaim_tv(active)

    async def reclaim_tv(self, active=None):
        """The Browser channel drops into Lite mode a few seconds after it loses this laptop
        (while this service restarts, say) and stays there, where nothing from the laptop
        reaches it: a film sent then never plays. When the channel is on screen, it's
        brought back to the full browser (which it already is, if nothing happened)."""
        try:
            if active is None:
                _, active = await self.ecp("query/active-app", "GET")
            if 'id="dev"' in active:
                await self.ecp(f"input?mode=full&server={quote(self.base_url(), safe='')}")
        except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException):
            pass

    async def mirror_on_tv(self, on):
        """Has the Browser channel play (or stop) the mirror's video; it asks for the stream itself."""
        _, active = await self.ecp("query/active-app", "GET")
        args = f"mirror={int(on)}&server={quote(self.base_url(), safe='')}"
        if 'id="dev"' in active:
            await self.ecp(f"input?{args}")
        elif on:
            await self.ecp(f"launch/dev?{args}")

    async def is_roku(self, ip):
        hit = self.roku_cache.get(ip)
        if hit and (hit[0] or time.monotonic() - hit[1] < 60):
            return hit[0]
        ok = False
        try:
            async with self.http.get(f"http://{ip}:8060/query/device-info",
                                     timeout=aiohttp.ClientTimeout(total=1.5)) as r:
                ok = r.status == 200 and "<device-info>" in await r.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        self.roku_cache[ip] = (ok, time.monotonic())
        return ok


# Dailymotion serves the Roku as itself; its CDN refuses a Roku that claims to be Chrome.
ROKU_UA = "Roku/DVP-15.3"
# Read as HLS whatever the name or type says: players hide playlists as text/plain, and
# their parts as page-1.html.
HLS_INPUT = ["-f", "hls", "-allowed_extensions", "ALL"]


class Renderer:
    """Lite mode's pages, run through this laptop's browser when it's reachable: the
    JavaScript runs, CSS decides what's visible, and the page comes back already in Lite
    mode's own structure (lite_compile.js). The Roku then only reads JSON, with its
    built-in parser, instead of parsing HTML in BrightScript, and lays it out natively.
    Uses a tab of its own in a private context, so the TV's tabs never see it."""

    def __init__(self, browser):
        self.b = browser
        self.sid = None
        self.ws = None                  # the browser connection that tab belongs to
        self.waiting = {}               # CDP event -> asyncio.Event
        self.lock = asyncio.Lock()      # one page at a time

    async def render(self, url):
        async with self.lock:
            await self.b.ensure()
            await self._tab()
            loaded = self.waiting["Page.domContentEventFired"] = asyncio.Event()
            began = time.monotonic()
            r = await self.b.call("Page.navigate", {"url": url}, self.sid)
            if r.get("errorText"):
                raise web.HTTPBadGateway(text=r["errorText"])
            try:
                await asyncio.wait_for(loaded.wait(), 10)
            except asyncio.TimeoutError:
                pass
            # Pages built with JavaScript fill in after that; give them a few moments.
            while True:
                r = await self.b.call("Runtime.evaluate", {"expression": LITE_COMPILE_JS, "returnByValue": True},
                                      self.sid, timeout=10)
                doc = r.get("result", {}).get("value") or {}
                if doc.get("chars", 0) >= 600 or time.monotonic() - began > 6:
                    break
                await asyncio.sleep(0.5)
            log.info("lite page compiled: %s, %d blocks in %.1f s", url[:90], len(doc.get("blocks", [])),
                     time.monotonic() - began)
            return doc

    async def _tab(self):
        if self.sid and self.ws is self.b.ws and self.b.running:
            return
        ctx = (await self.b.call("Target.createBrowserContext", {"disposeOnDetach": True}))["browserContextId"]
        self.b.private_contexts.add(ctx)
        tid = (await self.b.call("Target.createTarget", {"url": "about:blank", "browserContextId": ctx}))["targetId"]
        self.sid = (await self.b.call("Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
        self.ws = self.b.ws
        self.b.listeners[self.sid] = self._event
        for method, params in (
            ("Page.enable", {}),
            ("Emulation.setUserAgentOverride", {"userAgent": self.b.ua, "acceptLanguage": "en-GB,en"}),
            ("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 900, "deviceScaleFactor": 1,
                                                    "mobile": False}),
        ):
            await self.b.call(method, params, self.sid)

    def _event(self, method, p):
        if method in self.waiting:
            self.waiting.pop(method).set()


class Remuxer:
    """Repackages a stream with ffmpeg into HLS with TS segments, for the TV's player.

    Dailymotion (and others) mux audio and video into one fragmented-MP4 stream; a Roku
    plays the picture from those but can't find the audio. In TS segments it can.

    The picture is copied as it is: quick, and nothing lost. But some films are damaged
    where the site keeps them, with stretches of the file that are only zeros. A browser's
    player glitches over those for a moment; a copy stops dead. So when a copy stops early,
    the rest is re-encoded from that very second, on the GPU when there is one, and the
    decoder papers over the damage. The TV is given one playlist joining the parts, and
    its timeline stays the film's, so subtitles keep their places. A part that stops for
    any other reason (the network, say) is picked up the same way.

    One stream at a time; the previous one is stopped and its files removed.
    """

    TRIES = 3           # attempts in a row that get nowhere before giving up

    def __init__(self):
        self.key = None
        self.proc = None
        self.job = None
        self.dir = DATA / "remux"
        self.parts = []                 # the parts' names, in order
        self.done = False               # the last part reached the end
        self.origin = None              # where in the film the copy's timeline begins
        self.source = {}

    async def start(self, url, headers=(), start=0.0, user_agent=ROKU_UA, audio=None, hls=False):
        key = hashlib.sha1(f"{url} {audio} {start:.1f}".encode()).hexdigest()[:12]
        out = self.dir / key
        if key != self.key or not ((self.job and not self.job.done()) or self.parts):
            self._halt()
            # Keep the copy the TV is playing now, which goes on until the new one
            # replaces it on screen; anything older goes.
            for old in (self.dir.iterdir() if self.dir.is_dir() else ()):
                if old.name not in (self.key, key):
                    shutil.rmtree(old, ignore_errors=True)
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir(parents=True)
            self.key, self.parts, self.done = key, [], False
            self.source = {"url": url, "headers": list(headers), "user_agent": user_agent,
                           "audio": audio, "hls": hls}
            # Where the copy really starts: the keyframe its seek lands on.
            self.origin = asyncio.create_task(self.keyframe(url, headers, start, user_agent, hls=hls))
            self.job = asyncio.create_task(self._run(key, out, start))
            log.info("remuxing %s from %.0f s", url[:100], start)
        for _ in range(200):
            ready = self.playlist(key).count("#EXTINF")
            if ready >= 2 or (ready and self.done):
                return key
            if self.job.done() and not ready:
                raise web.HTTPBadGateway(text="couldn't read that stream")
            await asyncio.sleep(0.2)
        raise web.HTTPGatewayTimeout(text="the stream took too long to start")

    async def begins(self, key, fallback):
        """Where in the film the TV's timeline for this stream begins."""
        if key != self.key or self.origin is None:
            return fallback
        try:
            return await asyncio.wait_for(asyncio.shield(self.origin), 20)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return fallback

    async def _run(self, key, out, start):
        copy, encoder, idle, at = True, ("vaapi" if os.path.exists(RENDER_NODE) else "x264"), 0, start
        while self.key == key:
            name = f"p{len(self.parts)}"
            self.parts.append(name)
            code = await self._ffmpeg(out, name, at, copy, encoder)
            if self.key != key:
                return                  # stopped, or replaced by another stream
            segments, ended = self.segments(out / f"{name}.m3u8")
            # Only a clean exit counts as the end: ffmpeg stopped by bad data still writes
            # its playlist's end mark, which is how the TV used to finish mid-film.
            if ended and code == 0:
                self.done = True
                return
            made = sum(d for d, _ in segments)
            if copy:
                begun = await self.begins(key, at)  # the keyframe its seek landed on
            else:
                begun = at              # a re-encode starts exactly where it's asked to
            if not segments:
                self.parts.pop()
            if made > 0:
                idle = 0
            elif not copy:
                idle += 1
                if encoder == "vaapi":
                    encoder, idle = "x264", 0       # the GPU path failing: the processor instead
                if idle >= self.TRIES:
                    log.error("the stream stopped at %.0f s and wouldn't go on (ffmpeg %s)", at, code)
                    self.done = True                # the TV finishes there, rather than waiting
                    return
                await asyncio.sleep(2)
            log.warning("the %s stopped at %.0f s (ffmpeg %s); going on from there, re-encoded",
                        "copy" if copy else "re-encode", begun + made, code)
            at, copy = begun + made, False

    async def _ffmpeg(self, out, name, at, copy, encoder):
        s = self.source

        def source(url):
            args = ["-user_agent", s["user_agent"], "-rw_timeout", "15000000"]
            if s["headers"]:
                args += ["-headers", "".join(h + "\r\n" for h in s["headers"])]
            if url.startswith("http") and not s["hls"]:
                # A film is one long download; a dropped connection picks up where it was.
                args += ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5"]
            if at:
                args += ["-ss", f"{at:.3f}"]
            if s["hls"]:
                args += HLS_INPUT       # whatever its name and type say
            return [*args, "-i", url]

        pre = []
        if copy:
            video = ["-c:v", "copy"]
        elif encoder == "vaapi":
            pre = ["-vaapi_device", RENDER_NODE]
            video = ["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-rc_mode", "QVBR",
                     "-global_quality", "22", "-b:v", "6M", "-maxrate", "10M"]
        else:
            video = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        if not copy:
            # A keyframe every 4 s, so the segments are 4 s like the copy's.
            video += ["-g", "96", "-force_key_frames", "expr:gte(t,n_forced*4)"]
        inputs = source(s["url"])
        if s["audio"]:
            inputs += [*source(s["audio"]), "-map", "0:v:0", "-map", "1:a:0"]
        with open(DATA / "remux.log", "ab") as errors:
            errors.write(f"--- {time.strftime('%F %T')} {name} from {at:.1f} s, "
                         f"{'copy' if copy else encoder}\n".encode())
            errors.flush()
            self.proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-max_error_rate", "1", *pre, *inputs,
                # The sound becomes stereo AAC, which every Roku plays: many films carry
                # Dolby Digital, which this one refuses.
                "-sn", "-dn", *video, "-c:a", "aac", "-ac", "2", "-b:a", "192k",
                "-f", "hls", "-hls_time", "4", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_segment_filename", str(out / f"{name}_%05d.ts"), str(out / f"{name}.m3u8"),
                stdout=asyncio.subprocess.DEVNULL, stderr=errors, preexec_fn=die_with_parent)
        return await self.proc.wait()

    @staticmethod
    def segments(path):
        """A part's finished segments as (seconds, file name), and whether it reached the end."""
        try:
            lines = path.read_text().splitlines()
        except OSError:
            return [], False
        out, dur = [], None
        for line in lines:
            line = line.strip()
            if line.startswith("#EXTINF:"):
                try:
                    dur = float(line[8:].split(",")[0])
                except ValueError:
                    dur = None
            elif line and not line.startswith("#") and dur is not None:
                out.append((dur, line))
                dur = None
        return out, "#EXT-X-ENDLIST" in lines

    def timeline(self, key):
        """The TV's timeline for this stream so far, by part: (seconds in, length, file)."""
        if key != self.key:
            return []
        at, runs = 0.0, []
        for name in list(self.parts):
            segments, _ = self.segments(self.dir / key / f"{name}.m3u8")
            run = []
            for dur, file in segments:
                run.append((at, dur, self.dir / key / file))
                at += dur
            if run:
                runs.append(run)
        return runs

    def playlist(self, key):
        """The playlist the TV plays: every part's segments in order, with a break marked
        between parts (the picture's encoding changes there)."""
        if key != self.key:
            return ""
        body, target = [], 4
        for name in list(self.parts):
            segments, _ = self.segments(self.dir / key / f"{name}.m3u8")
            if not segments:
                continue
            if body:
                body.append("#EXT-X-DISCONTINUITY")
            for dur, file in segments:
                body += [f"#EXTINF:{dur:.6f},", file]
                target = max(target, int(dur + 0.999))
        if not body:
            return ""
        head = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}",
                "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT"]
        tail = ["#EXT-X-ENDLIST"] if self.done else []
        return "\n".join(head + body + tail) + "\n"

    @staticmethod
    async def keyframe(url, headers=(), start=0.0, user_agent=ROKU_UA, hls=False):
        """Where a copy asked to start at `start` really starts: the keyframe at or
        before it, which is what ffmpeg's seek lands on (ffprobe seeks the same way).
        Subtitles are timed against it."""
        if not start:
            return 0.0
        args = ["ffprobe", "-v", "error", "-user_agent", user_agent]
        if headers:
            args += ["-headers", "".join(h + "\r\n" for h in headers)]
        if hls:
            args += HLS_INPUT
        args += ["-read_intervals", f"{start:.2f}%+#1", "-select_streams", "v:0", "-skip_frame", "nokey",
                 "-show_entries", "frame=pts_time", "-of", "csv=p=0", url]
        out = await command_output(*args, timeout=15)
        # Just the number: for some streams ffprobe follows it with a comma ("950.950000,").
        m = re.match(r"\s*(-?\d+(?:\.\d+)?)", out)
        return float(m.group(1)) if m else start

    def _halt(self):
        for task in (self.job, self.origin):
            if task is not None and not task.done():
                task.cancel()
        if self.proc is not None and self.proc.returncode is None:
            self.proc.kill()

    def stop(self, clean=False):
        self._halt()
        if clean:
            # A whole film can be gigabytes; it isn't kept once the TV is done with it.
            shutil.rmtree(self.dir, ignore_errors=True)
            self.key, self.parts = None, []


async def command_output(*args, env=None, timeout=10):
    """A quick helper command's output, or "" if it's missing or fails."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env)
    except OSError:
        return ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return out.decode(errors="replace").strip() if proc.returncode == 0 else ""


async def session_env():
    """The desktop's variables. The service can start before the desktop shares them."""
    env = dict(os.environ)
    if not env.get("WAYLAND_DISPLAY"):
        for line in (await command_output("systemctl", "--user", "show-environment")).splitlines():
            key, _, value = line.partition("=")
            if key in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK"):
                env.setdefault(key, value)
    if not env.get("WAYLAND_DISPLAY"):
        runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        sockets = sorted(p.name for p in runtime.glob("wayland-*") if not p.name.endswith(".lock"))
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    return env


def notify(title, body=""):
    """A desktop notification, so it's always clear when the screen is on the TV."""
    if shutil.which("notify-send"):
        asyncio.create_task(command_output("notify-send", "-a", "Roku", "-i", "video-display", title, body))


MIRROR_SINK = "roku_mirror"
RENDER_NODE = "/dev/dri/renderD128"


def find_tool(name):
    """A program on PATH or in ~/.local/bin, which a service's PATH may lack."""
    return shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local/bin"))


class MirrorError(Exception):
    pass


class PairingNeeded(MirrorError):
    """The TV is showing an AirPlay code; it has to be typed in on the laptop once."""


class Mirror:
    """Shows this laptop's screen on the TV, with its sound.

    The Roku's own mirroring (Miracast) can't be reached from Linux: the Roku runs its own
    Wi-Fi Direct group, and NetworkManager only negotiates new ones. Two ways round it:

    - AirPlay, on Rokus that have it: doubletake, an AirPlay sender, captures the screen
      through the desktop's screen-sharing portal. A fraction of a second behind.
    - Otherwise the Roku's video player: wf-recorder encodes on the GPU and ffmpeg cuts
      half-second HLS segments. The player keeps a few seconds in hand, so ~6 s behind.

    Either way, sound moves to a virtual "Roku TV" output meanwhile, so it plays on the TV
    rather than the laptop, and comes back when mirroring ends: when asked, when the TV
    ends it, or when the TV stops watching.
    """

    def __init__(self, browser):
        self.b = browser
        self.dir = DATA / "mirror"
        self.socket = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "roku-browser-airplay.sock"
        self.kind = None                # "airplay" or "video" while mirroring
        self.state = ""                 # doubletake's: connecting, pin_required, streaming, idle
        self.asked_code = 0.0           # when the TV started showing a pairing code
        self.shown = False              # the TV got as far as showing the screen
        self.away = 0                   # checks in a row that found the TV off its AirPlay screen
        self.was_on_tv = ""             # the app the TV showed before AirPlay took over
        self.airplay = None             # the doubletake daemon
        self.token = None               # secret part of the video stream's address
        self.rec = self.seg = None      # wf-recorder | ffmpeg for the video player
        self.module = None              # pactl module of the virtual sound output
        self.prev_sink = ""
        self.last_fetch = 0.0
        self.lock = asyncio.Lock()      # the TV and the laptop can both ask at once

    @property
    def running(self):
        if self.kind == "airplay":
            return self.airplay is not None and self.airplay.returncode is None and \
                self.state in ("connecting", "pin_required", "streaming")
        return self.seg is not None and self.seg.returncode is None

    def path(self):
        return f"/mirror/{self.token}/index.m3u8"

    def owns(self, token):
        return self.token is not None and secrets.compare_digest(token, self.token)

    async def start(self):
        """Starts mirroring and says how: "airplay", or "video" for the Browser channel to play."""
        async with self.lock:
            if self.running:
                return self.kind
            await self.stop()
            if await self._airplay_available():
                await self._start_airplay()
            else:
                await self._start_video()
            return self.kind

    async def pair(self, code):
        """The code shown on the TV the first time this laptop mirrors to it over AirPlay."""
        async with self.lock:
            if self.kind != "airplay" or self.state != "pin_required":
                raise MirrorError("The TV isn't waiting for a code. Run “roku mirror” again.")
            await self._ctl("pin", code)
            await self._until_streaming()

    async def stop(self):
        if self.kind is None and self.module is None:
            return
        shown, ended_here = self.shown, self.running
        if self.airplay is not None:
            if self.airplay.returncode is None:
                await self._ctl("disconnect", timeout=5)
            await self._end(self.airplay)
            self.airplay = None
            if ended_here:
                await self._tv_back()
        await self._kill()
        await self._sound_back()
        shutil.rmtree(self.dir, ignore_errors=True)
        self.kind, self.state, self.token, self.shown, self.away = None, "", None, False, 0
        if shown:
            log.info("mirroring stopped")
            notify("Stopped showing this screen on the TV")

    async def check(self):
        """Called every few seconds while mirroring: ends it once the TV has."""
        if self.kind is None or self.lock.locked():
            return
        if self.kind == "airplay":
            if self.airplay is not None and self.airplay.returncode is None:
                self.state = (await self._ctl("status", timeout=5)).get("state", "")
            if self.state == "streaming":
                # Back or Home leaves AirPlay running unseen, and doubletake rebuilds its
                # capture when the Roku drops it; that churn preceded a Hyprland freeze.
                try:
                    _, active = await self.b.ecp("query/active-app", "GET")
                    self.away = 0 if "AirPlay" in active else self.away + 1
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    pass
                if self.away >= 2:
                    await self.stop()
                    return
            unanswered = self.state == "pin_required" and time.monotonic() - self.asked_code > 180
            if not self.running or unanswered:
                await self.stop()       # Home on the remote, say, ended the AirPlay session
        elif not self.running or time.monotonic() - self.last_fetch > 30:
            await self.stop()           # the capture died, or the TV stopped watching

    # ---- AirPlay ---------------------------------------------------------

    async def _airplay_available(self):
        if not (find_tool("doubletake") and find_tool("doubletake-ctl") and self.b.roku_ip):
            return False
        if not await command_output("gst-inspect-1.0", "vah264enc"):
            # Without GStreamer's GPU encoder the capture falls back to shared-memory
            # buffers, and that is how Hyprland 0.57.1 froze, twice, on 2026-11-08.
            raise MirrorError("AirPlay mirroring needs GStreamer's GPU encoder first: "
                              "sudo pacman -S gst-plugin-va")
        try:
            async with self.b.http.get(f"http://{self.b.roku_ip}:7000/info",
                                       timeout=aiohttp.ClientTimeout(total=2)) as r:
                return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def _start_airplay(self):
        self.kind, self.state = "airplay", "connecting"
        try:
            _, active = await self.b.ecp("query/active-app", "GET")
            found = re.search(r'<app id="([^"]+)"', active)
            self.was_on_tv = found.group(1) if found else ""
        except (aiohttp.ClientError, asyncio.TimeoutError):
            self.was_on_tv = ""
        if self.airplay is None or self.airplay.returncode is not None:
            self.socket.unlink(missing_ok=True)
            self.dir.mkdir(parents=True, exist_ok=True)
            with open(self.dir / "airplay.log", "wb") as errors:
                self.airplay = await asyncio.create_subprocess_exec(
                    find_tool("doubletake"), "-daemonize", "-socket", str(self.socket), "-hwaccel", "vaapi",
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=errors,
                    env=await session_env(), preexec_fn=die_with_parent)
            for _ in range(50):
                if self.socket.exists():
                    break
                await asyncio.sleep(0.1)
        await self._sound_to_tv()       # first: doubletake records whatever the default output is
        await self._ctl("connect", self.b.roku_ip)
        await self._until_streaming()

    async def _until_streaming(self):
        # The first time, the desktop asks which screen to share (doubletake allows two
        # minutes) and the TV shows a pairing code. Later runs need neither.
        for _ in range(260):
            status = await self._ctl("status", timeout=5)
            self.state = status.get("state", "")
            if self.state == "streaming":
                self.shown = True
                log.info("mirroring to the TV over AirPlay")
                notify("Showing this screen on the TV",
                       "Sound plays from the TV. To stop, press Home on the Roku remote or run “roku mirror stop”.")
                return
            if self.state == "pin_required":
                self.asked_code = time.monotonic()
                raise PairingNeeded("The TV is showing a code. Type it in on the laptop: roku mirror")
            if self.state == "idle" or self.airplay.returncode is not None:
                reason = status.get("error") or "doubletake stopped"
                await self.stop()
                raise MirrorError(f"Couldn't start AirPlay mirroring: {reason}")
            await asyncio.sleep(0.5)
        await self.stop()
        raise MirrorError("AirPlay mirroring took too long to start.")

    async def _tv_back(self):
        """Ended from the laptop, the Roku would sit on its AirPlay screen; go back to
        what it showed before."""
        try:
            _, active = await self.b.ecp("query/active-app", "GET")
            if "AirPlay" not in active:
                return
            if self.was_on_tv == "dev":
                await self.b.ecp(f"launch/dev?server={quote(self.b.base_url(), safe='')}")
            else:
                await self.b.ecp("keypress/Home")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    async def _ctl(self, *args, timeout=30):
        out = await command_output(find_tool("doubletake-ctl") or "doubletake-ctl", "-socket", str(self.socket),
                                   *args, timeout=timeout)
        try:
            return json.loads(out)
        except ValueError:
            return {}

    # ---- the Roku's video player -----------------------------------------

    async def _start_video(self):
        if not shutil.which("wf-recorder"):
            raise MirrorError("Showing the laptop screen needs doubletake (for AirPlay) or wf-recorder.")
        env = await session_env()
        output = await self._output(env)
        self.kind = "video"
        self.token = secrets.token_urlsafe(16)
        self.last_fetch = time.monotonic()
        out = self.dir / self.token
        out.mkdir(parents=True)
        monitor = await self._sound_to_tv()
        # GPU buffers only: the CPU route captures through shared memory (see _airplay_available).
        for gpu in (True,) if os.path.exists(RENDER_NODE) else ():
            await self._spawn(out, output, monitor, gpu, env)
            if await self._first_segments(out):
                break
            await self._kill()
        else:
            reason = self._last_error() or "this laptop has no GPU video encoder"
            await self.stop()
            raise MirrorError(f"Couldn't capture the laptop screen: {reason}")
        self.last_fetch = time.monotonic()
        self.shown = True
        log.info("mirroring %s to the TV's video player, encoding on the %s", output or "the screen",
                 "GPU" if gpu else "CPU")
        notify("Showing this screen on the TV",
               "Sound plays from the TV. To stop, press Back on the Roku remote or run “roku mirror stop”.")

    async def _output(self, env):
        """The screen to show: Hyprland's focused monitor, else the first wf-recorder lists."""
        try:
            monitors = json.loads(await command_output("hyprctl", "monitors", "-j", env=env))
            return next(m["name"] for m in monitors if m.get("focused"))
        except (ValueError, StopIteration, KeyError, TypeError):
            pass
        found = re.search(r"Name: (\S+)", await command_output("wf-recorder", "-L", env=env))
        return found.group(1) if found else None

    async def _spawn(self, out, output, monitor, gpu, env):
        fit = "w=1920:h=1080:force_original_aspect_ratio=decrease:force_divisible_by=2"
        if gpu:
            video = ["-c", "h264_vaapi", "-d", RENDER_NODE, "-F", f"scale_vaapi={fit}:format=nv12:out_range=tv",
                     "-p", "rc_mode=VBR", "-p", "b=6000000", "-p", "maxrate=9000000"]
        else:
            video = ["-c", "libx264", "-x", "yuv420p", "-F", f"scale={fit}:out_range=tv",
                     "-p", "preset=veryfast", "-p", "tune=zerolatency", "-p", "b=5000000"]
        # Constant 30 fps with a keyframe every half second, so every segment can start playback.
        rec = ["wf-recorder", *(["-o", output] if output else []), *video, "-r", "30", "-b", "0", "-p", "g=15"]
        if monitor:
            rec += [f"--audio={monitor}", "-C", "aac"]
        rec += ["-m", "mpegts", "-f", "pipe:1"]
        read, write = os.pipe()
        with open(self.dir / "capture.log", "ab") as errors:
            self.seg = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error",
                # Start writing at once instead of studying the first five seconds.
                "-fflags", "nobuffer", "-analyzeduration", "500000", "-probesize", "500000",
                "-i", "pipe:0", "-c", "copy",
                # The encoder labels its limited-range picture as full range; TVs would wash it out.
                "-bsf:v", "h264_metadata=video_full_range_flag=0",
                "-f", "hls", "-hls_time", "0.5", "-hls_list_size", "6",
                "-hls_flags", "delete_segments+independent_segments+omit_endlist",
                "-hls_segment_filename", str(out / "seg%05d.ts"), str(out / "index.m3u8"),
                stdin=read, stdout=asyncio.subprocess.DEVNULL, stderr=errors, preexec_fn=die_with_parent)
            self.rec = await asyncio.create_subprocess_exec(
                *rec, stdin=asyncio.subprocess.DEVNULL, stdout=write, stderr=errors, env=env,
                preexec_fn=die_with_parent)
        os.close(read)
        os.close(write)

    async def _first_segments(self, out):
        index = out / "index.m3u8"
        for _ in range(60):
            if index.exists() and index.read_text().count("#EXTINF") >= 2:
                return True
            if self.rec.returncode is not None or self.seg.returncode is not None:
                return False
            await asyncio.sleep(0.2)
        return False

    def _last_error(self):
        try:
            lines = (self.dir / "capture.log").read_text(errors="replace").splitlines()
        except OSError:
            return ""
        return next((ln.strip() for ln in reversed(lines) if "rror" in ln), "")[:160]

    async def _kill(self):
        await asyncio.gather(*(self._end(p) for p in (self.rec, self.seg) if p is not None))
        self.rec = self.seg = None

    @staticmethod
    async def _end(proc):
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()

    async def _sound_to_tv(self):
        """A virtual output for the TV, made the default so apps' sound moves to it."""
        if not shutil.which("pactl"):
            return None
        await self.drop_leftovers()
        self.prev_sink = await command_output("pactl", "get-default-sink")
        module = await command_output("pactl", "load-module", "module-null-sink", f"sink_name={MIRROR_SINK}",
                                      """sink_properties='device.description="Roku TV"'""")
        if not module.isdigit():
            return None
        self.module = module
        await command_output("pactl", "set-default-sink", MIRROR_SINK)
        return MIRROR_SINK + ".monitor"

    async def _sound_back(self):
        if self.module is None:
            return
        if self.prev_sink and self.prev_sink != MIRROR_SINK:
            await command_output("pactl", "set-default-sink", self.prev_sink)
        await command_output("pactl", "unload-module", self.module)
        self.module = None

    @staticmethod
    async def drop_leftovers():
        """Removes a virtual output left behind by a crash, so sound comes back to the laptop."""
        for line in (await command_output("pactl", "list", "short", "modules")).splitlines():
            if "module-null-sink" in line and f"sink_name={MIRROR_SINK}" in line:
                await command_output("pactl", "unload-module", line.split()[0])


class Discovery(asyncio.DatagramProtocol):
    """Answers the channel's broadcast so it finds the laptop after an IP change."""

    def __init__(self, port):
        self.port = port

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data.strip() == b"ROKU-BROWSER?":
            reply = {"server": f"http://{local_ip_for(addr[0])}:{self.port}"}
            self.transport.sendto(json.dumps(reply).encode(), addr)


def make_app(b):
    @web.middleware
    async def guard(req, handler):
        ip = req.remote
        if ip in ("127.0.0.1", "::1"):
            return await handler(req)
        if await b.is_roku(ip):
            b.roku_ip = b.roku_ip or ip
            return await handler(req)
        raise web.HTTPForbidden(text="only the Roku and this laptop may use roku-browser")

    async def hello(req):
        return web.json_response({"app": "roku-browser", "v": 1})

    async def poll(req):
        since, sv = int(req.query.get("since", -1)), int(req.query.get("sv", -1))
        if req.remote not in ("127.0.0.1", "::1"):
            b.roku_ip = req.remote
            if b.cfg.get("roku") != req.remote:
                # The network gave the Roku a new address: remember it for the roku command too.
                b.cfg["roku"] = req.remote
                save_setting("roku", req.remote)
                log.info("the Roku is now at %s", req.remote)
        await b.set_scale(int(req.query.get("w", W)))
        await b.ensure()

        def ready():
            return (b.frame_no and b.frame_no != since) or b.state_ver != sv or b.action

        async with b.changed:
            try:
                await asyncio.wait_for(b.changed.wait_for(ready), float(req.query.get("wait", 10)))
            except asyncio.TimeoutError:
                pass
        b.last_activity = time.monotonic()
        return web.json_response(b.with_links(b.snapshot(take_action=True), since))

    async def start(req):
        tiles = "".join(
            f'<a class="tile" href="{url}"><span class="icon"><img alt="" '
            f'src="https://www.google.com/s2/favicons?domain={urlparse(url).hostname}&sz=128"></span>{name}</a>'
            for name, url in FAVOURITES)
        recent = ""
        pages = b.visits.recent(4)
        if pages:
            recent = ('<div class="head"><h2>Recent</h2><a href="/history">All history</a></div><div class="recent">'
                      + "".join(page_link(e) for e in pages) + "</div>")
        page = (START_HTML.replace("%TILES%", tiles).replace("%RECENT%", recent)
                .replace("%SEARCH%", json.dumps(b.cfg["search"])))
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})

    def page_link(e):
        name = site_name((urlparse(e["url"]).hostname or "").removeprefix("www."))
        return (f'<a class="page" href="{html.escape(e["url"])}"><span class="letter" '
                f'style="background:hsl({letter_hue(name)} 42% 40%)">{html.escape((name[:1] or "?").upper())}</span>'
                f'<span>{html.escape(e["title"])}</span></a>')

    def script_json(value):
        # Inside <script>, "</" could end it early; titles come from websites.
        return json.dumps(value, ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

    async def relay(req):
        entry = b.relays.get(req.match_info["name"])
        if entry is None or req.remote not in ("127.0.0.1", "::1"):
            raise web.HTTPNotFound()
        return web.Response(text=entry["text"], content_type="application/vnd.apple.mpegurl")

    async def relay_part(req):
        """One disguised part, fetched as the page would and sent on from where the video
        starts. A connection that drops is tried again, picking up mid-part where the site
        allows it, before ffmpeg hears of it."""
        entry = b.relays.get(req.match_info["name"])
        if entry is None or req.remote not in ("127.0.0.1", "::1"):
            raise web.HTTPNotFound()
        try:
            url = entry["parts"][int(req.match_info["n"])]
        except (ValueError, IndexError):
            raise web.HTTPNotFound()
        out, read = None, 0             # bytes of the site's reply taken so far
        for attempt in range(4):
            if attempt:
                await asyncio.sleep(attempt)
            headers = dict(entry["headers"], **({"Range": f"bytes={read}-"} if out else {}))
            try:
                async with b.http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(
                        total=None, sock_connect=15, sock_read=30)) as r:
                    if r.status >= 500 or r.status == 429:
                        continue
                    if out and (r.status != 206 or "Content-Encoding" in r.headers):
                        break           # can't pick up mid-part: ffmpeg gets it cut short
                    if not out and r.status != 200:
                        log.warning("a part of the relayed stream was refused (HTTP %s): %s", r.status, url[:100])
                        raise web.HTTPBadGateway()
                    if not out:
                        head, at = b"", None
                        async for chunk in r.content.iter_chunked(1 << 16):
                            head += chunk
                            at = media_start(head)
                            if at is not None or len(head) >= 2 << 20:
                                break
                        else:
                            at = media_start(head, final=True)
                        at = at or 0    # nothing recognised: sent on as it came
                        out = web.StreamResponse(headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"})
                        if r.content_length is not None and "Content-Encoding" not in r.headers:
                            out.content_length = r.content_length - at
                        await out.prepare(req)
                        read = len(head)
                        await out.write(head[at:])
                    async for chunk in r.content.iter_chunked(1 << 16):
                        read += len(chunk)
                        await out.write(chunk)
                    await out.write_eof()
                    return out
            except ConnectionResetError:
                if out is not None:
                    return out          # ffmpeg hung up: it has what it wanted, or moved on
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.info("a part of the relayed stream broke off (%s); trying again", e.__class__.__name__)
        if out is None:
            raise web.HTTPBadGateway()
        return out

    async def history(req):
        if req.remote not in ("127.0.0.1", "::1"):
            raise web.HTTPNotFound()    # for the hidden browser only
        page = (HISTORY_HTML.replace("%TOKEN%", json.dumps(b.history_token))
                .replace("%ENTRIES%", script_json(b.visits.entries)))
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def history_clear(req):
        try:
            token = (await req.json()).get("token", "")
        except (ValueError, AttributeError):
            token = ""
        if req.remote not in ("127.0.0.1", "::1") or not secrets.compare_digest(str(token), b.history_token):
            raise web.HTTPForbidden()
        b.visits.clear()
        if not b.running:
            History.wipe_brave(DATA / "profile")
        log.info("history cleared")
        return web.json_response({"ok": True})

    def frame_number(req):
        try:
            return int(req.match_info["n"].rsplit("-", 1)[-1])
        except ValueError:
            raise web.HTTPNotFound()

    async def frame(req):
        """A full picture: the one asked for if it's still kept, else the newest."""
        n = frame_number(req)
        body = b.coder.bases.get(n) or (b.coder.bases[max(b.coder.bases)] if b.coder.bases else b"")
        return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def patch(req):
        """A changed rectangle; only the exact one will do, since it's placed by position."""
        item = b.coder.patches.get(frame_number(req))
        if item is None:
            raise web.HTTPNotFound()
        return web.Response(body=item[1], content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def input_(req):
        if req.query.get("t") == "mirror":
            return web.json_response(await mirror_for_tv(req))
        await b.ensure()
        try:
            return web.json_response(await b.handle(req.query.get("t", ""), req.query) or {})
        except CDPError as e:
            return web.json_response({"error": str(e)}, status=503)

    async def state(req):
        return web.json_response({**b.snapshot(), "running": b.running})

    async def open_(req):
        body = await req.json()
        await b.ensure()
        b.asked = True
        await b.navigate(body["q"])
        await b.show_on_tv()
        return web.json_response({"ok": True})

    async def type_(req):
        body = await req.json()
        await b.ensure()
        await b.type_text(body.get("text", ""), enter=body.get("enter", False), replace=False)
        return web.json_response({"ok": True})

    async def cast(req):
        body = await req.json()
        if body.get("path"):
            p = Path(body["path"]).expanduser().resolve()
            if not p.is_file():
                raise web.HTTPNotFound(text=f"no such file: {p}")
            token = secrets.token_urlsafe(12)
            b.files[token] = p
            item = {"url": f"{b.base_url()}/file/{token}/{quote(p.name)}",
                    "format": format_for(p) or "mp4", "headers": [], "title": p.stem}
        else:
            url = body["url"]
            vid = youtube_id(url)
            if vid:
                await b.ecp(f"launch/{YOUTUBE_APP}?contentId={quote(vid)}&mediaType=movie")
                return web.json_response({"ok": True, "via": "YouTube app"})
            dm = dailymotion_id(url)
            if dm:
                r = await b.dailymotion_item(dm)
                if "notice" in r:
                    return web.json_response({"ok": False, "error": r["notice"]})
                await b.show_on_tv({"play": r["play"]})
                return web.json_response({"ok": True, "via": "player", "item": r["play"]})
            fmt = format_for(url)
            item = ({"url": url, "format": fmt, "headers": [], "title": Path(urlparse(url).path).name}
                    if fmt else await b.ytdlp(url))
            if not item:
                await b.ensure()
                b.asked = True
                await b.navigate(url)
                await b.show_on_tv()
                return web.json_response({"ok": True, "via": "browser"})
        await b.show_on_tv({"play": item})
        return web.json_response({"ok": True, "via": "player", "item": item})

    async def dailymotion(req):
        """For Lite mode: one link that ends at a Dailymotion stream with sound."""
        r = await b.dailymotion_item(req.match_info["id"])
        if "play" not in r:
            raise web.HTTPBadGateway(text=r.get("notice", ""))
        raise web.HTTPFound(r["play"]["url"])

    async def remux(req):
        url = req.query.get("u", "")
        if not url.startswith("http"):
            raise web.HTTPBadRequest()
        key = await remuxer.start(url)
        raise web.HTTPFound(f"/remux/{key}/index.m3u8")

    async def remux_file(req):
        key, name = req.match_info["key"], req.match_info["name"]
        if name == "index.m3u8":
            text = remuxer.playlist(key)
            if not text:
                raise web.HTTPNotFound()
            return web.Response(text=text, headers={"Content-Type": "application/vnd.apple.mpegurl",
                                                    "Cache-Control": "no-store"})
        path = remuxer.dir / key / name
        if key != remuxer.key or "/" in name or not name.endswith(".ts") or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"})

    async def file(req):
        p = b.files.get(req.match_info["token"])
        if not p:
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Content-Type": mimetypes.guess_type(p.name)[0] or "video/mp4"})

    async def mirror_for_tv(req):
        """The channel asking to show this laptop's screen (on=1) or to stop (on=0)."""
        if req.query.get("on", "1") != "1":
            await mirror.stop()
            return {}
        # Only this laptop's own Roku may watch its screen, not anything that answers like one.
        if b.roku_ip and req.remote not in (b.roku_ip, "127.0.0.1", "::1"):
            raise web.HTTPForbidden(text="only this laptop's Roku can show its screen")
        try:
            kind = await mirror.start()
        except PairingNeeded:
            return {"notice": "The first time, pair on the laptop: run “roku mirror” and type in the code on the TV"}
        except MirrorError as e:
            return {"notice": str(e)}
        if kind == "airplay":
            return {"airplay": True}    # the Roku's AirPlay screen takes over from the channel
        return {"play": {"url": b.base_url() + mirror.path(), "format": "hls", "title": "Laptop screen",
                         "headers": [], "live": True, "mirror": True}}

    async def mirror_(req):
        """`roku mirror [stop]` on this laptop."""
        if req.remote not in ("127.0.0.1", "::1"):
            raise web.HTTPForbidden()
        body = await req.json()
        on, kind = body.get("on", True), mirror.kind
        try:
            if body.get("code"):
                await mirror.pair(body["code"])
                kind = mirror.kind
            elif on:
                kind = await mirror.start()
            else:
                await mirror.stop()
        except PairingNeeded as e:
            return web.json_response({"ok": False, "pair": True, "error": str(e)})
        except MirrorError as e:
            return web.json_response({"ok": False, "error": str(e)})
        if kind != "video":
            return web.json_response({"ok": True, "via": kind or ""})
        try:
            await b.mirror_on_tv(on)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await mirror.stop()
            return web.json_response({"ok": False, "error": "Couldn't reach the Roku. Is it on?"})
        return web.json_response({"ok": True, "via": "video"})

    async def mirror_file(req):
        token, name = req.match_info["token"], req.match_info["name"]
        path = mirror.dir / token / name
        if not mirror.owns(token) or "/" in name or not path.is_file():
            raise web.HTTPNotFound()
        mirror.last_fetch = time.monotonic()
        if name.endswith(".m3u8"):
            # Players stay about three segments behind the newest, so half-second segments
            # halve the delay. ffmpeg rounds their target duration down to 0, which a Roku
            # refuses; 1 is what it accepts.
            text = path.read_text().replace("#EXT-X-TARGETDURATION:0\n", "#EXT-X-TARGETDURATION:1\n")
            return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                                headers={"Cache-Control": "no-store"})
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"})

    async def lite(req):
        """A page compiled for Lite mode (see Renderer)."""
        url = req.query.get("u", "")
        if not url.startswith(("http://", "https://")):
            raise web.HTTPBadRequest()
        try:
            doc = await renderer.render(url)
        except (CDPError, asyncio.TimeoutError) as e:
            raise web.HTTPBadGateway(text=str(e))
        shrink = lambda u, w: f"{b.base_url()}/img?w={w}&u={quote(u, safe='')}" if u else u
        for blk in doc.get("blocks", []):
            if blk.get("k") == "img":
                blk["src"] = shrink(blk["src"], 1040)
            elif blk.get("k") == "video":
                blk["thumb"] = shrink(blk.get("thumb", ""), 640)
        doc["image"] = shrink(doc.get("image", ""), 640)
        return web.json_response(doc)

    async def img(req):
        url = req.query.get("u", "")
        width = max(64, min(int(req.query.get("w") or 1040), 1920))
        if not url.startswith(("http://", "https://")):
            raise web.HTTPBadRequest()
        hit = images.get((url, width))
        if hit is None:
            try:
                async with b.http.get(url, headers={"User-Agent": b.ua or "Mozilla/5.0", "Accept": "image/*"},
                                      timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status != 200:
                        raise web.HTTPNotFound()
                    data = await r.content.read(15 << 20)
                hit = await asyncio.to_thread(shrink_image, data, width)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                raise web.HTTPNotFound()
            images[(url, width)] = hit
            while len(images) > 150:
                images.pop(next(iter(images)))
        body, kind = hit
        return web.Response(body=body, content_type=kind, headers={"Cache-Control": "max-age=3600"})

    images = {}                         # (address, width) -> (bytes, type), most recent last
    renderer = Renderer(b)
    remuxer = Remuxer()
    b.remuxer = remuxer
    mirror = Mirror(b)
    b.mirror = mirror
    app = web.Application(middlewares=[guard])
    app.add_routes([
        web.get("/hello", hello), web.get("/start", start),
        web.get("/history", history), web.post("/history/clear", history_clear),
        web.get("/relay/{name}.m3u8", relay), web.get(r"/relay/{name}/{n:\d+}.ts", relay_part), web.get("/poll", poll), web.get(r"/frame/{n}.jpg", frame),
        web.get(r"/patch/{n}.jpg", patch),
        web.get("/input", input_), web.get("/state", state), web.post("/open", open_),
        web.post("/type", type_), web.post("/cast", cast), web.get("/file/{token}/{name}", file),
        web.get("/remux", remux), web.get("/remux/{key}/{name}", remux_file),
        web.get("/dailymotion/{id}", dailymotion),
        web.post("/mirror", mirror_), web.get("/mirror/{token}/{name}", mirror_file),
        web.get("/lite", lite), web.get("/img", img),
    ])
    return app


async def watchdog(b):
    tick = 0
    while True:
        await asyncio.sleep(1.5)
        tick += 1
        if tick % 2 == 0:
            await b.mirror.check()
        if b.running and not b.paused and b.active:
            b.mark_dirty()              # cheap heartbeat; unchanged frames aren't sent
            asyncio.create_task(b.refresh_info(b.active))
        if tick % 7:
            continue
        idle = time.monotonic() - b.last_activity
        if b.running and idle > b.cfg["idle_close_minutes"] * 60:
            await b.stop()
        elif b.running and idle > 45:
            await b.pause()


async def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(message)s")
    cfg = load_config()
    DATA.mkdir(parents=True, exist_ok=True)
    b = Browser(cfg)
    b.http = aiohttp.ClientSession()
    runner = web.AppRunner(make_app(b), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg["port"]).start()
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(lambda: Discovery(cfg["port"]),
                                        local_addr=("0.0.0.0", cfg["discovery_port"]),
                                        reuse_port=True, allow_broadcast=True)
    await Mirror.drop_leftovers()
    dog = asyncio.create_task(watchdog(b))
    log.info("listening on :%d (discovery :%d)", cfg["port"], cfg["discovery_port"])

    async def reclaim():
        # The channel may have dropped into Lite mode while this service was away.
        for wait in (2, 8):
            await asyncio.sleep(wait)
            await b.reclaim_tv()
    asyncio.create_task(reclaim())
    done = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    await done.wait()
    dog.cancel()
    b.remuxer.stop()
    await b.mirror.stop()
    await b.stop()
    b.visits.save()
    await b.http.close()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
